"""Ask the person before a consequential write (#722, decision 151).

MCP elicitation lets a server pause a tool call and ask the person, not the
model, through the client's own dialog. Purser asks only when a person chose
so in Settings ("Ask me before", ``appsettings.ask_before``): ``never`` (the
default, today's behaviour), ``when_supported`` (ask when the client can,
otherwise go ahead) or ``always`` (ask, and refuse when the client cannot).

Two questions exist:

* **Confirm** — declared on a tool's registration (``audited_tool(ask=Ask(...))``),
  so the list of writes that ask is visible in one place. ``Ask.question``
  builds the question from the call, in a session that is always rolled back
  (a dry run of the same service where one exists); it returns ``None`` when
  the call needs no question (a dry run, nothing would be posted).
* **Which account** — an ``account`` argument that is neither an id nor an
  account path but names several accounts (by name or by the last label of
  their path) is put to the person as a choice. Today that reference fails
  with "account path ... not found" in ``ledger.resolve_account``, the single
  place MCP account references are resolved; with ``never``, or a client that
  cannot ask, it still does.

Both protocol eras: on 2026-07-28 the tool returns an ``input_required``
result and the client retries the same call with the answer, so this runs
twice and nothing is written before the answer. A confirmation's key is a
digest of its text, so an answer counts only for the question as it stands on
the retry: when the figure moved in between, the person is asked again. A
choice of account made on an earlier round rides ``requestState`` (sealed by
FastMCP under a key derived from PURSER_ENCRYPTION_KEY, so it survives a
restart and another serve process) to a later one. On the handshake era the question is a
server-initiated request, which needs a back-channel: Purser's endpoint is
stateless HTTP, which has none, so such a client counts as one that cannot ask.

A courtesy, not a security boundary (decision 151, #740). The answer is
whatever the MCP client reports, and a confirmation's key is a digest of
text the caller can rebuild, so a script holding the token or a compromised
agent runtime can answer yes itself; the same writes are open to a write
token over REST without asking. The audit row therefore records an answer as
``reported_by: "client"``. What protects the ledger is still the token's
scope, attribution and reversal.
"""

import base64
import hashlib
import json
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

import anyio
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastmcp.exceptions import ToolError
from fastmcp.server.elicitation import (
    ElicitConfig,
    handle_elicit_accept,
    parse_elicit_response_type,
)
from mcp import types as mcp_types
from mcp.server.request_state import AESGCMRequestStateCodec, RequestStateSecurity
from sqlalchemy.orm import Session

from purser import appsettings

Setting = Literal["never", "when_supported", "always"]
Outcome = Literal["asked", "accepted", "declined", "cancelled", "unsupported"]
# Outcomes that carry an answer, which the client reports (``reported_by``).
ANSWERED = frozenset({"accepted", "declined", "cancelled"})

# The argument whose ambiguous reference is put to the person as a choice.
ACCOUNT_ARG = "account"
# Most choices a question offers; more than this and the reference is too vague
# to pick from, so today's error stands.
MAX_CHOICES = 20
STATE_VERSION = 1


@dataclass(frozen=True)
class Ask:
    """A write that asks first.

    ``question(session, kwargs)`` returns the question for this call, or
    ``None`` when there is nothing to ask. The session is rolled back
    afterwards whatever the builder did, so a dry run of the real service is
    the way to find the figure. An error from the builder means the call
    itself would fail, so nothing is asked and the call fails as it would have.
    ``what`` names the write in the refusal ("close a hand-valued asset");
    ``where`` says where the person can do it without an agent."""

    what: str
    question: Callable[[Session, dict[str, Any]], str | None]
    where: str


@dataclass
class Asked:
    """What happened with asking in one call, for its audit call row
    (``detail.ask``). Empty when nothing would have been asked."""

    setting: Setting = "never"
    questions: list[dict[str, Any]] = field(default_factory=list)

    def note(self, kind: str, outcome: Outcome, text: str) -> None:
        entry: dict[str, Any] = {"kind": kind, "outcome": outcome, "question": text}
        if outcome in ANSWERED:
            # Purser cannot see the person: the answer is what the MCP client
            # reported, and on 2026-07-28 a client can compute the answer's
            # key from the question. A record of fact, not a proof (#740).
            entry["reported_by"] = "client"
        self.questions.append(entry)

    def record(self) -> dict[str, Any] | None:
        if not self.questions:
            return None
        return {"setting": self.setting, "questions": self.questions}


