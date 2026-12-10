import os
import tempfile
import unittest
from argparse import Namespace
from importlib import import_module
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from llms.extensions import app as avatar_app

main = import_module("llms.main")
AGENT_AVATAR = "/agents/avatar"
USER_AVATAR = "/avatar/user"
PERSONAL_UPLOAD = "/user/avatar"
SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12"><circle cx="6" cy="6" r="4"/></svg>'


class AvatarSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"LLMS_HOME": temp}))
        self.enterContext(patch.object(main, "g_app"))
        config = self.enterContext(patch.object(main, "g_config", {"defaults": {}}))
        self.host = main.AppExtensions(Namespace(), {})
        self.host.config = config
        self.host.sessions.update({
            "member": {"userName": "member", "roles": []},
            "admin": {"userName": "admin", "roles": ["Admin"]},
            "default": {"userName": "default", "roles": []},
        })
        self.host.set_auth_provider(main.AuthProvider(self.host))
        app_dir = Path(avatar_app.__file__).parent
        with patch.object(avatar_app, "g_db", None):
            avatar_app.install(main.ExtensionContext(self.host, str(app_dir)))
        for close in self.host.shutdown_handlers:
            self.addAsyncCleanup(close)

        app = web.Application()
        for route, handler, kwargs in self.host.server_add_get:
            if route in (AGENT_AVATAR, USER_AVATAR):
                app.router.add_get(route, handler, **kwargs)
        for route, handler, kwargs in self.host.server_add_post:
            if route in (AGENT_AVATAR, PERSONAL_UPLOAD):
                app.router.add_post(route, handler, **kwargs)
        self.client = await self.enterAsyncContext(TestClient(TestServer(app)))

    async def upload(self, path, user=None):
        headers = {"X-Session-Token": user} if user else {}
        data = FormData()
        data.add_field("file", SVG, filename="avatar.svg", content_type="image/svg+xml")
        async with self.client.post(path, data=data, headers=headers) as response:
            return response.status

    def assert_avatar_headers(self, response):
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "image/svg+xml")
        self.assertEqual(response.headers["Content-Security-Policy"], "sandbox; default-src 'none'")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    async def test_admin_only_shared_upload_preserves_existing_file_on_denial(self):
        path = Path(self.host.get_user_path()) / "agent.svg"
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = SVG.replace('r="4"', 'r="5"')
        path.write_text(existing, encoding="utf-8")
        self.assertEqual(await self.upload(AGENT_AVATAR), 401)
        self.assertEqual(await self.upload(AGENT_AVATAR, "member"), 403)
        self.assertEqual(path.read_text(encoding="utf-8"), existing)

        self.assertEqual(await self.upload(AGENT_AVATAR, "admin"), 200)
        async with self.client.get(AGENT_AVATAR) as response:
            self.assert_avatar_headers(response)
            self.assertEqual(await response.text(), SVG)

    async def test_auth_disabled_allows_shared_uploads_and_sandboxes_response(self):
        self.host.set_auth_provider(None)
        self.assertEqual(await self.upload(AGENT_AVATAR), 200)
        async with self.client.get(AGENT_AVATAR) as response:
            self.assert_avatar_headers(response)
            self.assertEqual(await response.text(), SVG)

    async def test_personal_upload_stays_private_and_both_fallbacks_are_sandboxed(self):
        for path in (AGENT_AVATAR, USER_AVATAR):
            async with self.client.get(path + "?theme=dark") as response:
                self.assert_avatar_headers(response)
                svg = ElementTree.fromstring(await response.text())
                self.assertEqual(svg.tag, "{http://www.w3.org/2000/svg}svg")
                self.assertTrue(svg.attrib["color"].startswith("#"))

        self.assertEqual(await self.upload(PERSONAL_UPLOAD), 401)
        self.assertEqual(await self.upload(PERSONAL_UPLOAD, "default"), 403)
        self.assertFalse((Path(self.host.get_user_path()) / "avatar.svg").exists())
        self.assertEqual(await self.upload(PERSONAL_UPLOAD, "member"), 200)

        async with self.client.get(USER_AVATAR, headers={"X-Session-Token": "member"}) as response:
            self.assert_avatar_headers(response)
            self.assertEqual(await response.text(), SVG)
        async with self.client.get(USER_AVATAR, headers={"X-Session-Token": "admin"}) as response:
            self.assert_avatar_headers(response)
            self.assertNotEqual(await response.text(), SVG)
