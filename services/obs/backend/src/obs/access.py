"""Require operator credentials on public dashboards, independent of node credentials."""

import base64
import os
import re
import secrets

from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send


def public_domain() -> str:
    domain = os.getenv("DEMO_DOMAIN", "").strip().lower()
    if domain and (
        len(domain) > 253
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in domain.split(".")
        )
    ):
        raise ValueError("DEMO_DOMAIN must be a hostname without scheme, path or port")
    if not domain and os.getenv("DEMO_HOST", "127.0.0.1") not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Set DEMO_DOMAIN before exposing demonstration")
    if domain:
        password = os.getenv("DEMO_PASSWORD", "")
        token = os.getenv("TELEMETRY_TOKEN", "")
        if not password.strip() or not token.strip() or token == password:
            raise ValueError("Set distinct DEMO_PASSWORD and TELEMETRY_TOKEN")
    return domain


class OperatorAccess:
    def __init__(self, app: ASGIApp):
        self.app = app
        self.auth = b"Basic " + base64.b64encode(("demo:" + os.environ["DEMO_PASSWORD"]).encode())

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http" and (scope["method"], scope["path"]) not in {
            ("GET", "/health"),
            ("POST", "/api/nodes"),
        }:
            supplied = Headers(scope=scope).get("authorization", "").encode()
            if not secrets.compare_digest(supplied, self.auth):
                response = Response(
                    status_code=401,
                    headers={
                        "WWW-Authenticate": 'Basic realm="PM Wallet", charset="UTF-8"',
                        "Cache-Control": "no-store",
                    },
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