class _Stop(Exception):
    """Ends the gate with a result the tool body never sees."""

    def __init__(self, result: Any) -> None:
        self.result = result


def money(amount: Decimal, currency: str, *, signed: bool = False) -> str:
    """An amount as a question shows it: ``-1,234.56 USD``. Decimal
    formatting, never a float (guardrail 1)."""
    return f"{amount:{'+' if signed else ''},.2f} {currency}"


def label(name: str, path: str) -> str:
    """An account as the Purser UI names it, with its path to tell two apart."""
    return f"{name} ({path})" if name and name != path else path


async def gate(
    *, tool: str, ask: Ask | None, kwargs: dict[str, Any], asked: Asked
) -> tuple[dict[str, Any], Any]:
    """Run before a tool body. Returns the arguments to call it with and,
    when the body must not run, the result to return instead (an
    ``input_required`` result, or the plain "the person declined" answer).
    Raises ``ToolError`` for an ``always`` refusal or a declined choice of
    account. With the setting ``never`` it returns at once, changing nothing."""
    ref = kwargs.get(ACCOUNT_ARG)
    may_pick = isinstance(ref, str) and bool(ref.strip())
    if (ask is None and not may_pick) or kwargs.get("dry_run") is True:
        return kwargs, None  # nothing to ask; dry runs never ask
    setting = await anyio.to_thread.run_sync(appsettings.ask_before)
    if setting == "never":
        return kwargs, None
    asked.setting = setting
    from fastmcp.server.dependencies import get_context

    try:
        ctx = get_context()
    except RuntimeError:  # called outside an MCP request: nobody to ask
        ctx = None
    modern = ctx is not None and ctx._is_modern_protocol()
    can_ask = ctx is not None and _client_can_ask(ctx, modern)
    state = _read_state(ctx, tool) if modern else {}
    try:
        if may_pick:
            kwargs = await _pick_account(
                ctx, tool, kwargs, str(ref), asked, modern=modern, can_ask=can_ask, state=state
            )
        if ask is not None:
            await _confirm(
                ctx,
                tool,
                ask,
                kwargs,
                asked,
                modern=modern,
                can_ask=can_ask,
                setting=setting,
                state=state,
            )
    except _Stop as stop:
        return kwargs, stop.result
    return kwargs, None


def _client_can_ask(ctx: Any, modern: bool) -> bool:
    """The client declared form elicitation, and this connection can carry
    the question: always on 2026-07-28 (it rides the result), only with a
    back-channel on the handshake era."""
    try:
        session = ctx.session
    except RuntimeError:
        return False
    caps = session.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    if elicitation is None:
        return False
    # An empty capability means form mode (the spec's backwards-compatible reading).
    if elicitation.form is None and elicitation.url is not None:
        return False
    return modern or bool(session.can_send_request)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


async def _read_only[T](fn: Callable[[Session], T]) -> T:
    """Run ``fn`` on a worker thread in a session that is always rolled back:
    building a question never writes."""

    def wrapper() -> T:
        from purser.db import get_sessionmaker

        with get_sessionmaker()() as session:
            try:
                return fn(session)
            finally:
                session.rollback()

    return await anyio.to_thread.run_sync(wrapper)


# ----------------------------------------------------------------------------
# Which account did you mean
# ----------------------------------------------------------------------------


def account_candidates(session: Session, ref: str) -> list[tuple[str, str, str]]:
    """The open real accounts an ambiguous reference names, as (id, path,
    name), or ``[]`` when the reference is not ambiguous: an id, an existing
    path (``resolve_account`` takes it as it is), or a name that matches at
    most one account (the tool's own error or answer stands)."""
    from sqlalchemy import Text, cast, select

    from purser.ledger.accounts import REAL_TYPES
    from purser.models import Account

    text = ref.strip().strip("[]").strip()
    if not text:
        return []
    try:
        uuid.UUID(text)
        return []
    except ValueError:
        pass
    if session.execute(select(Account.id).where(cast(Account.path, Text) == text)).first():
        return []
    folded = text.casefold()
    rows = session.execute(
        select(Account.id, Account.path, Account.name)
        .where(Account.closed_at.is_(None), Account.type.in_(REAL_TYPES))
        .order_by(Account.path)
    ).all()
    matches = [
        (str(row.id), str(row.path), row.name or "")
        for row in rows
        if (row.name or "").casefold() == folded
        or str(row.path).rsplit(".", 1)[-1].casefold() == folded
    ]
    return matches if 2 <= len(matches) <= MAX_CHOICES else []


