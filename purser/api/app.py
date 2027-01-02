"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.routing import Route

import purser
from purser.config import get_settings
from purser.db import DbSession
from purser.logging import configure_logging

API_DESCRIPTION = """\
Purser is self-hosted personal finance software, built to work safely with
your own AI agent. Its apps are full clients, and this is the REST API they
use. An agent is optional: it connects over MCP at `/mcp`, or to these REST
endpoints with a Bearer token you create.

Conventions: amounts are decimal strings (negative = money out); accounts and
categories accept a UUID or an ltree path; posted transactions are immutable
(edits become linked reversal pairs); writes need the `write` scope and are
audited and reversible. Aggregate questions (spending, net worth,
forecasts) have dedicated endpoints — never sum transaction rows client-side.

## Transaction IDs

A transaction keeps the same `id` when it is corrected, split, voided or
restored, or when its pending row posts in the same sync. If a posted row
already exists when a later sync links it, the posted ID survives and the
pending ID still works in requests. A saved revision ID resolves to the
current transaction. Use `GET /transactions/{transaction_id}/history` to
see exact revisions. Transaction detail no longer returns `reverses_id` or
`superseded_by`, and history replaces `include_collapsed`.
"""


# Routes whose bodies carry secrets (a webhook's secret, header value or hook
# token): a refused request's 422 never echoes what was sent (#1014 review).
_NO_ECHO_PREFIXES = ("/webhooks", "/agent-requests")


