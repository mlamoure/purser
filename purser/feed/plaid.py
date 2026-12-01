"""Plaid API client: no SDK, just the HTTP calls Purser makes (#688, DESIGN §7).

One Purser talks to ONE Plaid environment, chosen with the keys (Sandbox or
Production) and stored with them; no request parameter can switch it. Every
call goes to that environment's host and nowhere else: the endpoint is a
fixed path, redirects are not followed and proxies from the environment are
ignored, so neither a key nor an access token can be sent anywhere but Plaid.

Secrets: the client id and secret travel in headers, an access token or a
public token in the JSON body (Plaid's API has no other place for them).
None of them is ever logged, archived or put in an exception: ``PlaidError``
carries only the endpoint, the HTTP status and Plaid's ``error_type``,
``error_code`` and ``request_id``. Plaid's ``error_message`` and
``display_message`` are left out on purpose, because an error body may echo
request fields.

Numbers: every response is parsed with ``parse_float=Decimal`` (guardrail 1),
so no float exists between the wire and the ledger. Nesting is bounded
(``MAX_DEPTH``): a body nested deeper than any answer Plaid documents is no
JSON Purser reads, never a ``RecursionError`` further on.

Text: ``storable`` is the one check every string taken from Plaid passes
before Purser keeps it: Postgres stores no NUL character and no text that is
not valid Unicode (a lone surrogate, as a ``\\ud800`` escape decodes to).
"""

import json
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx

from purser.logging import get_logger

log = get_logger(__name__)

SANDBOX = "sandbox"
PRODUCTION = "production"
HOSTS: dict[str, str] = {
    SANDBOX: "https://sandbox.plaid.com",
    PRODUCTION: "https://production.plaid.com",
}
ENVIRONMENTS = tuple(HOSTS)
# The API version every request asks for, so a change of Plaid's default
# cannot change a response's shape under Purser.
API_VERSION = "2020-09-14"
TIMEOUT_SECONDS = 60
_ENDPOINT = re.compile(r"/[a-z_]+(?:/[a-z_]+)+")

# Error codes Plaid uses for keys it does not accept (INVALID_INPUT).
KEY_ERROR_CODES = frozenset(
    {"INVALID_API_KEYS", "INVALID_CLIENT_ID", "INVALID_SECRET", "UNAUTHORIZED_ENVIRONMENT"}
)
# Purser's own refusals, never Plaid's (#961): stored keys a request header
# cannot carry (``error_type`` ``PURSER``), and an answer whose shape or
# numbers Purser cannot read (``error_type`` ``INVALID_RESPONSE``).
KEYS_NOT_SENDABLE = "KEYS_NOT_PRINTABLE_ASCII"
INVALID_RESPONSE = "INVALID_RESPONSE"


def sendable(value: str) -> bool:
    """Whether a key can travel in a request header: printable ASCII."""
    return value.isascii() and value.isprintable()


# Tests replace this with an ``httpx.MockTransport`` (no test reaches Plaid).
transport_override: httpx.BaseTransport | None = None


@dataclass(frozen=True)
class Keys:
    """A Plaid team's keys for one environment. ``repr`` never shows them."""

    environment: str
    client_id: str = field(repr=False)
    secret: str = field(repr=False)

    def __post_init__(self) -> None:
        if self.environment not in HOSTS:
            raise ValueError(f"unknown Plaid environment {self.environment!r}")

    @property
    def host(self) -> str:
        return HOSTS[self.environment]