def _pick_config(choices: list[tuple[str, str, str]]) -> ElicitConfig:
    return parse_elicit_response_type(
        {ident: {"title": label(name, path)} for ident, path, name in choices},
        response_title="Account",
    )


async def _pick_account(
    ctx: Any,
    tool: str,
    kwargs: dict[str, Any],
    ref: str,
    asked: Asked,
    *,
    modern: bool,
    can_ask: bool,
    state: dict[str, Any],
) -> dict[str, Any]:
    choices = await _read_only(lambda s: account_candidates(s, ref))
    if not choices:
        return kwargs
    paths = {ident: path for ident, path, _ in choices}
    chosen = state.get("account", {}).get(ref)
    if chosen in paths:  # picked on an earlier round of this call
        return {**kwargs, ACCOUNT_ARG: paths[chosen]}
    text = f"Which account did you mean by {ref.strip()!r}?"
    if not can_ask:
        asked.note("account", "unsupported", text)
        return kwargs  # today's "not found" error stands
    config = _pick_config(choices)
    if modern:
        key = f"account-{_digest(ref, *sorted(paths))}"
        answer = _response(ctx, key)
        if answer is None:
            asked.note("account", "asked", text)
            raise _Stop(_input_required(tool, key, text, config, state))
        action, content = answer
    else:
        result = await ctx.elicit(text, {k: {"title": label(n, p)} for k, p, n in choices})
        action, content = result.action, {"value": getattr(result, "data", None)}
    if action == "accept":
        try:
            pick = handle_elicit_accept(config, content).data
        except Exception:
            pick = None
        if pick in paths:
            asked.note("account", "accepted", text)
            state.setdefault("account", {})[ref] = pick
            return {**kwargs, ACCOUNT_ARG: paths[pick]}
        action = "decline"
    asked.note("account", "cancelled" if action == "cancel" else "declined", text)
    raise ToolError(
        f"The person was asked which account {ref.strip()!r} means and did not choose one. "
        "Nothing was done; pass the account's path or id."
    )


# ----------------------------------------------------------------------------
# Confirm a write
# ----------------------------------------------------------------------------

_CONFIRM = parse_elicit_response_type(
    bool, response_title="Go ahead", response_description="Leave this on to go ahead."
)


async def _confirm(
    ctx: Any,
    tool: str,
    ask: Ask,
    kwargs: dict[str, Any],
    asked: Asked,
    *,
    modern: bool,
    can_ask: bool,
    setting: Setting,
    state: dict[str, Any],
) -> None:
    def build(session: Session) -> str | None:
        try:
            return ask.question(session, dict(kwargs))
        except Exception:
            return None  # the call itself fails the same way

    text = await _read_only(build)
    if text is None:
        return
    if not can_ask:
        asked.note("confirm", "unsupported", text)
        if setting == "always":
            raise ToolError(
                f"Purser is set to ask the person before you {ask.what}, and this client cannot "
                "ask: it does not declare MCP elicitation, or its connection cannot carry a "
                f"question. Nothing was written. The person can do it {ask.where}, or choose "
                "another answer to Ask me before in Purser's Settings -> Agents & API."
            )
        return  # when_supported: go ahead as today
    if modern:
        key = f"confirm-{_digest(tool, text)}"
        answer = _response(ctx, key)
        if answer is None:
            asked.note("confirm", "asked", text)
            raise _Stop(_input_required(tool, key, text, _CONFIRM, state))
        action, content = answer
        go = action == "accept" and _accepted_yes(content)
    else:
        result = await ctx.elicit(
            text, bool, response_title="Go ahead", response_description="Leave this on to go ahead."
        )
        action = result.action
        go = action == "accept" and bool(getattr(result, "data", False))
    if go:
        asked.note("confirm", "accepted", text)
        return
    cancelled = action == "cancel"
    asked.note("confirm", "cancelled" if cancelled else "declined", text)
    raise _Stop(
        {
            "declined": True,
            "answer": "cancel" if cancelled else "decline",
            "message": (
                "The person dismissed the question without answering. Nothing was written."
                if cancelled
                else f"The person said no when asked to {ask.what}. Nothing was written."
            ),
        }
    )


