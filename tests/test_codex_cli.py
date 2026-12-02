"""Tests for CodexProviderCli (@ai-sdk/codex-cli) using the local codex CLI."""

import base64
import importlib
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from llms.extensions.providers.codex import install_codex

main_mod = sys.modules.get("llms.main") or importlib.import_module("llms.main")


class _FakeStdin:
    def __init__(self):
        self.buffer = bytearray()
        self.closed = False

    def write(self, data):
        self.buffer.extend(data)

    async def drain(self):
        return None

    def close(self):
        self.closed = True


class _FakeStdout:
    def __init__(self, lines):
        self._lines = [line.encode("utf-8") if isinstance(line, str) else line for line in lines]

    def __aiter__(self):
        self._iter = iter(self._lines)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration from None


class _FakeStderr:
    def __init__(self, text=""):
        self._data = text.encode("utf-8")

    async def read(self):
        return self._data


class _FakeProcess:
    def __init__(self, stdout_lines=None, stderr_text="", returncode=0):
        self.stdin = _FakeStdin()
        self.stdout = _FakeStdout(stdout_lines or [])
        self.stderr = _FakeStderr(stderr_text)
        self.returncode = returncode
        self.terminated = False

    async def wait(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


class CodexCliProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.providers = []
        self.ctx = SimpleNamespace(
            add_provider=lambda p: self.providers.append(p),
            log=lambda msg: None,
            dbg=lambda msg: None,
            log_json=lambda obj: obj,
            threads=None,
        )
        install_codex(self.ctx)
        self.cli_cls = next(p for p in self.providers if p.sdk == "@ai-sdk/codex-cli")

    def _make_provider(self, **kwargs):
        defaults = {
            "id": "codex",
            "name": "Codex",
            "models": {
                "gpt-5.3-codex": {
                    "id": "gpt-5.3-codex",
                    "name": "GPT-5.3 Codex",
                    "tool_call": True,
                    "cost": {"input": 1.0, "output": 2.0},
                },
                "gpt-5.4": {
                    "id": "gpt-5.4",
                    "name": "GPT-5.4",
                    "tool_call": True,
                    "cost": {"input": 2.0, "output": 4.0},
                },
            },
        }
        defaults.update(kwargs)
        return self.cli_cls(**defaults)

    def test_validate_requires_codex_in_path(self):
        provider = self._make_provider()
        self.assertFalse(provider.models["gpt-5.3-codex"]["tool_call"])
        with patch("llms.extensions.providers.codex.shutil.which", return_value=None):
            self.assertIn("codex", provider.validate())
        with patch("llms.extensions.providers.codex.shutil.which", return_value="/usr/local/bin/codex"):
            self.assertIsNone(provider.validate())

    def test_inherits_openai_models_from_catalog(self):
        catalog = {
            "openai": {
                "id": "openai",
                "name": "OpenAI",
                "models": {
                    "gpt-5.3-codex": {
                        "id": "gpt-5.3-codex",
                        "name": "GPT-5.3 Codex",
                        "tool_call": True,
                        "cost": {"input": 1.0, "output": 2.0},
                    },
                    "o3": {
                        "id": "o3",
                        "name": "o3",
                        "tool_call": True,
                    },
                },
            }
        }
        with patch.object(main_mod, "g_providers", catalog):
            provider = self.cli_cls(id="codex", name="Codex")

        self.assertEqual(set(provider.models.keys()), {"gpt-5.3-codex", "o3"})
        self.assertFalse(provider.models["gpt-5.3-codex"]["tool_call"])
        # Original openai catalog should not be mutated
        self.assertTrue(catalog["openai"]["models"]["gpt-5.3-codex"]["tool_call"])
        self.assertEqual(provider.provider_model("GPT-5.3 Codex"), "gpt-5.3-codex")
        self.assertEqual(provider.provider_model("codex/gpt-5.3-codex"), "gpt-5.3-codex")
        self.assertEqual(provider.provider_model("codex/gpt-future"), "gpt-future")
        self.assertIsNone(provider.provider_model("claude-sonnet"))

    async def test_chat_streams_and_maps_response(self):
        provider = self._make_provider()
        events = [
            json.dumps({"type": "thread.started", "thread_id": "thread-123"}) + "\n",
            json.dumps({"type": "turn.started"}) + "\n",
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "r_1", "type": "reasoning", "text": "Thinking briefly."},
                }
            )
            + "\n",
            json.dumps(
                {
                    "type": "item.updated",
                    "item": {"id": "item_1", "type": "agent_message", "text": "Hello "},
                }
            )
            + "\n",
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "item_1", "type": "agent_message", "text": "Hello world!\n"},
                }
            )
            + "\n",
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 120,
                        "cached_input_tokens": 40,
                        "output_tokens": 15,
                    },
                }
            )
            + "\n",
        ]
        proc = _FakeProcess(stdout_lines=events, returncode=0)

        chat = {
            "model": "gpt-5.3-codex",
            "reasoning": {"reasoning_effort": "low"},
            "messages": [
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": "First"},
                {"role": "assistant", "content": "Ack"},
                {"role": "user", "content": "Say hello"},
            ],
        }
        context = {"nostore": True}

        with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
            result = await provider.chat(chat, context=context)

        cmd = list(mock_exec.call_args.args)
        self.assertEqual(
            cmd,
            [
                "codex",
                "exec",
                "--json",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--color",
                "never",
                "--model",
                "gpt-5.3-codex",
                "-c",
                'model_reasoning_effort="low"',
                "-",
            ],
        )
        sent_prompt = proc.stdin.buffer.decode("utf-8")
        self.assertIn("System instructions:\nBe brief.", sent_prompt)
        self.assertIn("Previous conversation:\n[user]: First\n\n[assistant]: Ack", sent_prompt)
        self.assertIn("Say hello", sent_prompt)

        self.assertEqual(result["id"], "thread-123")
        self.assertEqual(result["choices"][0]["message"]["content"], "Hello world!")
        self.assertEqual(result["choices"][0]["message"]["reasoning"], "Thinking briefly.")
        self.assertEqual(result["choices"][0]["finish_reason"], "stop")
        self.assertEqual(result["usage"]["prompt_tokens"], 120)
        self.assertEqual(result["usage"]["completion_tokens"], 15)
        self.assertEqual(result["usage"]["total_tokens"], 135)
        self.assertEqual(result["usage"]["prompt_tokens_details"]["cached_tokens"], 40)
        self.assertEqual(result["metadata"]["pricing"], "0/0")

    async def test_chat_raises_on_turn_failed(self):
        provider = self._make_provider()
        events = [
            json.dumps({"type": "thread.started", "thread_id": "t-err"}) + "\n",
            json.dumps({"type": "turn.started"}) + "\n",
            json.dumps({"type": "error", "message": "usage limit reached"}) + "\n",
            json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}}) + "\n",
        ]
        proc = _FakeProcess(stdout_lines=events, returncode=0)

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            with self.assertRaisesRegex(Exception, "usage limit reached"):
                await provider.chat(
                    {"model": "gpt-5.3-codex", "messages": [{"role": "user", "content": "hi"}]},
                    context={"nostore": True},
                )

    async def test_chat_materializes_attachments_and_output_schema(self):
        provider = self._make_provider()
        png_bytes = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
        )
        wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "
        seen_files = {}
        seen_cmd = []

        events = [
            json.dumps({"type": "thread.started", "thread_id": "t-media"}) + "\n",
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "item_1", "type": "agent_message", "text": '{"ok": true}'},
                }
            )
            + "\n",
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 50, "output_tokens": 5},
                }
            )
            + "\n",
        ]
        proc = _FakeProcess(stdout_lines=events, returncode=0)

        async def fake_exec(*args, **kwargs):
            seen_cmd.extend(args)
            cwd = kwargs.get("cwd")
            for name in os.listdir(cwd):
                with open(os.path.join(cwd, name), "rb") as f:
                    seen_files[name] = f.read()
            return proc

        chat = {
            "model": "gpt-5.3-codex",
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "test_schema",
                    "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                },
            },
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Inspect both."},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64," + base64.b64encode(png_bytes).decode()},
                        },
                        {
                            "type": "input_audio",
                            "input_audio": {"data": base64.b64encode(wav_bytes).decode(), "format": "wav"},
                        },
                    ],
                }
            ],
        }

        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            res = await provider.chat(chat, context={"nostore": True})

        self.assertEqual(seen_files["attachment_1.png"], png_bytes)
        self.assertEqual(seen_files["attachment_2.wav"], wav_bytes)
        self.assertIn("output_schema.json", seen_files)
        self.assertEqual(json.loads(seen_files["output_schema.json"]), {"type": "object", "properties": {"ok": {"type": "boolean"}}})
        self.assertIn("--image", seen_cmd)
        self.assertTrue(any(arg.endswith("attachment_1.png") for arg in seen_cmd))
        self.assertIn("--output-schema", seen_cmd)
        self.assertTrue(any(arg.endswith("output_schema.json") for arg in seen_cmd))
        sent_prompt = proc.stdin.buffer.decode("utf-8")
        self.assertIn("[Attached image: attachment_1.png (image/png)]", sent_prompt)
        self.assertIn("[Attached audio: attachment_2.wav (audio/wav)]", sent_prompt)
        self.assertEqual(res["choices"][0]["message"]["content"], '{"ok": true}')

    async def test_chat_rejects_non_text_modalities(self):
        provider = self._make_provider()
        with self.assertRaisesRegex(Exception, "text responses only"):
            await provider.chat(
                {
                    "model": "gpt-5.3-codex",
                    "modalities": ["image"],
                    "messages": [{"role": "user", "content": "draw a cat"}],
                },
                context={"nostore": True},
            )


if __name__ == "__main__":
    unittest.main()
