"""Who may talk to the local API.

Binding to 127.0.0.1 keeps other machines out, but not web pages in the user's own browser:
a page whose domain re-resolves to 127.0.0.1 (DNS rebinding) becomes same-origin with the
workbench and could start agent runs. Three checks close that:

1. Host: the Host header must name a loopback host, so a rebinding domain is refused.
2. Origin: requests that change state must come from the workbench's own origin (or carry no
   Origin, as CLI tools do).
3. Token: every /api call except /api/health needs the per-launch token, sent as the
   ``X-Agent-AB-Token`` header or as the cookie set when the user opens the link that
   ``agent-ab serve`` prints.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Iterable
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

TOKEN_HEADER = "X-Agent-AB-Token"
TOKEN_COOKIE = "agent_ab_token"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_PUBLIC_API = {"/api/health"}


def new_token() -> str:
    return secrets.token_urlsafe(24)


def _hostname(host_header: str) -> str:
    """'127.0.0.1:8765' -> '127.0.0.1'; '[::1]:8765' -> '::1'."""

    host = host_header.strip().lower()
    if host.startswith("["):
        return host[1 : host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def cookie_name(host_header: str) -> str:
    """Browsers don't separate cookies by port, so name the cookie after the port: two
    workbenches on different ports then keep their own tokens."""

    host = host_header.strip()
    port = host.rsplit(":", 1)[1] if host.rsplit(":", 1)[-1].isdigit() and ":" in host else "80"
    return f"{TOKEN_COOKIE}_{port}"


def token_ok(request: Request, token: str) -> bool:
    supplied = (
        request.headers.get(TOKEN_HEADER)
        or request.cookies.get(cookie_name(request.headers.get("host", "")))
        or ""
    )
    return hmac.compare_digest(supplied.encode(), token.encode())


def install(app: FastAPI, token: str, allowed_hosts: Iterable[str] = LOOPBACK_HOSTS) -> None:
    allowed = {h.lower().strip("[]") for h in allowed_hosts}
    app.state.token = token

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        host_header = request.headers.get("host", "")
        if _hostname(host_header) not in allowed:
            return JSONResponse({"detail": "host not allowed"}, status_code=403)

        origin = request.headers.get("origin")
        if origin and request.method not in _SAFE_METHODS:
            parts = urlsplit(origin)
            if parts.netloc.lower() != host_header.lower() or parts.scheme not in {"http", "https"}:
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)

        path = request.url.path
        if path == "/" and "token" in request.query_params:
            if not hmac.compare_digest(request.query_params["token"].encode(), token.encode()):
                return JSONResponse({"detail": "invalid token"}, status_code=401)
            # Move the token from the URL into a cookie the browser only sends to this origin.
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(
                cookie_name(host_header), token, httponly=True, samesite="strict", path="/"
            )
            return response

        if path.startswith("/api") and path not in _PUBLIC_API and not token_ok(request, token):
            return JSONResponse(
                {
                    "detail": "missing or invalid access token: open the link that "
                    "`agent-ab serve` printed, or send the X-Agent-AB-Token header"
                },
                status_code=401,
            )
        return await call_next(request)