class PlaidError(Exception):
    """A Plaid call that failed or was refused. Carries no secret and none of
    the error body's free text."""

    def __init__(
        self,
        endpoint: str,
        *,
        status: int | None,
        error_type: str | None,
        error_code: str | None,
        request_id: str | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.status = status
        self.error_type = error_type
        self.error_code = error_code
        self.request_id = request_id
        what = "/".join(part for part in (error_type, error_code) if part) or "no error code"
        where = f" (request {request_id})" if request_id else ""
        super().__init__(f"Plaid {endpoint} failed: {what}{where}")

    @property
    def keys_rejected(self) -> bool:
        return self.error_code in KEY_ERROR_CODES

    @property
    def rate_limited(self) -> bool:
        return self.error_type == "RATE_LIMIT_EXCEEDED"

    def as_dict(self) -> dict[str, str | int | None]:
        """What may be stored or shown: never the error body's text."""
        return {
            "endpoint": self.endpoint,
            "status": self.status,
            "error_type": self.error_type,
            "error_code": self.error_code,
            "request_id": self.request_id,
        }


@dataclass(frozen=True)
class Response:
    """One answer, its body kept verbatim for the archive."""

    endpoint: str
    status: int
    text: str

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        return parse(self.text)

    def error(self) -> PlaidError | None:
        """The error this answer carries, or None for a success. A 2xx whose
        body is no JSON object, or any answer whose ``error_code`` is no
        string, is ``INVALID_RESPONSE`` (#961): no caller reads into it."""
        body = _safe_parse(self.text)
        code = body.get("error_code") if isinstance(body, dict) else None
        if (self.ok and not isinstance(body, dict)) or not isinstance(code, str | None):
            return PlaidError(
                self.endpoint, status=self.status, error_type=INVALID_RESPONSE, error_code=None
            )
        if self.ok and not code:
            return None
        body = body if isinstance(body, dict) else {}
        return PlaidError(
            self.endpoint,
            status=self.status,
            error_type=_text(body.get("error_type")),
            error_code=_text(code),
            request_id=_text(body.get("request_id")),
        )


# The deepest nesting Purser reads in a Plaid body. Plaid's answers nest a few
# levels (an answer, its list, an object, a nested object such as a holding's
# tax lots); the walks over a parsed answer recurse once per level, so a
# deeper body is refused here rather than ending in a RecursionError.
MAX_DEPTH = 32


def parse(text: str) -> Any:
    """A Plaid body as JSON with every fractional number a ``Decimal``.
    ``ValueError`` when it is no JSON, or nested deeper than ``MAX_DEPTH``."""
    try:
        value = json.loads(text, parse_float=Decimal)
    except RecursionError:
        raise ValueError("a Plaid body nested too deeply to read") from None
    if _deeper_than(value, MAX_DEPTH):
        raise ValueError("a Plaid body nested too deeply to read")
    return value


def _deeper_than(value: Any, limit: int) -> bool:
    """Whether ``value`` nests objects or arrays more than ``limit`` deep
    (iterative: it never recurses itself)."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        children = node.values() if isinstance(node, dict) else node
        if depth > limit:
            return True
        stack.extend((c, depth + 1) for c in children if isinstance(c, (dict, list)))
    return False


def storable(value: str) -> bool:
    """Whether Postgres can store ``value`` as text: no NUL character, and
    valid Unicode (no lone surrogate). The one text check for strings taken
    from Plaid."""
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _safe_parse(text: str) -> Any:
    try:
        return parse(text)
    except ValueError:
        return None


def _text(value: Any) -> str | None:
    """A code Plaid states (``error_type``, ``error_code``, ``request_id``),
    or None when it is no text Purser can store: it reaches events, audit
    rows and log lines."""
    return value if isinstance(value, str) and value and storable(value) else None


def _http() -> httpx.Client:
    return httpx.Client(
        timeout=TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        transport=transport_override,
    )


def request(
    keys: Keys,
    endpoint: str,
    body: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> Response:
    """POST ``body`` to ``endpoint`` at the keys' environment and return the
    answer, error or not. A transport failure raises ``PlaidError`` with the
    exception's type only (its text can carry the request)."""
    if not _ENDPOINT.fullmatch(endpoint):
        raise ValueError(f"not a Plaid endpoint: {endpoint!r}")
    if not (sendable(keys.client_id) and sendable(keys.secret)):
        # Keys stored before ``set_keys`` refused them (#961): httpx would
        # raise UnicodeEncodeError building the headers, outside every
        # caller's error path.
        raise PlaidError(endpoint, status=None, error_type="PURSER", error_code=KEYS_NOT_SENDABLE)
    headers = {
        "Content-Type": "application/json",
        "PLAID-CLIENT-ID": keys.client_id,
        "PLAID-SECRET": keys.secret,
        "Plaid-Version": API_VERSION,
    }
    try:
        with nullcontext(client) if client is not None else _http() as http:
            resp = http.post(keys.host + endpoint, content=json.dumps(body), headers=headers)
    except httpx.HTTPError as exc:
        raise PlaidError(
            endpoint, status=None, error_type="TRANSPORT", error_code=type(exc).__name__
        ) from None
    answer = Response(endpoint=endpoint, status=resp.status_code, text=resp.text)
    if not answer.ok:
        failure = answer.error()
        log.info(
            "plaid call refused",
            endpoint=endpoint,
            status=answer.status,
            error_type=failure.error_type if failure else None,
            error_code=failure.error_code if failure else None,
            request_id=failure.request_id if failure else None,
        )
    return answer


def call(
    keys: Keys,
    endpoint: str,
    body: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> Any:
    """``request`` that raises ``PlaidError`` on a refusal and returns the
    parsed body otherwise."""
    answer = request(keys, endpoint, body, client=client)
    failure = answer.error()
    if failure is not None:
        raise failure
    try:
        return answer.json()
    except ValueError:
        raise PlaidError(
            endpoint, status=answer.status, error_type=INVALID_RESPONSE, error_code=None
        ) from None
