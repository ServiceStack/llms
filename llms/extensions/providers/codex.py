import asyncio
import base64
import contextlib
import copy
import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import time


def _get_main_mod():
    return sys.modules.get("llms.main") or importlib.import_module("llms.main")


def install_codex(ctx):
    from llms.main import OpenAiCompatible

    _CODEX_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")

    class CodexProviderCli(OpenAiCompatible):
        """Codex Provider using local codex CLI to make use of an existing ChatGPT/Codex subscription."""

        sdk = "@ai-sdk/codex-cli"

        def __init__(self, **kwargs):
            new_kwargs = {"api": "https://api.openai.com/v1", **kwargs}
            if not new_kwargs.get("models"):
                main_mod = _get_main_mod()
                openai_models = ((getattr(main_mod, "g_providers", None) or {}).get("openai") or {}).get("models") or {}
                new_kwargs["models"] = copy.deepcopy(openai_models)
            else:
                new_kwargs["models"] = copy.deepcopy(new_kwargs["models"])
            super().__init__(**new_kwargs)
            self.ctx = ctx
            for model in self.models.values():
                model["tool_call"] = False

        def validate(self, **kwargs):
            if not shutil.which("codex"):
                return f"Provider '{self.name}' requires 'codex' in PATH"
            return None

        async def load(self):
            return

        def provider_model(self, model):
            resolved = super().provider_model(model)
            if resolved:
                return resolved
            if isinstance(model, str) and model.startswith(f"{self.id}/"):
                return model.removeprefix(f"{self.id}/")
            return None

        @staticmethod
        def _mime_to_ext(mime_type, default_ext="bin"):
            if not mime_type:
                return default_ext
            sub = mime_type.split(";", 1)[0].strip().lower().rsplit("/", 1)[-1]
            return {
                "jpeg": "jpg",
                "svg+xml": "svg",
                "mpeg": "mp3",
                "x-wav": "wav",
                "wave": "wav",
                "x-m4a": "m4a",
                "mp4": "m4a",
                "plain": "txt",
            }.get(sub, re.sub(r"[^a-z0-9]", "", sub) or default_ext)

        @staticmethod
        def _decode_data_uri(value, default_mime="application/octet-stream"):
            if not isinstance(value, str) or not value:
                return None, default_mime
            if value.startswith("data:") and ";base64," in value:
                header, b64 = value.split(";base64,", 1)
                mime = header[5:].strip() or default_mime
                try:
                    return base64.b64decode(b64), mime
                except Exception:
                    return None, mime
            try:
                return base64.b64decode(value), default_mime
            except Exception:
                return None, default_mime

        def _extract_content(self, content, workdir, image_paths, file_attachments):
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = []
                for block in content:
                    if isinstance(block, str):
                        parts.append(block)
                    elif isinstance(block, dict):
                        b_type = block.get("type")
                        if b_type in ("text", "input_text"):
                            text = block.get("text", "")
                            if text:
                                parts.append(text)
                        elif b_type == "image_url" and isinstance(block.get("image_url"), dict):
                            raw, mime = self._decode_data_uri(block["image_url"].get("url", ""), "image/png")
                            if raw is not None and workdir:
                                ext = self._mime_to_ext(mime, "png")
                                idx = len(image_paths) + len(file_attachments) + 1
                                name = f"attachment_{idx}.{ext}"
                                path = os.path.join(workdir, name)
                                with open(path, "wb") as f:
                                    f.write(raw)
                                image_paths.append(path)
                                parts.append(f"[Attached image: {name} ({mime})]")
                        elif b_type == "input_audio" and isinstance(block.get("input_audio"), dict):
                            audio = block["input_audio"]
                            fmt = (audio.get("format") or "wav").strip().lower().lstrip(".")
                            raw, mime = self._decode_data_uri(audio.get("data", ""), f"audio/{fmt}")
                            if raw is not None and workdir:
                                ext = self._mime_to_ext(mime, fmt or "wav")
                                idx = len(image_paths) + len(file_attachments) + 1
                                name = f"attachment_{idx}.{ext}"
                                with open(os.path.join(workdir, name), "wb") as f:
                                    f.write(raw)
                                file_attachments.append(name)
                                parts.append(f"[Attached audio: {name} ({mime})]")
                        elif b_type == "file" and isinstance(block.get("file"), dict):
                            file_info = block["file"]
                            raw, mime = self._decode_data_uri(
                                file_info.get("file_data", ""), "application/octet-stream"
                            )
                            if raw is not None and workdir:
                                orig = file_info.get("filename") or ""
                                ext = orig.rsplit(".", 1)[-1].lower() if "." in orig else self._mime_to_ext(mime, "bin")
                                ext = re.sub(r"[^a-z0-9]", "", ext) or "bin"
                                idx = len(image_paths) + len(file_attachments) + 1
                                name = f"attachment_{idx}.{ext}"
                                with open(os.path.join(workdir, name), "wb") as f:
                                    f.write(raw)
                                file_attachments.append(name)
                                parts.append(f"[Attached file: {name} ({mime})]")
                return "\n".join(parts)
            return str(content) if content is not None else ""

        def _build_prompt(self, messages, workdir=None):
            system_parts = []
            conversation = []
            image_paths = []
            file_attachments = []
            for msg in messages:
                role = msg.get("role", "user")
                text = self._extract_content(
                    msg.get("content", ""), workdir, image_paths, file_attachments
                ).strip()
                if not text:
                    continue
                if role in ("system", "developer"):
                    system_parts.append(text)
                else:
                    conversation.append((role, text))

            last_user_idx = None
            for i in range(len(conversation) - 1, -1, -1):
                if conversation[i][0] == "user":
                    last_user_idx = i
                    break

            sections = []
            if system_parts:
                sections.append("System instructions:\n" + "\n\n".join(system_parts))

            if last_user_idx is None:
                if conversation:
                    sections.append("\n\n".join(f"[{role}]: {text}" for role, text in conversation))
            else:
                prior = conversation[:last_user_idx]
                trailing = conversation[last_user_idx + 1 :]
                if prior:
                    history = "\n\n".join(f"[{role}]: {text}" for role, text in prior)
                    sections.append(
                        f"Previous conversation:\n{history}\n\nContinue the conversation based on the above context."
                    )
                sections.append(conversation[last_user_idx][1])
                if trailing:
                    sections.append("\n\n".join(f"[{role}]: {text}" for role, text in trailing))

            if file_attachments:
                sections.append(
                    "Attached files are saved in the current working directory ("
                    + ", ".join(file_attachments)
                    + "). Inspect them before answering."
                )

            return "\n\n".join(sections), image_paths

        @staticmethod
        def _resolve_effort(chat, default_effort=None):
            reasoning = chat.get("reasoning") if isinstance(chat.get("reasoning"), dict) else {}
            effort = chat.get("reasoning_effort") or reasoning.get("reasoning_effort") or default_effort
            if isinstance(effort, str) and effort.lower() in _CODEX_EFFORT_LEVELS:
                return effort.lower()
            return None

        @staticmethod
        def _extract_item_text(item):
            if not isinstance(item, dict):
                return ""
            text = item.get("text")
            if isinstance(text, str):
                return text
            content = item.get("content")
            if isinstance(content, list):
                chunks = []
                for block in content:
                    if isinstance(block, str):
                        chunks.append(block)
                    elif isinstance(block, dict) and isinstance(block.get("text"), str):
                        chunks.append(block["text"])
                return "".join(chunks)
            return ""

        async def chat(self, chat, context=None):
            from llms.main import StreamCheckpointWriter, should_cancel_thread

            if any(m != "text" for m in chat.get("modalities", [])):
                raise Exception("Codex CLI (codex) supports text responses only.")

            chat["model"] = self.provider_model(chat["model"]) or chat["model"]
            chat = await self.process_chat(chat, provider_id=self.id)

            model = chat.get("model", "")
            effort = self._resolve_effort(chat, self.reasoning_effort)

            started_at = time.time()
            writer = (
                StreamCheckpointWriter(None, None)
                if (context or {}).get("nostore")
                else self.stream_writer(context)
            )
            thread_id = ""
            agent_messages = {}
            reasoning_parts = {}
            anon_msg_counter = 0
            anon_reason_counter = 0
            usage = {}
            turn_completed = False
            turn_failed_error = None
            last_error = None
            raw_lines = []
            content = ""
            reasoning = ""

            try:
                with tempfile.TemporaryDirectory(prefix="llms-codex-") as workdir:
                    prompt, image_paths = self._build_prompt(chat.get("messages", []), workdir=workdir)

                    cmd = [
                        "codex",
                        "exec",
                        "--json",
                        "--ephemeral",
                        "--skip-git-repo-check",
                        "--sandbox",
                        "read-only",
                        "--color",
                        "never",
                    ]
                    if model:
                        cmd.extend(["--model", model])
                    if effort:
                        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])

                    response_format = chat.get("response_format")
                    if isinstance(response_format, dict) and response_format.get("type") == "json_schema":
                        schema = (response_format.get("json_schema") or {}).get("schema")
                        if schema:
                            schema_path = os.path.join(workdir, "output_schema.json")
                            with open(schema_path, "w", encoding="utf-8") as f:
                                json.dump(schema, f)
                            cmd.extend(["--output-schema", schema_path])

                    for img_path in image_paths:
                        cmd.extend(["--image", img_path])

                    cmd.append("-")

                    ctx.log(
                        f"Running: codex exec --json --ephemeral --model {model}"
                        + (f' -c model_reasoning_effort="{effort}"' if effort else "")
                    )
                    ctx.log(f"Prompt size: {len(prompt)} bytes")

                    process = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=workdir,
                    )
                    try:
                        assert process.stdin is not None
                        assert process.stdout is not None
                        assert process.stderr is not None
                        process.stdin.write(prompt.encode("utf-8"))
                        await process.stdin.drain()
                        process.stdin.close()

                        stderr_task = asyncio.create_task(process.stderr.read())
                        try:
                            async for raw_line in process.stdout:
                                if should_cancel_thread(context):
                                    raise asyncio.CancelledError()
                                line = raw_line.decode("utf-8", errors="replace").strip()
                                if not line:
                                    continue
                                raw_lines.append(line)
                                try:
                                    obj = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                if not isinstance(obj, dict):
                                    continue
                                event_type = obj.get("type")
                                if event_type == "thread.started":
                                    if obj.get("thread_id"):
                                        thread_id = obj["thread_id"]
                                elif event_type in ("item.updated", "item.completed"):
                                    item = obj.get("item") or {}
                                    item_type = item.get("type")
                                    if item_type == "agent_message":
                                        text = self._extract_item_text(item)
                                        if text:
                                            item_id = item.get("id")
                                            if not item_id:
                                                anon_msg_counter += 1
                                                item_id = f"_anon_msg_{anon_msg_counter}"
                                            agent_messages[item_id] = text
                                            content = "\n\n".join(agent_messages.values())
                                            assistant_msg = {
                                                "role": "assistant",
                                                "content": content,
                                                "model": model,
                                                "timestamp": int(started_at * 1000),
                                            }
                                            if reasoning:
                                                assistant_msg["reasoning"] = reasoning
                                            await writer.write(assistant_msg)
                                    elif item_type == "reasoning":
                                        r_text = self._extract_item_text(item)
                                        if r_text:
                                            item_id = item.get("id")
                                            if not item_id:
                                                anon_reason_counter += 1
                                                item_id = f"_anon_reason_{anon_reason_counter}"
                                            reasoning_parts[item_id] = r_text
                                            reasoning = "\n\n".join(reasoning_parts.values())
                                            assistant_msg = {
                                                "role": "assistant",
                                                "content": content,
                                                "reasoning": reasoning,
                                                "model": model,
                                                "timestamp": int(started_at * 1000),
                                            }
                                            await writer.write(assistant_msg)
                                elif event_type == "turn.completed":
                                    turn_completed = True
                                    if isinstance(obj.get("usage"), dict):
                                        usage = obj["usage"]
                                elif event_type == "turn.failed":
                                    err = obj.get("error")
                                    if isinstance(err, dict) and err.get("message"):
                                        turn_failed_error = err["message"]
                                    elif isinstance(err, str) and err:
                                        turn_failed_error = err
                                    else:
                                        turn_failed_error = obj.get("message") or "codex turn failed"
                                elif event_type == "error":
                                    err = obj.get("error")
                                    if obj.get("message"):
                                        last_error = obj["message"]
                                    elif isinstance(err, dict) and err.get("message"):
                                        last_error = err["message"]
                            await process.wait()
                            stderr = await stderr_task
                        except BaseException:
                            stderr_task.cancel()
                            with contextlib.suppress(BaseException):
                                await stderr_task
                            raise
                    except BaseException:
                        if process.returncode is None:
                            with contextlib.suppress(ProcessLookupError):
                                process.terminate()
                            try:
                                await asyncio.wait_for(process.wait(), timeout=3)
                            except TimeoutError:
                                with contextlib.suppress(ProcessLookupError):
                                    process.kill()
                                with contextlib.suppress(BaseException):
                                    await process.wait()
                        await writer.flush()
                        raise

                stderr_text = stderr.decode("utf-8", errors="replace").strip() if stderr else ""
                if turn_failed_error:
                    raise Exception(f"codex CLI error: {turn_failed_error}")

                if process.returncode != 0:
                    error_msg = (
                        last_error
                        or stderr_text
                        or "\n".join(raw_lines[-5:])
                        or f"codex exited with code {process.returncode}"
                    )
                    raise Exception(f"codex CLI error: {error_msg}")

                if not turn_completed and not content:
                    if last_error:
                        raise Exception(f"codex CLI error: {last_error}")
                    raise Exception("No result found in codex CLI json output")

                final_msg = {
                    "role": "assistant",
                    "content": content,
                    "model": model,
                    "timestamp": int(started_at * 1000),
                }
                if reasoning:
                    final_msg["reasoning"] = reasoning
                await writer.write(final_msg, final=True)
            except FileNotFoundError:
                raise Exception("codex CLI not found in PATH") from None

            cli_result = {
                "thread_id": thread_id,
                "status": "completed" if turn_completed else "ok",
                "response": content,
                "usage": usage,
            }
            if reasoning:
                cli_result["reasoning"] = reasoning

            return ctx.log_json(
                self.to_cli_response(
                    cli_result, chat, started_at, content=content, reasoning=reasoning, context=context
                )
            )

        def to_cli_response(self, cli_response, chat, started_at, content="", reasoning="", context=None):
            """Convert codex CLI result object to OpenAI-compatible format."""
            if context is not None:
                context["providerResponse"] = cli_response

            result_text = cli_response.get("response")
            if result_text is None:
                result_text = content
            if isinstance(result_text, str):
                result_text = result_text.rstrip("\n")

            usage = cli_response.get("usage") or {}
            input_tokens = usage.get("input_tokens", 0)
            output_tokens = usage.get("output_tokens", 0)
            total_tokens = usage.get("total_tokens", input_tokens + output_tokens)
            usage_out = {
                "prompt_tokens": input_tokens,
                "completion_tokens": output_tokens,
                "total_tokens": total_tokens,
            }
            cached_tokens = usage.get("cached_input_tokens") or usage.get("cache_read_tokens")
            if cached_tokens:
                usage_out["prompt_tokens_details"] = {"cached_tokens": cached_tokens}
            reasoning_tokens = usage.get("reasoning_tokens")
            if reasoning_tokens:
                usage_out["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}

            message = {
                "role": "assistant",
                "content": result_text,
            }
            if reasoning:
                message["reasoning"] = reasoning

            duration_ms = int((time.time() - started_at) * 1000)

            return {
                "id": cli_response.get("thread_id", ""),
                "object": "chat.completion",
                "created": int(started_at),
                "model": chat.get("model", ""),
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "stop",
                    }
                ],
                "usage": usage_out,
                "metadata": {
                    "duration": duration_ms,
                    "pricing": "0/0",
                },
            }

    ctx.add_provider(CodexProviderCli)


__install__ = install_codex
