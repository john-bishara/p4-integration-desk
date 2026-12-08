"""HTTP-level guards: the Host-header allowlist (DNS rebinding, M-6) and the security response headers (L-8).

Both are plain ASGI middleware so they also cover the static files, the webhook receiver and error pages.
"""
import logging

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Everything the pages load: their own /static files and the Google Fonts stylesheet and font files.
# The hosted Space is shown inside an iframe on huggingface.co, so that origin (and the Space's own) may frame it.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; object-src 'none'; "
       "frame-ancestors 'self' https://huggingface.co https://*.hf.space; base-uri 'none'; form-action 'self'")
PERMISSIONS_POLICY = ("accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), "
                      "payment=(), usb=(), interest-cohort=()")
HSTS = "max-age=31536000"
MAX_LOGGED_REFUSED_HOSTS = 20  # distinct refused names logged per process (a flood of names cannot fill the log)
log = logging.getLogger("desk.security")
# Host names of the in-process clients: Starlette's TestClient and the httpx.ASGITransport clients that replay
# deliveries (desk/tools.py), inject faults (desk/faults.py) and build eval and benchmark cases. They are admitted
# only when scope["server"] names the same host. An in-process client puts its URL's host there; a server on a
# socket (uvicorn) puts the local IP address there, which a remote client cannot change. So a rebound page that
# sends `Host: testserver` still gets 400 (branch review L-5).
IN_PROCESS_HOSTS = ("testserver", "desk.internal")


def host_name(host_header: str) -> str:
    """The host part of a Host header, lower case, without the port. IPv6 literals keep their brackets."""
    host = host_header.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def host_allowed(host_header: str, allowed: tuple | list) -> bool:
    name = host_name(host_header)
    if not name:
        return False
    for pattern in allowed:
        if pattern == "*" or pattern == name:
            return True
        if pattern.startswith("*.") and name.endswith(pattern[1:]) and len(name) > len(pattern) - 1:
            return True
    return False


def in_process(scope: Scope, host_header: str) -> bool:
    """The request names an in-process client's host and comes from that in-process client (see IN_PROCESS_HOSTS)."""
    name = host_name(host_header)
    server = scope.get("server")
    return name in IN_PROCESS_HOSTS and bool(server) and str(server[0]).lower() == name


class HostAllowlist:
    """Answer 400 to a request whose Host header is not on the list. A page on an attacker's domain that
    re-binds its DNS name to 127.0.0.1 still sends its own name as Host, so it never reaches the desk."""

    def __init__(self, app: ASGIApp, allowed: tuple | list):
        self.app, self.allowed = app, tuple(h.lower() for h in allowed)
        self.logged: set[str] = set()

    def _log_refused(self, host: str) -> None:
        """The first refusal of each name, so a hosting proxy's unexpected Host can be found (docs/DEPLOY.md)."""
        name = host_name(host)[:100]
        if name in self.logged or len(self.logged) >= MAX_LOGGED_REFUSED_HOSTS:
            return
        self.logged.add(name)
        log.warning("refused Host header %r (not in ALLOWED_HOSTS); later refusals of it are not logged", name)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            host = Headers(scope=scope).get("host", "")
            if not (host_allowed(host, self.allowed) or in_process(scope, host)):
                self._log_refused(host)
                await PlainTextResponse("Invalid host header", status_code=400)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class SecurityHeaders:
    """Add the security headers to every HTTP response (pages, JSON, static files, errors)."""

    def __init__(self, app: ASGIApp, hsts: bool = False):
        self.app = app
        self.headers = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"same-origin"),
                        (b"permissions-policy", PERMISSIONS_POLICY.encode()),
                        (b"content-security-policy", CSP.encode())]
        if hsts:
            self.headers.append((b"strict-transport-security", HSTS.encode()))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                present = {k.lower() for k, _ in message.get("headers", [])}
                message = {**message, "headers": [*message.get("headers", []),
                                                  *[(k, v) for k, v in self.headers if k not in present]]}
            await send(message)

        await self.app(scope, receive, send_with_headers)
