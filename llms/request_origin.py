"""Reject state-changing requests made by other websites through a user's browser."""
from urllib.parse import urlsplit

from aiohttp import web

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def is_cross_origin(request) -> bool:
    """
    Whether a browser sent this request from another origin. Clients that aren't browsers send
    neither header and are allowed, as they can't be made to act with a user's network access.
    """
    # Not forgeable by websites, but browsers only send it to HTTPS and localhost URLs
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if fetch_site:
        return fetch_site not in ("same-origin", "none")
    origin = request.headers.get("Origin")
    if origin is None:
        return False
    # "null" and malformed origins have no host and never match
    host = urlsplit(origin).netloc.lower()
    hosts = {request.host.lower(), request.headers.get("X-Forwarded-Host", "").lower()}
    return not host or host not in hosts


def reject_cross_origin(allowed_prefixes, error_response):
    """Middleware blocking cross-origin writes, except to paths which manage their own origins."""

    @web.middleware
    async def middleware(request, handler):
        if (
            request.method not in SAFE_METHODS
            and not request.path.startswith(tuple(allowed_prefixes))
            and is_cross_origin(request)
        ):
            return web.json_response(error_response, status=403)
        return await handler(request)

    return middleware
