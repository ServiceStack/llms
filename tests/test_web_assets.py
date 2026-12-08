import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from llms.web_assets import asset_content_type, asset_response, cache_file_response, compress_responses


class TestAssetContentTypes(unittest.IsolatedAsyncioTestCase):
    async def test_browser_assets_ignore_os_mime_registrations(self):
        with tempfile.TemporaryDirectory() as directory:
            for suffix, expected in (("mjs", "text/javascript"), ("js", "text/javascript"), ("css", "text/css")):
                for guessed in ("text/plain", "application/octet-stream", None):
                    with self.subTest(suffix=suffix, guessed=guessed):
                        path = Path(directory) / ("asset." + suffix)
                        path.write_bytes(b"/* browser asset */")
                        with patch("llms.web_assets.mimetypes.guess_type", return_value=(guessed, None)):
                            self.assertEqual(asset_content_type(path), expected)
                            response = await asset_response(make_mocked_request("GET", "/asset"), path)
                        self.assertEqual(response.content_type, expected)
                        self.assertEqual(response.body, path.read_bytes())


class TestWebAssets(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "module.mjs"
        self.content = b"export const message = 'hello';\n" * 1000
        self.path.write_bytes(self.content)

        async def asset(request):
            return await asset_response(request, self.path)

        async def models(request):
            return web.json_response({"models": ["example-model"] * 1000})

        async def stream(request):
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(b"data: hello\n\n")
            return response

        app = web.Application(middlewares=[compress_responses])
        app.router.add_get("/asset", asset)
        app.router.add_get("/models", models)
        app.router.add_get("/stream", stream)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.directory.cleanup()

    async def test_compressed_asset_preserves_content(self):
        response = await self.client.get("/asset", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertIn("Accept-Encoding", response.headers["Vary"])
        self.assertEqual(await response.read(), self.content)

    async def test_identity_asset_and_head(self):
        response = await self.client.get("/asset", headers={"Accept-Encoding": "identity"})
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertEqual(await response.read(), self.content)
        head = await self.client.head("/asset")
        self.assertEqual(await head.read(), b"")
        self.assertIn("ETag", head.headers)

    async def test_revalidation_and_updated_assets(self):
        response = await self.client.get("/asset")
        etag = response.headers["ETag"]
        await response.read()
        for validator in (etag, etag.removeprefix("W/"), '"other", ' + etag, "*"):
            cached = await self.client.get("/asset", headers={"If-None-Match": validator})
            self.assertEqual(cached.status, 304)
            self.assertEqual(await cached.read(), b"")
        self.path.write_bytes(b"changed")
        updated = await self.client.get("/asset", headers={"If-None-Match": etag})
        self.assertEqual(updated.status, 200)
        self.assertNotEqual(updated.headers["ETag"], etag)
        self.assertEqual(await updated.read(), b"changed")

    async def test_large_json_compression(self):
        response = await self.client.get("/models", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        self.assertEqual(len((await response.json())["models"]), 1000)

    async def test_event_stream_is_not_buffered_or_compressed(self):
        response = await self.client.get("/stream", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertEqual(await response.read(), b"data: hello\n\n")


class TestCacheFiles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "cached-file"
        self.content = b"Cached attachment"
        self.path.write_bytes(self.content)

        async def cache(request):
            return cache_file_response(
                self.path,
                request.query["type"],
                attachment_name='a résumé "copy".png' if "download" in request.query else None,
            )

        app = web.Application()
        app.router.add_get("/cache", cache)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_active_and_unknown_types_are_downloads(self):
        for mimetype in ("text/html", "image/svg+xml", "application/pdf", "application/unknown"):
            for method in ("GET", "HEAD"):
                with self.subTest(mimetype=mimetype, method=method):
                    response = await self.client.request(method, "/cache", params={"type": mimetype})
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers["Content-Disposition"].split(";")[0], "attachment")
                    self.assertEqual(response.content_type, "application/octet-stream")
                    self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(response.headers["Content-Security-Policy"], "sandbox; default-src 'none'")
                    self.assertEqual(await response.read(), self.content if method == "GET" else b"")

    async def test_media_preview_and_explicit_download(self):
        preview = await self.client.get("/cache", params={"type": "image/png"})
        self.assertEqual(preview.content_type, "image/png")
        self.assertNotIn("Content-Disposition", preview.headers)
        self.assertEqual(preview.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(preview.headers["Content-Security-Policy"], "sandbox; default-src 'none'")
        self.assertEqual(await preview.read(), self.content)

        download = await self.client.get("/cache", params={"type": "image/png", "download": ""})
        self.assertEqual(download.content_type, "image/png")
        self.assertEqual(download.content_disposition.type, "attachment")
        self.assertEqual(download.content_disposition.filename, 'a résumé "copy".png')
        self.assertEqual(await download.read(), self.content)