def _accepted_yes(content: Any) -> bool:
    try:
        return bool(handle_elicit_accept(_CONFIRM, content).data)
    except Exception:
        return False


# ----------------------------------------------------------------------------
# 2026-07-28: input_required results, responses and requestState
# ----------------------------------------------------------------------------


def _response(ctx: Any, key: str) -> tuple[str, Any] | None:
    """The client's answer to the input request ``key`` on this round, as
    (action, content), or ``None`` when it was not answered (first round,
    or the question changed since)."""
    responses = ctx.input_responses or {}
    answer = responses.get(key)
    if answer is None:
        return None
    action = getattr(answer, "action", None)
    if action is None and isinstance(answer, dict):
        action = answer.get("action")
    if action not in ("accept", "decline", "cancel"):
        return None
    content = getattr(answer, "content", None)
    if content is None and isinstance(answer, dict):
        content = answer.get("content")
    return str(action), content


def _input_required(
    tool: str, key: str, text: str, config: ElicitConfig, state: dict[str, Any]
) -> mcp_types.InputRequiredResult:
    from purser.mcp._registry import current_principal

    request = mcp_types.ElicitRequest(
        params=mcp_types.ElicitRequestFormParams(
            mode="form", message=text, requested_schema=config.schema
        )
    )
    sealed: str | None = None
    if state.get("account"):
        principal = current_principal.get()
        sealed = json.dumps(
            {
                "v": STATE_VERSION,
                "tool": tool,
                "token": str(principal.token_id) if principal else None,
                "account": state["account"],
            },
            sort_keys=True,
        )
    return mcp_types.InputRequiredResult(input_requests={key: request}, request_state=sealed)


def _read_state(ctx: Any, tool: str) -> dict[str, Any]:
    """The choices made on earlier rounds of this call. FastMCP seals
    ``requestState`` on the wire and unseals it before the tool runs, so a
    tampered token never gets here; it is still bound to the tool and the calling token,
    and a choice counts only while it is one of the reference's matches."""
    from purser.mcp._registry import current_principal

    raw = ctx.request_state
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    principal = current_principal.get()
    if (
        not isinstance(data, dict)
        or data.get("v") != STATE_VERSION
        or data.get("tool") != tool
        or principal is None
        or data.get("token") != str(principal.token_id)
        or not isinstance(data.get("account"), dict)
    ):
        return {}
    return {"account": {str(k): str(v) for k, v in data["account"].items()}}


# ----------------------------------------------------------------------------
# Sealing requestState under the instance's own key
# ----------------------------------------------------------------------------

# The purpose label: the Fernet keys are never used raw for a second purpose.
REQUEST_STATE_INFO = b"purser/mcp-request-state/v1"


class InstanceKeyCodec:
    """FastMCP's AES-256-GCM request-state codec under keys derived (HKDF,
    ``REQUEST_STATE_INFO``) from each ``PURSER_ENCRYPTION_KEY`` entry: the
    first seals, every one unseals, as for the data at rest, so a retry
    survives a restart, another serve process (Helm replicas) and a key
    rotation. The key is read when a token is sealed or unsealed, not when
    the server is built at import, before settings are loaded."""

    def __init__(self, keys: Callable[[], list[str]] | None = None) -> None:
        self._keys = keys or _instance_keys
        self._lock = threading.Lock()
        self._cache: tuple[tuple[str, ...], AESGCMRequestStateCodec] | None = None

    def _codec(self) -> AESGCMRequestStateCodec:
        keys = tuple(self._keys())
        with self._lock:
            if self._cache is None or self._cache[0] != keys:
                derived = [
                    HKDF(algorithm=SHA256(), length=32, salt=None, info=REQUEST_STATE_INFO).derive(
                        base64.urlsafe_b64decode(key)
                    )
                    for key in keys
                ]
                self._cache = (keys, AESGCMRequestStateCodec(derived))
            return self._cache[1]

    def seal(self, payload: bytes) -> str:
        return self._codec().seal(payload)

    def unseal(self, token: str) -> bytes:
        return self._codec().unseal(token)


def _instance_keys() -> list[str]:
    from purser import crypto

    return crypto._keys()


def request_state_security(keys: Callable[[], list[str]] | None = None) -> RequestStateSecurity:
    """The server's requestState policy: the instance key and a fixed audience."""
    return RequestStateSecurity(codec=InstanceKeyCodec(keys), audience="purser")
