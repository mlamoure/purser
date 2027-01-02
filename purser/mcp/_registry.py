"""Shared MCP plumbing: the FastMCP singleton, principal context, and the
``audited_tool`` decorator every tool module registers through.

This module is a LEAF — it imports no tool module, so the tool groups and
``purser.mcp.resources`` can all import from it without a cycle. That is what
lets ``purser/mcp/server.py`` be a composition root rather than a 1,100-line
registry (issue #90).
"""

import base64
import copy
import functools
import inspect
import json
import time
import typing
import uuid
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Any

import anyio
import jsonschema
import pydantic_core
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    Icon,
    InputRequiredResult,
    ListToolsRequest,
    TextContent,
    ToolAnnotations,
)
from pydantic import TypeAdapter
from sqlalchemy.orm import Session

import purser
from purser import audit, privacy
from purser.admin import security
from purser.mcp import asking, toolmeta

# --------------------------------------------------------------------------
# Principal plumbing: the ASGI wrapper authenticates the Bearer token and
# stashes a snapshot here; tools re-attach to a fresh session per call.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    token_id: uuid.UUID
    user_id: uuid.UUID
    name: str
    scopes: tuple[str, ...]
    identity: dict[str, Any] | None = None
    # The digest of the credential this request presented (#1330): a native
    # grant's access-token row keeps its id across refreshes, so what was
    # made with a token is bound to this, not to the row.
    token_hash: str | None = None
    # The authenticating wrapper checks grant approval. Scopes are checked separately.
    may_administer: bool = False


current_principal: ContextVar[Principal | None] = ContextVar("current_principal", default=None)


class McpAuthError(Exception):
    pass


def _principal() -> Principal:
    principal = current_principal.get()
    if principal is None:
        raise McpAuthError("no authenticated principal")
    return principal


def _require(check: Any, needed: str) -> Principal:
    principal = _principal()
    if not check(list(principal.scopes)):
        raise McpAuthError(f"requires scope: {needed}")
    return principal


# Keep the legacy error code for an unapproved device grant.
BROWSER_ONLY = (
    "browser_sign_in_required: this device is not approved for administrative actions. "
    "Sign in again to approve your role on this device, or use Purser's web app in a browser"
)


def _acts_as_admin(principal: Principal) -> bool:
    """The admin scope, on a credential allowed to administer (decision
    378): what a tool that lets an admin do more than others asks."""
    return security.is_admin(list(principal.scopes)) and principal.may_administer


def _token_row(session: Session, principal: Principal) -> Any:
    from purser.models import ApiToken

    return session.get(ApiToken, principal.token_id)