async def validation_handler(request: Request, exc: Exception) -> JSONResponse:
    """FastAPI's 422, without the rejected ``input`` on routes that take
    secrets; every other route answers exactly as FastAPI does."""
    assert isinstance(exc, RequestValidationError)
    if not request.scope.get("path", "").startswith(_NO_ECHO_PREFIXES):
        return await request_validation_exception_handler(request, exc)
    errors = [{k: v for k, v in e.items() if k != "input"} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


async def ltree_refusal_handler(request: Request, exc: Exception) -> JSONResponse:
    """BACKSTOP (issue #214), registered for ``DBAPIError``: Postgres refusing
    ltree text answers 422 in the routes' own ``{"detail": "..."}`` shape
    instead of a 500.

    Every path boundary validates first (``ledger.check_path``), so this is
    only reached by text the validator admits but the database's locale still
    refuses. Two transactions that met on the same rows and could not both go
    on — a deadlock, a serialization failure, which Postgres ends by rolling
    one back — answer 409 "try again" (#824 round 5): nothing was written,
    and the same request may succeed now. Any other database error is
    re-raised untouched — it stays a 500, with its traceback logged.
    """
    from purser.ledger import CONCURRENT_CONFLICT_MESSAGE, concurrent_conflict, ltree_input_refusal

    if isinstance(exc, DBAPIError) and concurrent_conflict(exc):
        return JSONResponse(status_code=409, content={"detail": CONCURRENT_CONFLICT_MESSAGE})
    message = ltree_input_refusal(exc) if isinstance(exc, DBAPIError) else None
    if message is None:
        raise exc
    return JSONResponse(status_code=422, content={"detail": message})


async def inert_handler(request: Request, exc: Exception) -> JSONResponse:
    """An outbound call on a copy started inert (#813, decision 200): 409
    ``inert`` with what is off. Every path that reaches it refused before it
    wrote anything (``purser.inert`` lists how), so nothing of it is kept."""
    from purser import inert

    return JSONResponse(
        status_code=409, content={"detail": {"code": inert.CODE, "message": str(exc)}}
    )


async def signed_out_handler(request: Request, exc: Exception) -> JSONResponse:
    """An administrator's sign-in that ended while their request was under way
    (``service.lock_people``, #1711): the 401 any dead token gets. The route's
    transaction is rolled back, so nothing changed."""
    return JSONResponse(status_code=401, content={"detail": str(exc)})


async def pool_busy_handler(request: Request, exc: Exception) -> JSONResponse:
    """Every database connection stayed in use for ``db.POOL_TIMEOUT``
    seconds (#941): answer 503 "try again" promptly instead of a 500.

    A write may have committed before the route needed a connection again,
    so a write is told to check before retrying. The audit middleware sends
    this answer before it records the call: the call row would wait on the
    same full pool (``audit_pool_busy``)."""
    from purser.db import POOL_TIMEOUT
    from purser.logging import get_logger

    get_logger(__name__).warning(
        "database connections all in use",
        path=request.scope.get("path"),
        consequence="the request was answered 503; the client may retry",
    )
    request.state.audit_pool_busy = True
    detail = "Purser is busy: every database connection is in use."
    if request.method in ("GET", "HEAD"):
        detail += " Try again."
        headers = {"Retry-After": str(POOL_TIMEOUT)}
    else:
        # No Retry-After: it would invite an automatic retry of the write.
        detail += " The change may already have completed: check before trying again."
        headers = {}
    return JSONResponse(status_code=503, content={"detail": detail}, headers=headers)


def create_app() -> FastAPI:
    from purser import crypto

    crypto.ensure_key()  # encryption at rest is required — fail before serving
    settings = get_settings()
    configure_logging(settings.log_level)
    from purser.config import removed_env_vars_set
    from purser.logging import get_logger

    for name, why in removed_env_vars_set().items():
        get_logger(__name__).warning("ignored removed setting", variable=name, replaced_by=why)

    from purser.agent_ui.live_listener import Listener
    from purser.agent_ui.live_routes import SocketQueryGuard
    from purser.agent_ui.live_routes import router as live_router
    from purser.mcp.mount import BareMount, McpAuthWrapper

    mcp_wrapper = McpAuthWrapper()
    live_listener = Listener()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Starlette does not propagate lifespan into mounted apps; enter the
        # MCP app's own lifespan so its session manager runs in this loop.
        async with (
            mcp_wrapper.app.lifespan(mcp_wrapper.app),
            live_listener.running(),
            live_hub.running(),
        ):
            yield

    app = FastAPI(
        title="Purser",
        summary=(
            "The privately hosted finance back-end, designed for use by your personal AI Agent."
        ),
        description=API_DESCRIPTION,
        version=purser.__version__,
        license_info={
            "name": "PolyForm-Noncommercial-1.0.0",
            "identifier": "PolyForm-Noncommercial-1.0.0",
        },
        lifespan=lifespan,
    )
    app.state.agent_ui_listener = live_listener
    from purser.live import topics as live_topics
    from purser.live.hub import Hub
    from purser.live.routes import router as client_live_router

    # /live (#1331): one hub per serve process, fed by the same listener.
    live_hub = Hub(app, live_listener)
    app.state.live_hub = live_hub

    def openapi() -> dict[str, Any]:
        # Each GET's live declaration (x-purser-live) is part of the spec.
        if app.openapi_schema is None:
            app.openapi_schema = live_topics.annotate(app, FastAPI.openapi(app))
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]

    from purser.admin import security
    from purser.admin.throttle import LoginThrottle

    # Password sign-in throttling (issue #212, decision 59): one in-memory
    # tracker per app — per process in production, fresh per test client.
    app.state.login_throttle = LoginThrottle.from_settings(settings)
    # First-run setup (issue #657, decision 157): wrong setup codes are
    # counted per client address only, since no account exists to count by.
    app.state.setup_throttle = LoginThrottle.for_setup(settings)
    # Password reset codes (issue #785, decision 164): per address only,
    # apart from sign-in's counts.
    app.state.reset_throttle = LoginThrottle.for_password_reset(settings)
    # Derive the sign-in dummy hash now (issue #304): made lazily on the first
    # unknown email instead, that one attempt would cost two hashes and stand
    # out from every other.
    security.dummy_password_hash()

    from purser.api.disclosure import DisclosureMiddleware
    from purser.api.middleware import AuditMiddleware, BodyLimitMiddleware, ForwardedHeaders

    # Innermost: payee references in requests, and a read route's withhold
    # applied to its response (#613) — inside the audit capture, so the audit
    # row inventories what actually left Purser.
    app.add_middleware(DisclosureMiddleware)
    # Capture integration responses before release; browser activity remains
    # best-effort. MCP tools and financial resources audit their own results.
    app.add_middleware(AuditMiddleware)
    # Outside even that: an oversized body is refused before any layer reads
    # it (#429). FastAPI reads a body before it resolves authentication.
    from purser.api.quicken import UPLOAD_PATHS, sweep_uploads
    from purser.api.quicken_investments import UPLOAD_PATHS as INVESTMENT_UPLOAD_PATHS

    # Data files a request left behind when the process died (#810).
    sweep_uploads()

    app.add_middleware(
        BodyLimitMiddleware,
        limit=settings.max_request_bytes,
        upload_limits=dict.fromkeys(
            (*UPLOAD_PATHS, *INVESTMENT_UPLOAD_PATHS), settings.quicken_max_file_bytes
        ),
    )
    # A proxy's forwarded headers, applied only from the proxies
    # FORWARDED_ALLOW_IPS lists (#784, decision 163), before anything reads
    # the client address or the scheme.
    from purser import network

    app.add_middleware(ForwardedHeaders, trusted=network.trusted_proxies())
    app.add_middleware(SocketQueryGuard)
    app.add_exception_handler(DBAPIError, ltree_refusal_handler)
    app.add_exception_handler(PoolTimeout, pool_busy_handler)
    from purser.admin.service import CallerSignedOut
    from purser.inert import InertError

    app.add_exception_handler(CallerSignedOut, signed_out_handler)
    app.add_exception_handler(InertError, inert_handler)
    app.add_exception_handler(RequestValidationError, validation_handler)
    from purser import expected as expected_service
    from purser.api.expected import settled_handler

    app.add_exception_handler(expected_service.AlreadySettled, settled_handler)

    from purser.admin.oauth import discovery_router, oauth_router
    from purser.admin.routes import audit_router, auth_router, tokens_router, users_router
    from purser.agent_ui.errors import RequestError
    from purser.api.accounts import categories_router
    from purser.api.accounts import router as accounts_router
    from purser.api.agent_requests import presentation_router, request_error
    from purser.api.agent_requests import router as agent_requests_router
    from purser.api.assets import router as assets_router
    from purser.api.attention import router as attention_router
    from purser.api.budgets import router as budgets_router
    from purser.api.categorize import router as categorize_router
    from purser.api.charts import router as charts_router
    from purser.api.config import clock_router
    from purser.api.config import router as config_router
    from purser.api.connect import router as connect_router
    from purser.api.csv_import import router as csv_router
    from purser.api.expected import router as expected_router
    from purser.api.feed import router as feed_router
    from purser.api.historical_edits import router as historical_edits_router
    from purser.api.investments import router as investments_router
    from purser.api.loans import router as loans_router
    from purser.api.lots import router as lots_router
    from purser.api.matching import router as matching_router
    from purser.api.merges import router as merges_router
    from purser.api.networth import holdings_router
    from purser.api.networth import router as networth_router
    from purser.api.payees import router as payees_router
    from purser.api.plaid import router as plaid_router
    from purser.api.positions import prices_router
    from purser.api.positions import router as positions_router
    from purser.api.qif import router as qif_router
    from purser.api.quicken import router as quicken_router
    from purser.api.quicken_investments import router as quicken_investments_router
    from purser.api.rules import router as rules_router
    from purser.api.schedules import forecast_router
    from purser.api.schedules import router as schedules_router
    from purser.api.spending import router as spending_router
    from purser.api.suggestions import router as suggestions_router
    from purser.api.tags import router as tags_router
    from purser.api.transactions import router as transactions_router
    from purser.api.updates import router as updates_router
    from purser.api.webhooks import events_router
    from purser.api.webhooks import router as webhooks_router

    app.include_router(auth_router)
    app.include_router(discovery_router)
    app.include_router(oauth_router)
    app.include_router(live_router)
    app.include_router(client_live_router)
    app.include_router(users_router)
    app.include_router(tokens_router)
    app.include_router(audit_router)
    from purser.admin.audit_routes import router as sharing_audit_router

    app.include_router(sharing_audit_router)
    app.include_router(accounts_router)
    app.include_router(loans_router)
    app.include_router(categories_router)
    app.include_router(spending_router)
    app.include_router(assets_router)
    app.include_router(transactions_router)
    app.include_router(historical_edits_router)
    app.include_router(payees_router)
    app.include_router(tags_router)
    app.include_router(feed_router)
    app.include_router(plaid_router)
    app.include_router(matching_router)
    app.include_router(expected_router)
    app.include_router(merges_router)
    app.include_router(schedules_router)
    app.include_router(budgets_router)
    app.include_router(suggestions_router)
    app.include_router(attention_router)
    app.include_router(forecast_router)
    app.include_router(charts_router)
    app.include_router(networth_router)
    app.include_router(investments_router)
    app.include_router(holdings_router)
    app.include_router(positions_router)
    app.include_router(lots_router)
    app.include_router(prices_router)
    app.include_router(events_router)
    app.include_router(webhooks_router)
    app.include_router(qif_router)
    app.include_router(csv_router)
    app.include_router(quicken_router)
    app.include_router(quicken_investments_router)
    app.include_router(categorize_router)
    app.include_router(rules_router)
    app.include_router(config_router)
    app.include_router(updates_router)
    app.include_router(agent_requests_router)
    app.include_router(presentation_router)
    app.add_exception_handler(RequestError, request_error)
    app.include_router(clock_router)
    app.include_router(connect_router)

    # The mount matches only /mcp/ and below, and /mcp is the address people
    # are given: it answers itself, since not every MCP client follows a
    # redirect on a POST with its token (#1715).
    app.router.routes.append(Route("/mcp", BareMount(mcp_wrapper), include_in_schema=False))
    app.mount("/mcp", mcp_wrapper)

    @app.get("/llms.txt", tags=["meta"], response_class=PlainTextResponse)
    @live_topics.live()
    async def llms_txt() -> str:
        """Agent-facing tool guide, generated from the same source as the
        MCP describe tool."""
        from purser.mcp.guide import build_llms_txt

        return await build_llms_txt()

    @app.get(
        "/source",
        tags=["meta"],
        response_class=RedirectResponse,
        status_code=307,
        responses={307: {"description": "Redirect to the Corresponding Source"}},
    )
    @live_topics.not_live("redirect, not a read")
    def source() -> RedirectResponse:
        """Redirect to this instance's configured source code URL."""
        return RedirectResponse(get_settings().source_url, status_code=307)

    @app.get("/healthz", tags=["meta"])
    @live_topics.live()
    def healthz(session: DbSession) -> JSONResponse:
        """Liveness and readiness, and which build answers (#951): the
        version, the commit and build time the image was stamped with
        (``unknown`` outside a stamped build), the database's schema
        revision, and ``inert``: whether this copy was started with
        PURSER_INERT (decision 200). Public, like the version in
        ``/openapi.json``."""
        from purser import build

        try:
            session.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse(
                status_code=503, content={"status": "error", "database": "down", **build.info()}
            )
        try:
            schema = session.execute(text("SELECT version_num FROM alembic_version")).scalar()
        except Exception:
            session.rollback()
            schema = None
        from purser import inert

        return JSONResponse(
            content={
                "status": "ok",
                "database": "ok",
                **build.info(),
                "schema_revision": schema,
                # Started with PURSER_INERT (#813, decision 200): no
                # scheduler, no outbound call.
                "inert": inert.active(),
            }
        )

    _mount_spa(app)

    return app


