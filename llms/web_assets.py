"""Compression and revalidation for the unbundled browser UI."""

import asyncio
import hashlib
import mimetypes
from pathlib import Path
from urllib.parse import quote

from aiohttp import web
from aiohttp.helpers import content_disposition_header


CACHE_RASTER_TYPES = {
    "image/avif", "image/bmp", "image/gif", "image/jpeg", "image/png", "image/tiff",
    "image/vnd.microsoft.icon", "image/webp", "image/x-icon",
}
CACHE_INLINE_TYPES = CACHE_RASTER_TYPES | {
    "text/plain", "audio/aac", "audio/ac3", "audio/aiff", "audio/basic", "audio/flac", "audio/m4a",
    "audio/mp4", "audio/mpeg", "audio/ogg", "audio/wav", "audio/webm", "audio/x-aiff", "audio/x-m4a",
    "audio/x-wav", "video/mp4", "video/mpeg", "video/ogg", "video/quicktime", "video/webm",
}


def untrusted_content_headers():
    return {
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "X-Content-Type-Options": "nosniff",
    }


def cache_file_response(path, content_type, attachment_name=None, modification_date=None):
    """Serve cached bytes as a download unless their type supports inline previews."""
    headers = untrusted_content_headers()
    if content_type not in CACHE_INLINE_TYPES:
        content_type = "application/octet-stream"
        attachment_name = attachment_name or Path(path).name
    if attachment_name is not None:
        filename = Path(attachment_name.replace("\\", "/")).name or Path(path).name
        fallback = "".join(char if " " <= char <= "~" else "_" for char in filename)
        disposition = content_disposition_header("attachment", quote_fields=False, filename=fallback)
        disposition += f"; filename*=UTF-8''{quote(filename, safe='')}"
        if modification_date is not None:
            disposition += f'; modification-date="{modification_date}"'
        headers["Content-Disposition"] = disposition
    headers["Content-Type"] = content_type
    return web.FileResponse(path, headers=headers)


def asset_content_type(resource):
    """Keep browser code types independent of OS MIME registrations."""
    suffix = str(resource).rsplit(".", 1)[-1].lower()
    if suffix in {"js", "mjs"}:
        return "text/javascript"
    if suffix == "css":
        return "text/css"
    return mimetypes.guess_type(str(resource))[0] or "application/octet-stream"


def is_text_asset(content_type):
    return content_type.startswith("text/") or content_type in {
        "application/javascript", "application/json", "application/xml", "image/svg+xml",
    }


@web.middleware
async def compress_responses(request, handler):
    response = await handler(request)
    # Leave streamed completions, SSE, downloads and already compressed responses alone.
    if (
        isinstance(response, web.Response)
        and not response.prepared
        and isinstance(response.body, bytes)
        and len(response.body) >= 1024
        and is_text_asset(response.content_type)
        and "Content-Encoding" not in response.headers
    ):
        response.enable_compression()
        vary = response.headers.get("Vary", "")
        if "accept-encoding" not in vary.lower():
            response.headers["Vary"] = ", ".join(filter(None, [vary, "Accept-Encoding"]))
    return response


async def asset_response(request, resource):
    """Serve filesystem or packaged text assets with an ETag, without stale upgrade caches."""
    content_type = asset_content_type(resource)
    content = await asyncio.to_thread(resource.read_bytes)
    etag = 'W/"' + hashlib.sha256(content).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    matches = request.headers.get("If-None-Match", "").split(",")
    if any(value.strip() == "*" or value.strip().removeprefix("W/") == etag[2:] for value in matches):
        return web.Response(status=304, headers=headers)
    return web.Response(body=content, content_type=content_type, headers=headers, zlib_executor_size=64 * 1024)