def _amount(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _bank_text_out(token: Any, outcome: dict[str, Any] | None) -> dict[str, Any]:
    """What a match answers about the bank's text (#1622): the text to offer
    when the schedule does not look for it, nothing when there is none. It is
    the ledger's text, so a token that cannot read does not get it."""
    if outcome is None or outcome["offer"] is None or not security.can_read(token.scopes):
        return {}
    return {"bank_text": {"schedule_id": str(outcome["schedule_id"]), "offer": outcome["offer"]}}


def _database_refusal(exc: Exception) -> str:
    """What an MCP answer says when the database refuses a statement no check
    upstream anticipated (#728): the server's one-line reason at most. Never
    ``str(exc)``, which quotes the statement, its parameters (encrypted
    columns included) and, in DETAIL, the failing row."""
    import psycopg

    orig = getattr(exc, "orig", None)
    primary = orig.diag.message_primary if isinstance(orig, psycopg.Error) else None
    if not primary:
        return "the database could not complete this request"
    return f"the database refused this request ({primary})"


def _project_transaction_result(session: Session, result: Any) -> Any:
    from purser import transaction_identity

    if isinstance(result, CallToolResult):
        text_payloads: dict[int, Any] = {}
        messages: dict[int, dict[str, str]] = {}
        for i, block in enumerate(result.content):
            if not isinstance(block, TextContent):
                continue
            if block.text.lstrip().startswith(("{", "[")):
                try:
                    text_payloads[i] = json.loads(block.text)
                except ValueError:
                    messages[i] = {"message": block.text}
            else:
                messages[i] = {"message": block.text}
        mapped = transaction_identity.projected(
            session,
            {"structured": result.structured_content, "text": text_payloads, "messages": messages},
        )
        content = list(result.content)
        for i, payload in mapped["text"].items():
            content[i] = content[i].model_copy(
                update={"text": pydantic_core.to_json(payload).decode()}
            )
        for i, message in mapped["messages"].items():
            content[i] = content[i].model_copy(update={"text": message["message"]})
        return result.model_copy(
            update={"structured_content": mapped["structured"], "content": content}
        )
    return transaction_identity.projected(session, result)


async def _run[T](fn: Callable[[Session], T], *, project_transaction_ids: bool = True) -> T:
    """Run a sync service call on a worker thread with its own session.

    Every tool and purser:// resource executes through here, which makes it
    the MCP twin of the REST ltree-refusal handler (issue #214): Postgres
    refusing ltree text the path validator admitted becomes a clean
    LedgerError message instead of a tool error quoting the raw SQL. Any
    other database error is a BACKSTOP case (#728): a tool is expected to
    refuse bad input in its own words first, and what still reaches the
    database answers with its one-line reason, never the statement or its
    parameters. The original stays chained for the server log."""

    def wrapper() -> T:
        from sqlalchemy.exc import DBAPIError

        from purser import transaction_identity
        from purser.db import get_sessionmaker
        from purser.ledger import (
            CONCURRENT_CONFLICT_MESSAGE,
            LedgerError,
            concurrent_conflict,
            ltree_input_refusal,
        )

        with get_sessionmaker()() as session:
            try:
                result = fn(session)
                if project_transaction_ids:
                    result = _project_transaction_result(session, result)
                session.commit()
            except DBAPIError as exc:
                message = (
                    CONCURRENT_CONFLICT_MESSAGE
                    if concurrent_conflict(exc)
                    else ltree_input_refusal(exc) or _database_refusal(exc)
                )
                raise LedgerError(message) from exc
            except LedgerError as exc:
                with session.no_autoflush:
                    message = transaction_identity.projected(session, {"error": str(exc)})["error"]
                if message != str(exc):
                    exc.args = (message,)
                raise
            return result

    return await anyio.to_thread.run_sync(wrapper)


def _icon(name: str, mime_type: str, size: str) -> Icon:
    """A package file as a ``data:`` URI: hosts render the icon without
    fetching anything from the instance or elsewhere (#718)."""
    data = (resources.files("purser.mcp") / name).read_bytes()
    encoded = base64.b64encode(data).decode()
    return Icon(src=f"data:{mime_type};base64,{encoded}", mime_type=mime_type, sizes=[size])


# The app's favicon (frontend/src/assets/favicon.svg, and the 32x32 image in
# frontend/public/favicon.ico). Every 2026-07-28 result repeats serverInfo in
# its _meta, so the icons stay small: an SVG for any size, a PNG for hosts that
# render only raster images (the specification requires PNG and JPEG of every
# client that renders icons).
SERVER_ICONS = [
    _icon("icon.svg", "image/svg+xml", "any"),
    _icon("icon-32.png", "image/png", "32x32"),
]


class _ToolsByName(Middleware):
    """``tools/list`` in name order (#718). FastMCP lists tools in registration
    order, which follows the import graph of the tool modules: stable for one
    build, but moved by any import change. The 2026-07-28 specification asks
    for a deterministic order (clients cache the list, and prompt caches hit
    only on an identical prefix); sorting makes the order a contract the
    snapshot test pins."""

    async def on_list_tools(
        self,
        context: MiddlewareContext[ListToolsRequest],
        call_next: CallNext[ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        return sorted(await call_next(context), key=lambda tool: tool.name)


# Arguments of the schedule tools that amount_from and estimate_from replaced
# (#1900). A saved prompt can still send one; the refusal names the new ones.
_OLD_AMOUNT_ARGUMENTS = frozenset(
    {"amount_type", "estimate_basis", "payment_amount", "later_estimate", "later_window"}
)
_AMOUNT_TOOLS = frozenset({"create_schedule", "update_schedule"})


class _RenamedArguments(Middleware):
    """Refuses a renamed argument by naming what replaced it, before the
    schema check that would only call it unexpected."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        sent = _OLD_AMOUNT_ARGUMENTS & set(context.message.arguments or ())
        if sent and context.message.name in _AMOUNT_TOOLS:
            raise ToolError(
                f"{', '.join(sorted(sent))}: no longer an argument. Send amount_from (fixed, "
                "estimate, or for a credit card payment statement_balance, current_balance, "
                "minimum_due; a loan payment also takes current_balance) and estimate_from (last, "
                "average with estimate_count, last_year, typed, none)"
            )
        return await call_next(context)


mcp = FastMCP(
    "purser",
    # requestState (#722) sealed under the instance key, not a per-process one.
    request_state_security=asking.request_state_security(),
    version=purser.__version__,
    icons=SERVER_ICONS,
    middleware=[_ToolsByName(), _RenamedArguments()],
    instructions=(
        "Purser is a double-entry personal-finance ledger presented through a flat "
        "API. Call describe first in a fresh session: it returns the data model, "
        "conventions, category tree, and accounts in one round-trip. Amounts are "
        "decimal strings; negative = money out. Aggregate questions (spending, net "
        "worth, balance history, forecasts) each have a dedicated tool — never "
        "page transactions to compute totals or balances yourself. You act with "
        "the user's authority: write directly when carrying out the user's "
        "request; when acting on your own initiative (a pattern you noticed, a "
        "rule you think would help), propose instead — leave activate false, or "
        "use the suggestions inbox. Privacy is your choice per call: when the "
        "question or action does not need payee names, descriptions or single "
        "amounts (a count, a category, which account, a total), pass withhold "
        "with those fields and work with payee references and transaction ids; "
        "call present to show the user details instead of repeating them. "
        "Nothing is withheld unless you ask, and aggregates are always exact. "
        "Step-by-step how-tos for particular jobs (a weekly review, budgets, bills "
        "and card statements, brokerage holdings, hand-valued assets, splits and "
        "paychecks) are skills: load one when a task needs it, through the MCP "
        "Skills extension or with read_skill(name); describe lists them. Bank "
        "sync is limited (SimpleFIN Bridge allows 24 fetches a day): call "
        "trigger_sync when the user asks for fresh data, not on every question."
    ),
)
# serverInfo.title: FastMCP's constructor takes no title, the low-level server does.
mcp._mcp_server.title = "Purser"


SCOPE_CHECKS: dict[str, Callable[[list[str]], bool]] = {
    "read": security.can_read,
    "write": security.can_write,
    "admin": security.is_admin,
}


def _enforce_scope(scope: str) -> Principal:
    """The gate ``audited_tool`` applies before any tool body runs.

    Factored out so it is testable without registering a throwaway tool —
    the toolset is pinned by equality, so a test-only tool would fail CI.
    An admin tool also needs a credential allowed to administer (decision
    378).
    """
    principal = _require(SCOPE_CHECKS[scope], scope)
    if scope == "admin" and not principal.may_administer:
        raise McpAuthError(BROWSER_ONLY)
    return principal


def _declared_output_schema(fn: Callable[..., Any]) -> dict[str, Any] | None:
    """``Annotated[CallToolResult, <TypedDict>]`` -> JSON schema for the tool's
    outputSchema. The SDK-bundled FastMCP derived this implicitly; standalone
    FastMCP needs it passed explicitly (a bare ``CallToolResult`` return infers
    no schema, which is what the non-widget three-tier tools want)."""
    ret = typing.get_type_hints(fn, include_extras=True).get("return")
    if typing.get_origin(ret) is typing.Annotated:
        base, *extras = typing.get_args(ret)
        if base is CallToolResult and extras:
            return TypeAdapter(extras[0]).json_schema()
    return None


def _ensure_text_block(result: Any) -> Any:
    """Every tool result reaches the client with at least one text block (issue #391).

    FastMCP sends an empty list as zero content blocks. ContextForge — the
    gateway agents reach Purser through — rebuilds a result from its content
    blocks, so it then drops ``structuredContent`` too, and a client that
    validates the output schema fails exactly when the honest answer is
    "none". The MCP spec says a tool that returns structured content SHOULD
    also send it serialized as text; this makes that unconditional."""
    if isinstance(result, list) and not result:
        # Same shape FastMCP gives a non-empty list: JSON text plus the
        # wrap-result structured content its output schema declares.
        return ToolResult(
            content=[TextContent(type="text", text="[]")], structured_content={"result": []}
        )
    if (
        isinstance(result, CallToolResult)
        and not result.content
        and result.structured_content is not None
    ):
        text = pydantic_core.to_json(result.structured_content).decode()
        return result.model_copy(update={"content": [TextContent(type="text", text=text)]})
    return result


# Every registered tool's disclosure declaration, by name: the canary test
# walks it to prove each emitting tool is exercised (#437).
EMITS: dict[str, privacy.Emits] = {}
# Every registered tool's scope, by name: tests check no write-scope tool is
# published read-only (#718).
SCOPES: dict[str, str] = {}
# The writes that ask the person first when they chose so (#722), by name.
ASKS: dict[str, asking.Ask] = {}

WITHHOLD_DOC = (
    "\n\nwithhold: fields to leave out of this answer — any of payee (payees "
    "become stable references such as py_8k2mq4x7ra), description, amount "
    "(single amounts; totals stay exact). Pass it when the question or action "
    "does not need them; nothing is withheld otherwise. The response names what "
    "it withheld in `withheld`."
)
INCLUDE_DOC = (
    '\n\ninclude: ["external_ids"] returns the bank\'s account and connection '
    "identifiers, which are left out unless asked for."
)


def _with_params(fn: Callable[..., Any], names: list[str]) -> inspect.Signature:
    """The tool's signature plus the disclosure parameters it takes
    (``withhold``, ``include``; #613). Injected here rather than written on
    each tool, so no tool can forget them."""
    sig = inspect.signature(fn)
    for name in names:
        if name in sig.parameters:
            raise TypeError(f"{fn.__name__}: {name} is added by audited_tool, not declared")
    added = [
        inspect.Parameter(
            name, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=list[str] | None
        )
        for name in names
    ]
    return sig.replace(parameters=[*sig.parameters.values(), *added])


def _dictionary() -> privacy.Dictionary:
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        return privacy.load_dictionary(session)


def _scrub_result(result: Any, scrubber: privacy.Scrubber) -> Any:
    """Apply one call's withheld set to whatever the tool returned, before
    ``_ensure_text_block`` serializes it — so the headline, the text block
    and ``structuredContent`` carry the same disclosure."""
    if isinstance(result, CallToolResult):
        structured = result.structured_content
        if structured is not None:
            structured = copy.deepcopy(structured)
            scrubber.collect(structured)
            structured = scrubber.structure(structured)
        content = [
            block.model_copy(update={"text": scrubber.text(block.text)})
            if isinstance(block, TextContent)
            else block
            for block in result.content
        ]
        named = scrubber.named
        if named:
            if isinstance(structured, dict):
                structured["withheld"] = named
            if content and isinstance(content[0], TextContent):
                content[0] = content[0].model_copy(
                    update={"text": f"{content[0].text} (withheld: {', '.join(named)})"}
                )
        return result.model_copy(update={"structured_content": structured, "content": content})
    if isinstance(result, (dict, list)):
        return privacy.scrub(result, scrubber)
    return result


def withheld_now() -> set[str]:
    """The fields withheld for the running request: the surrounding tool
    call's choice (read_series), else only the external identifiers (a
    purser:// resource read directly asks for nothing)."""
    current = privacy.current_withheld.get()
    return set(privacy.DEFAULT_WITHHELD) if current is None else set(current)


async def disclose(payload: dict[str, Any], emits: privacy.Emits) -> dict[str, Any]:
    """Disclosure for a value served outside a tool's return path — the
    purser:// resources, read directly or through read_series. Uses the
    surrounding tool call's ``withhold``/``include`` when there is one."""
    withheld = withheld_now()
    dictionary = (
        await anyio.to_thread.run_sync(_dictionary)
        if privacy.needs_dictionary(withheld, emits)
        else privacy.Dictionary()
    )
    scrubbed = privacy.scrub(
        payload, privacy.Scrubber(withheld=withheld, emits=emits, dictionary=dictionary)
    )
    return scrubbed  # type: ignore[no-any-return]


def _source_path(fn: Callable[..., Any]) -> str:
    """The tool's file relative to the repository, for import-time errors."""
    path = Path(inspect.getfile(fn))
    parts = path.parts
    return "/".join(parts[parts.index("purser") :]) if "purser" in parts else str(path)


def tool_annotations(name: str, kind: str, source: str) -> tuple[str, ToolAnnotations]:
    """The title and the four MCP hints for a tool, from ``toolmeta.TOOLS``
    (#718, decision 147). ``readOnlyHint`` is derived from the audit ``kind``,
    never written in the table. A tool without an entry, or with an entry of
    the other kind, is an error at import that says what to write and where."""
    meta = toolmeta.TOOLS.get(name)
    if kind == "read":
        template = f'"{name}": read("<Title>", open_world=False),'
    else:
        template = (
            f'"{name}": write("<Title>", destructive=<bool>, idempotent=<bool>, open_world=<bool>),'
        )
    if meta is None:
        raise LookupError(
            f"MCP tool {name!r} ({source}) has no entry in purser/mcp/toolmeta.py. "
            f"Add one to TOOLS there, in the group for {Path(source).name}: {template} "
            "The module docstring says what each hint means; check the tool's behaviour "
            "in code before setting one."
        )
    if (meta.destructive is None) != (kind == "read"):
        wrong, right = ("write", "read") if kind == "read" else ("read", "write")
        raise TypeError(
            f"MCP tool {name!r} ({source}) is kind={kind!r}, but its entry in "
            f"purser/mcp/toolmeta.py is a {wrong}(...) entry; make it {right}(...): {template}"
        )
    read_only = kind == "read"
    return meta.title, ToolAnnotations(
        title=meta.title,
        read_only_hint=read_only,
        destructive_hint=False if read_only else meta.destructive,
        idempotent_hint=True if read_only else meta.idempotent,
        open_world_hint=meta.open_world,
    )


def audited_tool(
    *,
    kind: str,
    entity: str,
    scope: str,
    emits: privacy.Emits,
    meta: dict[str, Any] | None = None,
    ask: asking.Ask | None = None,
    opaque_inputs: bool = False,
) -> Callable[[Callable[..., Any]], Any]:
    """Register an MCP tool: deny-by-default scope enforcement, minimal
    disclosure, plus an audit call row on every call (issue #122) — tool
    name, clipped args, ok/error, duration, one request_id shared with any
    change rows the tool produces.

    ``scope`` is REQUIRED and has no default (issue #188). A tool that does
    not declare one is a TypeError at import, so a new tool can no longer
    reach the wire with no check at all — which is what hand-rolled
    ``_require`` closures allowed.

    ``emits`` is REQUIRED too (#437, #613): what the tool's output carries
    that a call can ask to withhold (``privacy.NOTHING`` for none). A tool
    that emits payees, narrative or amounts takes ``withhold``; one that
    emits external identifiers takes ``include``. The wrapper scrubs the
    result centrally to the call's withheld set and names what it withheld.
    Payee references in the arguments are resolved, and refused in free text,
    for every tool. Error messages are scrubbed like results. The call row
    records what the call asked to withhold, what the answer withheld, and
    which identifiable fields it returned (``detail.privacy``).

    The check runs INSIDE the try, so a denial still records its ok=false call
    row in the finally below — asserted by test_mcp.py's audit tests.

    Conversation tools set opaque_inputs so their text passes through
    without payee substitution. Audit keeps only structural args and the
    error class on those calls. Output disclosure still applies.

    functools.wraps preserves the signature FastMCP introspects
    (inspect.signature follows __wrapped__), so tool schemas are unchanged —
    pinned by the tools/list snapshot test; ``include`` is added through
    ``__signature__``. ``meta`` passes through to ``mcp.tool`` for the
    widget-bearing tools.

    The tool's title and behaviour hints come from ``purser/mcp/toolmeta.py``
    (#718): a tool with no entry there fails at import, naming the entry to
    add; ``readOnlyHint`` is ``kind == "read"``.

    ``ask`` declares a write that asks the person first when they chose so
    in Settings (#722, ``purser.mcp.asking``); every tool's ``account``
    argument may be put to the person as a choice when it is ambiguous.
    """
    if scope not in SCOPE_CHECKS:  # a typo fails at import, not at call time
        raise ValueError(f"unknown scope {scope!r}; expected one of {sorted(SCOPE_CHECKS)}")
    if not isinstance(emits, privacy.Emits):
        raise TypeError("emits must be a privacy.Emits (privacy.NOTHING for none)")
    takes_withhold = emits.withholdable()
    takes_include = emits.includable()
    scrubs = bool(emits.fields()) and not emits.passthrough

    def decorate(fn: Callable[..., Any]) -> Any:
        # First, so a tool missing from the table registers nothing at all.
        title, annotations = tool_annotations(fn.__name__, kind, _source_path(fn))
        output_schema = _declared_output_schema(fn)

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            principal = current_principal.get()
            request_id = uuid.uuid4()
            reset = audit.current_request_id.set(request_id)
            started = time.monotonic()
            result: Any = None
            shown: Any = None
            ok = True
            denied = False
            error: str | None = None
            disclosed: list[str] | None = None
            requested_extra: list[str] | None = None
            requested_withhold: set[str] = set()
            named: list[str] = []
            withheld: set[str] = set()
            dictionary: privacy.Dictionary | None = None
            asked = asking.Asked()
            # What the tool's own rendered text returned or left out (#981).
            notes = privacy.CallNotes()
            withhold = kwargs.pop("withhold", None) if takes_withhold else None
            include = kwargs.pop("include", None) if takes_include else None
            try:
                _enforce_scope(scope)
                requested_withhold = privacy.parse_withhold(withhold)
                chosen = privacy.parse_include(include)
                withheld = privacy.withheld_for(withhold=requested_withhold, include=chosen)
                requested_extra = sorted(chosen & emits.fields()) or None
                dictionary = (
                    await anyio.to_thread.run_sync(_dictionary)
                    if (
                        (not opaque_inputs and privacy.has_ref(kwargs))
                        or privacy.needs_dictionary(withheld, emits)
                    )
                    else None
                )
                call_kwargs = (
                    kwargs
                    if opaque_inputs
                    else privacy.resolve_inputs(kwargs, dictionary or privacy.Dictionary())
                )
                # Ask the person first (#722): nothing below runs before the answer.
                call_kwargs, answered = await asking.gate(
                    tool=fn.__name__, ask=ask, kwargs=call_kwargs, asked=asked
                )
                if isinstance(answered, InputRequiredResult):
                    return answered  # 2026-07-28: the client retries with the answer
                withheld_reset = privacy.current_withheld.set(withheld)
                notes_reset = privacy.current_notes.set(notes)
                try:
                    result = answered if answered is not None else await fn(*args, **call_kwargs)
                finally:
                    privacy.current_notes.reset(notes_reset)
                    privacy.current_withheld.reset(withheld_reset)
                if output_schema is not None and isinstance(result, CallToolResult):
                    # Server-side contract check the SDK-bundled FastMCP used to do:
                    # drift between a payload builder and toolschemas fails the call.
                    # The message names the path, never the values (#437).
                    try:
                        jsonschema.validate(result.structured_content, output_schema)
                    except jsonschema.ValidationError as exc:
                        where = "/".join(str(p) for p in exc.absolute_path) or "(root)"
                        raise ToolError(
                            f"{fn.__name__}: output contract drift at {where}"
                        ) from None
                # `result` itself stays the tool's value: the audit row below counts its rows.
                if scrubs:
                    scrubber = privacy.Scrubber(
                        withheld=withheld,
                        emits=emits,
                        dictionary=dictionary or privacy.Dictionary(),
                    )
                    shown = privacy.with_left_out(_scrub_result(result, scrubber), notes.left_out)
                    named = sorted(set(scrubber.named) | notes.left_out)
                else:
                    shown = result
                shown = _ensure_text_block(shown)
                return shown
            except BaseException as exc:
                ok = False
                denied = isinstance(exc, McpAuthError)
                error = type(exc).__name__ if opaque_inputs else str(exc)[:300]
                if withheld and isinstance(exc, Exception) and not isinstance(exc, McpAuthError):
                    if dictionary is None and withheld & {privacy.PAYEE, privacy.DESCRIPTION}:
                        try:
                            dictionary = await anyio.to_thread.run_sync(_dictionary)
                        except Exception:
                            # The original failure may be the database itself:
                            # never replace it with this one. No names to
                            # scrub then, so amounts and numbers still go.
                            dictionary = None
                    scrubber = privacy.Scrubber(
                        withheld=withheld,
                        emits=privacy.EVERYTHING,
                        dictionary=dictionary or privacy.Dictionary(),
                    )
                    scrubbed = scrubber.error(str(exc))
                    if scrubbed != str(exc):
                        if not opaque_inputs:
                            error = scrubbed[:300]
                        raise ToolError(scrubbed) from None
                raise
            finally:
                audit.current_request_id.reset(reset)
                if principal is not None:
                    detail: dict[str, Any] = {
                        "tool": fn.__name__,
                        "ok": ok,
                        "ms": int((time.monotonic() - started) * 1000),
                    }
                    logged = (
                        {
                            k: str(v) if isinstance(v, uuid.UUID) else v
                            for k, v in kwargs.items()
                            if k in {"id", "claim_id", "limit", "status", "outcome"}
                        }
                        if opaque_inputs
                        else dict(kwargs)
                    )
                    if withhold is not None:
                        logged["withhold"] = withhold
                    if include is not None:
                        logged["include"] = include
                    clipped = audit.clip_values(logged) if logged else None
                    if clipped:
                        detail["args"] = clipped
                    if error is not None:
                        detail["error"] = error
                    if (ask_record := asked.record()) is not None:
                        detail["ask"] = ask_record
                    if ok and isinstance(result, list):
                        detail["rows"] = len(result)
                    from purser import sharing

                    summary = sharing.summarize(shown if ok else None, requested=kwargs)
                    if ok:
                        sharing.note_observed(summary, notes.observed)
                    observed = set(summary["sensitive_fields"])
                    if ok:
                        observed |= privacy.present_declared_fields(
                            sharing.payload(shown)[0], emits
                        )
                    disclosed = sorted(set(requested_extra or []) & observed) or None
                    detail.update(
                        identity=principal.identity,
                        sharing=summary,
                        requested_extra=requested_extra or [],
                        privacy=privacy.audit_record(
                            requested=requested_withhold,
                            withheld=set(named) | set(summary["withheld"]),
                            observed=observed if ok else set(),
                        ),
                        completion_point="tool_return",
                    )
                    outcome = (
                        "denied"
                        if denied
                        else "failed"
                        if not ok
                        else "empty"
                        if summary["empty"]
                        else "shared"
                    )
                    event = await anyio.to_thread.run_sync(
                        functools.partial(
                            audit.record_call,
                            actor_token_id=principal.token_id,
                            kind=kind,
                            action=f"mcp.{fn.__name__}",
                            entity_type=entity,
                            entity_id=None,
                            request_id=request_id,
                            detail=detail,
                            disclosed=disclosed,
                            channel="mcp",
                            outcome=outcome,
                            strict=True,
                        )
                    )
                    await anyio.to_thread.run_sync(audit.record_receipt, event)

        EMITS[fn.__name__] = emits
        SCOPES[fn.__name__] = scope
        if ask is not None:
            ASKS[fn.__name__] = ask
        added = [n for n, on in (("withhold", takes_withhold), ("include", takes_include)) if on]
        if added:
            wrapper.__signature__ = _with_params(fn, added)  # type: ignore[attr-defined]
            wrapper.__doc__ = (
                (fn.__doc__ or "").rstrip()
                + (WITHHOLD_DOC if takes_withhold else "")
                + (INCLUDE_DOC if takes_include else "")
            )
            wrapper.__annotations__ = {
                **fn.__annotations__,
                **dict.fromkeys(added, list[str] | None),
            }
        register_kwargs: dict[str, Any] = {"title": title, "annotations": annotations}
        if meta is not None:
            register_kwargs["meta"] = meta
        if output_schema is not None:
            register_kwargs["output_schema"] = output_schema
        return mcp.tool(**register_kwargs)(wrapper)

    return decorate


def audited_resource(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Direct financial resource reads use the same evidence as tools.

    read_series already owns a call record; avoid counting its nested read twice.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        if audit.current_request_id.get() is not None:
            return await fn(*args, **kwargs)
        principal = current_principal.get()
        request_id = uuid.uuid4()
        reset = audit.current_request_id.set(request_id)
        result: Any = None
        ok = False
        denied = False
        try:
            result = await fn(*args, **kwargs)
            ok = True
            return result
        except McpAuthError:
            denied = True
            raise
        finally:
            audit.current_request_id.reset(reset)
            if principal is not None:
                from purser import sharing

                summary = sharing.summarize(result if ok else None, requested=kwargs)
                event = await anyio.to_thread.run_sync(
                    functools.partial(
                        audit.record_call,
                        actor_token_id=principal.token_id,
                        kind="read",
                        action=f"resource.{fn.__name__}",
                        entity_type="series",
                        entity_id=None,
                        request_id=request_id,
                        channel="resource",
                        strict=True,
                        outcome="denied"
                        if denied
                        else "failed"
                        if not ok
                        else "empty"
                        if summary["empty"]
                        else "shared",
                        detail={
                            "resource": fn.__name__,
                            "ok": ok,
                            "identity": principal.identity,
                            "args": audit.clip_values(kwargs),
                            "sharing": summary,
                            "privacy": privacy.audit_record(
                                requested=set(),
                                withheld=set(summary["withheld"]),
                                observed=set(summary["sensitive_fields"]) if ok else set(),
                            ),
                            "completion_point": "resource_return",
                        },
                    )
                )
                await anyio.to_thread.run_sync(audit.record_receipt, event)

    return wrapper
