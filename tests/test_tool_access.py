import argparse
import importlib
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import llms.extensions.core_tools as core_tools
import llms.extensions.tools as tools
from llms.request_origin import reject_cross_origin

main = importlib.import_module("llms.main")  # llms.main is also the name of its entry point

ROLES = {"admin": ["Admin"], "bob": []}


class ToolAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = main.AppExtensions(argparse.Namespace(), {})
        self.app.set_auth_provider(main.AuthProvider(self.app))
        for user, roles in ROLES.items():
            self.app.sessions[f"{user}-token"] = {"userName": user, "roles": roles, "created": 1}

        ctx = self.ctx = main.ExtensionContext(self.app, "/tmp/tools")
        self.calls = []

        def run_code_tool(code: str) -> str:
            self.calls.append(code)
            return "ran " + code

        def whoami(user: str = None) -> str:
            return f"user={user}"

        ctx.register_tool(run_code_tool, code_execution=True)
        ctx.register_tool(whoami)

        for target, value in {"g_app": self.app, "g_restrict_local_files": True, "g_config": {}}.items():
            patcher = patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        handlers = {}
        for ext in (tools, core_tools):
            mock = MagicMock(wraps=ctx)
            mock.app = self.app
            mock.error_auth_required = self.app.error_auth_required
            mock.register_tool = MagicMock()
            mock.add_get = MagicMock(side_effect=lambda path, fn: handlers.setdefault(("GET", path), fn))
            mock.add_post = MagicMock(side_effect=lambda path, fn: handlers.setdefault(("POST", path), fn))
            previous = core_tools.g_ctx
            ext.install(mock)
            self.addCleanup(setattr, core_tools, "g_ctx", previous)

        async def public(request):
            return web.Response(text="public")

        server = web.Application(middlewares=[reject_cross_origin(["/public/"], {"error": "origin"})])
        server.router.add_get("/tools", handlers[("GET", "")])
        server.router.add_post("/exec/{name}", handlers[("POST", "exec/{name}")])
        server.router.add_post("/code/{language}/run", handlers[("POST", "code/{language}/run")])
        server.router.add_post("/public/click", public)
        self.client = TestClient(TestServer(server))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, path, user=None, headers=None, **kwargs):
        headers = dict(headers or {})
        if user:
            headers["X-Session-Token"] = f"{user}-token"
        res = await self.client.post(path, headers=headers, **kwargs)
        return res.status, await res.text()

    async def test_exec_requires_sign_in(self):
        for name in ("run_code_tool", "whoami", "missing"):
            self.assertEqual((await self.post(f"/exec/{name}", json={"code": "x"}))[0], 401)
        self.assertEqual(self.calls, [])

    async def test_code_execution_requires_admin(self):
        self.assertEqual((await self.post("/exec/run_code_tool", "bob", json={"code": "x"}))[0], 403)
        self.assertEqual(self.calls, [])
        status, text = await self.post("/exec/run_code_tool", "admin", json={"code": "x"})
        self.assertEqual(status, 200)
        self.assertIn("ran x", text)

    async def test_code_route_requires_admin(self):
        with patch.object(core_tools, "run_python", return_value={"stdout": "ok"}) as run:
            self.assertEqual((await self.post("/code/python/run", data="1"))[0], 401)
            self.assertEqual((await self.post("/code/python/run", "bob", data="1"))[0], 403)
            run.assert_not_called()
            self.assertEqual((await self.post("/code/python/run", "admin", data="1"))[0], 200)
            run.assert_called_once()

    async def test_code_execution_can_be_enabled_for_all_signed_in_users(self):
        with patch.object(main, "g_config", {"code_execution": "all"}):
            self.assertEqual((await self.post("/exec/run_code_tool", "bob", json={"code": "x"}))[0], 200)
            self.assertEqual((await self.post("/exec/run_code_tool", json={"code": "x"}))[0], 401)

    async def test_user_is_always_the_signed_in_user(self):
        _, text = await self.post("/exec/whoami", "bob", json={"user": "admin"})
        self.assertIn("user=bob", text)
        self.app.auth_provider = None
        _, text = await self.post("/exec/whoami", json={"user": "admin"})
        self.assertIn("user=None", text)

    async def test_no_restrictions_without_authentication(self):
        self.app.auth_provider = None
        self.assertEqual((await self.post("/exec/run_code_tool", json={"code": "x"}))[0], 200)

    async def test_code_execution_is_checked_for_chat_and_background_runs(self):
        for context in ({"user": "bob"}, {}, None):
            text, _ = await main.g_exec_tool("run_code_tool", {"code": "x"}, context=context)
            self.assertIn("Access denied", text)
        text, _ = await main.g_exec_tool("run_code_tool", {"code": "x"}, context={"user": "admin"})
        self.assertEqual(text, "ran x")
        # The command line isn't restricted
        with patch.object(main, "g_restrict_local_files", False):
            text, _ = await main.g_exec_tool("run_code_tool", {"code": "x"})
            self.assertEqual(text, "ran x")

    async def test_code_execution_tools_are_only_offered_to_admins(self):
        def names(definitions):
            return {t["function"]["name"] for t in definitions}

        self.assertEqual(names(self.app.create_chat_with_tools({}, user="bob")["tools"]), {"whoami"})
        self.assertEqual(names(self.app.create_chat_with_tools({}, user="admin")["tools"]), {"whoami", "run_code_tool"})
        res = await (await self.client.get("/tools", headers={"X-Session-Token": "bob-token"})).json()
        self.assertEqual(names(res["definitions"]), {"whoami"})
        self.assertEqual(res["groups"], {"custom": ["whoami"]})

    async def test_routes_require_sign_in_unless_public(self):
        ctx = main.ExtensionContext(self.app, "/tmp/myext")
        ctx.add_get("private", None)
        ctx.add_post("both", None)
        ctx.add_get("both", None, public=True)
        ctx.add_static_files("/tmp/myext")
        anonymous, signed_in = MagicMock(query={}, headers={}, cookies={}), MagicMock(query={"session": "bob-token"})

        def access(request, method, path):
            return self.app.can_access_route(request, method, "/ext/myext/" + path)

        self.assertFalse(access(anonymous, "GET", "private"))
        self.assertFalse(access(anonymous, "POST", "both"))
        self.assertTrue(access(anonymous, "GET", "both"))
        self.assertTrue(access(anonymous, "GET", "{path:.*}"))
        self.assertTrue(access(signed_in, "GET", "private"))
        self.app.auth_provider = None
        self.assertTrue(access(anonymous, "GET", "private"))

    async def test_rejects_requests_from_other_websites(self):
        own = f"http://{self.client.server.host}:{self.client.server.port}"
        blocked = [
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": own + "0"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site", "Origin": own},
        ]
        allowed = [
            {},
            {"Origin": own},
            {"Sec-Fetch-Site": "same-origin", "Origin": "https://chat.example"},
            {"Origin": "http://chat.example", "X-Forwarded-Host": "chat.example"},
        ]
        for headers in blocked:
            status, _ = await self.post("/exec/whoami", "bob", headers=headers, json={})
            self.assertEqual(status, 403, headers)
            self.assertEqual((await self.post("/public/click", headers=headers))[0], 200, headers)
        for headers in allowed:
            status, _ = await self.post("/exec/whoami", "bob", headers=headers, json={})
            self.assertEqual(status, 200, headers)

    async def test_registered_code_execution_tools(self):
        import llms.extensions.computer as computer

        ctx = MagicMock()
        computer.install(ctx)
        previous = core_tools.g_ctx
        core_tools.install(ctx)
        core_tools.g_ctx = previous
        code_tools = {
            call.args[0].__name__
            for call in ctx.register_tool.call_args_list
            if call.kwargs.get("code_execution")
        }
        expected = {"run_python", "run_typescript", "run_javascript", "run_csharp", "run_bash", "open", "edit"}
        self.assertEqual(code_tools - {"computer"}, expected)
        # Every other computer tool must validate paths against the signed-in user's directories
        for call in ctx.register_tool.call_args_list:
            if call.kwargs.get("group") == "filesystem":
                properties = main.function_to_tool_definition(call.args[0])["function"]["parameters"]["properties"]
                self.assertIn("user", properties, call.args[0].__name__)


class FileAccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.write("alice/docs/notes.txt", "alice MARKER\n")
        self.write("bob/notes.txt", "bob MARKER SECRET\n")
        self.write("alice-other/notes.txt", "sibling MARKER SECRET\n")
        self.alice = os.path.join(self.root, "alice")
        dirs = {"alice": [self.alice], "bob": [os.path.join(self.root, "bob")]}
        ctx = MagicMock()
        ctx.resolve_allowed_directories.side_effect = lambda user=None: dirs.get(user, [])
        ctx.can_execute_code.side_effect = lambda user=None: user == "admin"
        patcher = patch.object(core_tools, "g_ctx", ctx)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path, contents):
        path = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(contents)

    def grep(self, path=None, user="alice"):
        return core_tools.grep_search("MARKER", path=path, user=user)

    def test_searches_allowed_directories(self):
        self.assertEqual(self.grep(), "docs/notes.txt:1: alice MARKER".replace("/", os.sep))
        for path in ("docs", "docs/notes.txt", os.path.join(self.alice, "docs")):
            self.assertEqual(self.grep(path), "notes.txt:1: alice MARKER")

    def test_denies_other_paths(self):
        for path in ("..", "../bob", "docs/../../bob/notes.txt", self.root, os.path.join(self.root, "alice-other"),
                     os.path.join(self.root, "missing"), "~", "/etc/passwd"):
            self.assertTrue(self.grep(path).startswith("Error: Access denied"), path)

    def test_missing_path_does_not_disclose_directory(self):
        self.assertEqual(self.grep("missing"), "Error: Path 'missing' does not exist.")

    def test_requires_an_allowed_directory(self):
        self.assertIn("No allowed directories", self.grep(user="nobody"))
        self.assertIn("No allowed directories", self.grep(self.root, user="nobody"))
        with patch.object(core_tools.os, "getcwd", return_value=os.path.join(self.root, "bob")):
            self.assertIn("bob MARKER", self.grep(user="admin"))
            self.assertIn("Access denied", self.grep(self.alice, user="admin"))

    def test_read_multiple_files_uses_the_signed_in_users_directories(self):
        import llms.extensions.computer.filesystem as filesystem

        paths = [os.path.join(self.alice, "docs", "notes.txt"), os.path.join(self.root, "bob", "notes.txt")]
        with patch.object(filesystem, "g_ctx", core_tools.g_ctx):
            result = filesystem.read_multiple_files(paths, user="alice")
        self.assertIn("alice MARKER", result)
        self.assertNotIn("SECRET", result)

    @unittest.skipIf(os.name == "nt", "requires symlink privileges")
    def test_does_not_follow_links_outside(self):
        os.symlink(os.path.join(self.root, "bob"), os.path.join(self.alice, "linkdir"))
        os.symlink(os.path.join(self.root, "bob", "notes.txt"), os.path.join(self.alice, "link.txt"))
        self.assertEqual(self.grep(), "docs/notes.txt:1: alice MARKER")
        for path in ("linkdir", "linkdir/notes.txt", "link.txt"):
            self.assertTrue(self.grep(path).startswith("Error: Access denied"), path)

    def test_skill_files_are_limited_to_the_skill(self):
        import llms.extensions.skills as skills

        self.write("skills/demo/SKILL.md", "demo skill")
        self.write("skills/demo/extra.txt", "extra")
        ctx = MagicMock()
        location = os.path.join(self.root, "skills", "demo")
        resolved = {"demo": {"location": location, "files": ["SKILL.md", "extra.txt"]}}
        with patch.object(skills, "resolve_all_skills", return_value=resolved):
            skills.install(ctx)
            skill = next(c.args[0] for c in ctx.register_tool.call_args_list if c.args[0].__name__ == "skill")
            self.assertEqual(skill("demo", "extra.txt"), "extra")
            for file in ("../../bob/notes.txt", os.path.join(self.root, "bob", "notes.txt")):
                result = skill("demo", file)
                self.assertIn("not found in skill", result)
                self.assertNotIn("SECRET", result)


if __name__ == "__main__":
    unittest.main()
