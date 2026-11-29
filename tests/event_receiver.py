"""A local MCP Events webhook receiver for tests (#721): answers the
verification challenge and records deliveries, checking every signature
with an independent Standard Webhooks implementation (written from the
Standard Webhooks specification, not from Purser's code). Tests never reach
the network: Purser's callback client is swapped for one whose transport is
this receiver."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

import httpx
import pytest

TOLERANCE_SECONDS = 300


def new_secret(size: int = 32) -> str:
    """A Standard Webhooks symmetric secret, as a client SDK makes one."""
    return "whsec_" + base64.b64encode(secrets.token_bytes(size)).decode()


def standard_webhooks_verify(secret: str, headers: httpx.Headers, body: bytes) -> bool:
    """Standard Webhooks, symmetric (v1) verification: HMAC-SHA256 keyed with
    the base64-decoded secret over ``{id}.{timestamp}.{body}``, base64
    encoded; any of the space-separated ``v1,`` signatures may match; the
    timestamp must be within five minutes."""
    msg_id = headers.get("webhook-id")
    stamp = headers.get("webhook-timestamp")
    signatures = headers.get("webhook-signature")
    if not (msg_id and stamp and signatures):
        return False
    if abs(time.time() - int(stamp)) > TOLERANCE_SECONDS:
        return False
    key = base64.b64decode(secret.split("_", 1)[1])
    to_sign = msg_id.encode() + b"." + stamp.encode() + b"." + body
    expected = base64.b64encode(hmac.new(key, to_sign, hashlib.sha256).digest()).decode()
    for signature in signatures.split(" "):
        version, _, value = signature.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return True
    return False


class Receiver:
    """Records what Purser POSTs. ``secrets`` are the signing secrets this
    receiver was given; ``status`` answers event deliveries; ``echo`` False
    makes it fail the verification challenge."""

    def __init__(self, *secrets_: str) -> None:
        self.secrets = list(secrets_)
        self.status = 200
        self.echo = True
        self.requests: list[httpx.Request] = []
        self.unverified: list[httpx.Request] = []

    def verified_by(self, request: httpx.Request) -> list[str]:
        return [
            s for s in self.secrets if standard_webhooks_verify(s, request.headers, request.content)
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if not self.verified_by(request):
            self.unverified.append(request)
            return httpx.Response(401)
        self.requests.append(request)
        body = json.loads(request.content)
        if body.get("type") == "verification":
            if not self.echo:
                return httpx.Response(200, json={"challenge": "wrong"})
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(self.status)

    def bodies(self, kind: str = "event") -> list[dict[str, Any]]:
        out = []
        for request in self.requests:
            body = json.loads(request.content)
            if (kind == "event" and "type" not in body) or body.get("type") == kind:
                out.append(body)
        return out

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from purser import event_subscriptions

        transport = httpx.MockTransport(self.handler)
        monkeypatch.setattr(
            event_subscriptions,
            "http_client",
            lambda: httpx.AsyncClient(transport=transport, follow_redirects=False),
        )