def _mount_spa(app: FastAPI) -> None:
    """Serve the built Purser UI (issue #12). The bundle is a build artifact
    (no Node at runtime); client-side routes fall back to index.html."""
    import mimetypes
    import os
    from pathlib import Path

    from fastapi.responses import FileResponse
    from starlette.staticfiles import StaticFiles

    static_dir = Path(os.environ.get("PURSER_STATIC_DIR", "/app/static"))
    if not (static_dir / "index.html").exists():
        dev_dist = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
        if (dev_dist / "index.html").exists():
            static_dir = dev_dist
        else:
            return
    static_dir = static_dir.resolve()
    app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")
    # Python's own table: the module's functions add the host's mime.types
    # files, so a file's type would differ from one machine to the next (#1712).
    media_types = mimetypes.MimeTypes()

    @app.get("/", include_in_schema=False)
    @app.get("/{spa_path:path}", include_in_schema=False)
    def spa(spa_path: str = "") -> FileResponse:
        # Contain to static_dir: percent-encoded `..` reaches spa_path decoded,
        # so resolve and reject anything (incl. symlink escapes) that lands
        # outside the bundle — unknown paths fall back to the SPA shell.
        candidate = (static_dir / spa_path).resolve()
        if spa_path and candidate.is_relative_to(static_dir) and candidate.is_file():
            media_type = media_types.guess_type(candidate.name)[0] or "application/octet-stream"
            return FileResponse(candidate, media_type=media_type)
        return FileResponse(static_dir / "index.html")
