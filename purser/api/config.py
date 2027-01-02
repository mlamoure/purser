"""Admin runtime configuration API (issue #102).

GET returns effective values (env defaults + persisted overrides); PUT is a
partial update that persists overrides, audits, and live-reschedules the
sync job when possible; DELETE removes one override so the env default
applies again. Admin scope everywhere. The AI provider API key and the price
provider API key are write-only: they never appear in a response — only their
presence does. ``POST /config/ai/models`` and ``POST /config/ai/test`` check
an AI provider setup before or after it is saved (#640, decision 133).
"""

import dataclasses
import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from purser import ai_providers, appsettings, clock, network, scheduler, updates
from purser.admin import service as identity
from purser.admin.auth import AdminToken, ReadToken
from purser.agent_ui import settings as agent_ui_settings
from purser.agent_ui.notify import notify as notify_agent_ui
from purser.api.middleware import PEER_TRUSTED
from purser.appsettings import SyncSchedule
from purser.config import Settings, get_settings
from purser.core import matching as core_matching
from purser.db import DbSession
from purser.investments.allocation import CLASSES
from purser.live.topics import CLOCK, SETTINGS, live, not_live
from purser.logging import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/config", tags=["config"])
clock_router = APIRouter(tags=["meta"])

# Keys where an explicit null is a meaningful override ("no value"). For the
# OIDC pair, a null override disables SSO even when env configures it; a null
# AI key is "send no key", even when PURSER_AI_API_KEY sets one (#640: the
# card's Clear key, for a keyless local server).
NULLABLE_KEYS = frozenset(
    {"ai_model", "ai_api_key", "grafana_url", "oidc_issuer", "oidc_client_id", "agent_ui_icon"}
)
AiProvider = Literal["none", "openai", "local", "anthropic"]
AskBefore = Literal["never", "when_supported", "always"]
AutoMatch = Literal["recommend", "when_certain"]
# Per provider answer: long enough for a model on modest hardware, short
# enough that one stuck call cannot hold a sync's categorize pass for an hour.
AI_TIMEOUT_MIN_SECONDS = 5
AI_TIMEOUT_MAX_SECONDS = 600
# The automatic categorization pass's provider requests per ledger day (#776).
AI_DAILY_LIMIT_MIN = 0
AI_DAILY_LIMIT_MAX = 10000


class ConfigValues(BaseModel):
    # ai_api_key / oidc_client_secret are deliberately absent (write-only secrets).
    sync_schedule: SyncSchedule
    update_checks_enabled: bool
    # When a bank row arrives for something Purser already recorded (#1047,
    # decision 186): recommend (needs approval) · when_certain (default).
    auto_match: AutoMatch
    # The household's transfer window (#798, decision 195): 0 to 7 days, 5
    # by default.
    transfer_window_days: int
    # The household's entry match window (#1186, decision 222): 0 to 14
    # days, 5 by default.
    entry_match_days: int
    ai_provider: str
    ai_model: str | None
    ai_base_url: str
    ai_timeout_seconds: int
    # The AI category floor (#694, decision 141): a guess below it is not
    # applied.
    ai_min_confidence: float
    # The most transactions the automatic pass sends to the AI provider in
    # one ledger day (#776, decision 161); 0 sends none.
    ai_daily_limit: int
    # Bank-sync rows with no category need review (#694, decision 141).
    review_uncategorized: bool
    # Needs attention counts uncategorized rows dated today or in this many
    # days before it toward its total (#750). Older rows are in Transactions.
    attention_uncategorized_days: int
    schedule_materialize_days: int
    grafana_url: str | None
    session_ttl_days: int
    session_idle_hours: int
    grant_ttl_days: int
    audit_retention_days: int
    oidc_issuer: str | None
    oidc_client_id: str | None
    oidc_enabled: bool  # derived: issuer + client id + secret all present
    oidc_auto_provision: bool
    # Manually tracked holdings (#390, decision 89); the provider's API key is
    # write-only (price_api_key_set below).
    price_provider: str
    price_fallback_provider: str = "none"
    # Crypto prices (#1211): none (default) | coinbase. No key.
    price_crypto_provider: str = "none"
    price_stale_days: int
    # Performance benchmarks (#1344): the symbols the price job fetches for
    # comparison, the first the default line.
    price_benchmarks: list[str] = []
    # The blended benchmark's class ETFs (#1347, decision 374): one symbol
    # per asset class; a class left out has none.
    price_class_benchmarks: dict[str, str] = {}
    # Feed freshness (#480): days a bank balance may age before feed.stale.
    feed_stale_days: int
    # The household time zone (#471, decision 105): an IANA name whose
    # calendar date is the ledger day. Job times stay UTC.
    timezone: str
    # "Ask me before" (#722, decision 151): never (default) · when_supported · always.
    ask_before: AskBefore
    # Where MCP event webhooks may be delivered (#721, decision 150): exact
    # https origins; empty = webhook delivery off (events/poll still works).
    event_callback_origins: list[str] = []
    agent_ui_enabled: bool
    agent_ui_name: str
    agent_ui_icon: agent_ui_settings.MaterialIcon | None
    agent_ui_expire_days: int


class EncryptionStatus(BaseModel):
    """Read-only posture block (issue #123). Field-level Fernet encryption is
    mandatory (startup fails closed without a working key), so this mostly
    attests rather than warns. `encrypted_scopes` names, in plain words,
    everything that is encrypted. The rest stays readable in the database:
    amounts, quantities, prices, dates and statuses; the names of accounts,
    categories, budgets and securities; the bank's account ids, and a Plaid
    link's bank name, account names and masks; people's names, email addresses
    and single sign-on ids; token and device names; webhook addresses;
    settings that are not secret; and who did what kind of thing, and when.
    Encrypting the database's own files is up to the deployment, and Purser
    cannot attest to it."""

    field_encryption_active: bool
    canary_ok: bool  # the stored sentinel decrypts under the configured key
    key_fingerprint: str
    key_acknowledged_at: datetime | None  # wizard's record-your-key step
    encrypted_scopes: list[str]


class AiDisclosureOut(BaseModel):
    """What one AI capability sends to the provider, in plain words
    (``ai_providers.DISCLOSURES``, pinned to the prompt builders by a test)."""

    capability: Literal["categorize"]
    when: str = Field(description="The situation, e.g. 'To categorize a transaction ...'.")
    sends: list[str] = Field(description="Each item sent, as a phrase.")


class ConfigOut(BaseModel):
    values: ConfigValues
    overridden: list[str]  # keys whose value comes from app_settings
    ai_api_key_set: bool
    ai_disclosure: list[AiDisclosureOut]
    oidc_client_secret_set: bool
    price_api_key_set: bool
    price_fallback_api_key_set: bool = False
    sync_reschedule_live: bool  # False -> schedule changes apply at worker restart
    # PURSER_PLAID_ENABLED (#1030): the UI shows Plaid only when it is on.
    plaid_enabled: bool
    encryption: EncryptionStatus


class ConfigUpdate(BaseModel):
    """Partial update: absent fields are untouched; null is accepted only
    for NULLABLE_KEYS (reset a key to its env default with DELETE)."""

    model_config = ConfigDict(extra="forbid")

    agent_ui_enabled: bool | None = None
    agent_ui_name: str | None = Field(None, max_length=40)
    agent_ui_icon: agent_ui_settings.MaterialIcon | None = None
    agent_ui_expire_days: int | None = Field(None, strict=True, ge=1, le=90)

    sync_schedule: SyncSchedule | None = None
    update_checks_enabled: bool | None = None
    auto_match: AutoMatch | None = Field(
        None,
        description="When a bank transaction arrives for something Purser already recorded "
        "(the other "
        "side of a transfer, a scheduled bill, a manual transaction, a split entry): "
        "recommend = every match waits for approval; when_certain = a certain match is "
        "automatic, listed "
        "with Undo. DELETE /config/auto_match returns to when_certain.",
    )
    transfer_window_days: (
        Annotated[
            int,
            Field(strict=True, ge=0, le=core_matching.TRANSFER_WINDOW_SETTING_MAX_DAYS),
        ]
        | None
    ) = Field(
        None,
        description="How many days apart two bank transactions of exactly opposite amounts on two "
        "accounts may be and still be paired as a transfer: linked on their own when certain "
        "(a transfer word, a rule, a transfer schedule), otherwise recommended. Pairs farther "
        f"apart, up to {core_matching.TRANSFER_RECOMMEND_DAYS} days, are recommended, not linked "
        "on their own, unless a transfer_link rule's own window covers the pair. "
        f"0 to {core_matching.TRANSFER_WINDOW_SETTING_MAX_DAYS}; "
        "DELETE /config/transfer_window_days returns to "
        f"{core_matching.TRANSFER_WINDOW_DEFAULT_DAYS}.",
    )
    entry_match_days: (
        Annotated[
            int,
            Field(strict=True, ge=0, le=core_matching.ENTRY_MATCH_MAX_DAYS),
        ]
        | None
    ) = Field(
        None,
        description="How many days apart a bank transaction and a manual transaction or uncleared "
        "imported row can be and still match automatically. The bank transaction must have exactly "
        "the same amount on the same account "
        "inside this window, whatever the payee: on its own when it is the only fit both "
        "ways, otherwise a review. A manual transaction recorded after the fact is late once "
        "its date is more than this many days plus 2 back. "
        f"0 to {core_matching.ENTRY_MATCH_MAX_DAYS}; DELETE /config/entry_match_days returns "
        f"to {core_matching.ENTRY_MATCH_DEFAULT_DAYS}.",
    )
    ai_provider: AiProvider | None = Field(
        None,
        description="none (off) · local: a model you run behind an OpenAI-compatible "
        "API (needs ai_base_url; the key is optional) · openai: a hosted "
        "OpenAI-compatible service · anthropic.",
    )
    ai_model: str | None = None
    ai_base_url: str | None = None
    ai_api_key: str | None = Field(
        None, description="Write-only. null stores 'no key' (DELETE returns to the env key)."
    )
    ai_timeout_seconds: int | None = Field(
        None,
        ge=AI_TIMEOUT_MIN_SECONDS,
        le=AI_TIMEOUT_MAX_SECONDS,
        description="Seconds to wait for one provider answer.",
    )
    ai_min_confidence: float | None = Field(
        None,
        ge=0,
        le=1,
        description="An AI category guess below this confidence (0 to 1) is not applied: the "
        "row stays uncategorized.",
    )
    ai_daily_limit: int | None = Field(
        None,
        ge=AI_DAILY_LIMIT_MIN,
        le=AI_DAILY_LIMIT_MAX,
        description="The most transactions the automatic categorization pass (after a sync, "
        "POST /categorize/run) and asks by an API token (POST /categorize/ask with a token, "
        "MCP recategorize_with_ai; dry runs included) together send to the AI provider in one "
        "ledger day; the pass goes newest first and its rest wait for a later day. 0 sends "
        "none. Rules and payee memory are not limited, and neither is a person signed in to "
        "the web app asking about chosen transactions.",
    )
    review_uncategorized: bool | None = Field(
        None,
        description="Bank-sync transactions with no category need review. Reconciliation "
        "adjustments need review whatever this says.",
    )
    schedule_materialize_days: int | None = Field(
        None,
        ge=30,
        le=365,
        description="how many days ahead scheduled transactions are created; a change takes "
        "effect at once, and a shorter one removes those past it that nobody has touched. "
        "The forecast looks a year ahead whatever this says",
    )
    attention_uncategorized_days: int | None = Field(
        None,
        ge=1,
        le=3650,
        description="Needs attention counts an uncategorized transaction toward its total "
        "only when its transaction date is today or one of this many days before it "
        "(in the household time zone): 90 counts today and the 90 days before. "
        "Needs attention lists recent rows and links to older ones in Transactions.",
    )
    grafana_url: str | None = None
    session_ttl_days: int | None = Field(None, ge=1, le=365)
    session_idle_hours: int | None = Field(None, ge=1, le=720)
    grant_ttl_days: int | None = Field(
        None,
        ge=1,
        le=3650,
        description="How long a signed-in app (a native client) stays signed in without "
        "being used, in days: each token refresh starts the count again.",
    )
    audit_retention_days: int | None = Field(None, ge=7, le=3650)
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    oidc_auto_provision: bool | None = None
    price_provider: Literal["none", "tiingo", "eodhd"] | None = None
    # Asked for what the provider cannot answer (#686, decision 139).
    price_fallback_provider: Literal["none", "tiingo", "eodhd"] | None = None
    price_fallback_api_key: str | None = None
    price_crypto_provider: Literal["none", "coinbase"] | None = Field(
        None,
        description="Daily closes for symbols typed crypto (#1211): none (default) or "
        "coinbase (public market data, no key). A crypto symbol is never sent to the "
        "securities providers, a security never to this one.",
    )
    # Write-only: stored Fernet-encrypted, never returned (only its presence).
    price_api_key: str | None = None
    price_stale_days: int | None = Field(None, ge=1, le=365)
    price_benchmarks: list[str] | None = Field(
        None,
        description="Up to five symbols to compare investment performance with, the first "
        "the default (an ETF such as SPY gives total return; an index such as GSPC.INDX is price "
        "only). The daily price job fetches them; an empty list compares with nothing.",
    )

    @field_validator("price_benchmarks")
    @classmethod
    def _benchmarks(cls, v: list[str] | None) -> list[str] | None:
        from purser.core.holdings import parse_benchmarks

        return None if v is None else list(parse_benchmarks(v))

    price_class_benchmarks: dict[str, str] | None = Field(
        None,
        description='The ETF each asset class is measured by in the benchmark "Your target '
        'mix" (us_stocks, international_stocks, bonds, cash, real_estate, commodities, crypto, '
        "other): the whole map, so a class left out or given an empty symbol has none. The "
        "daily price job fetches the ETFs of the classes a stored target weights. "
        "DELETE /config/price_class_benchmarks restores the defaults.",
    )

    @field_validator("price_class_benchmarks")
    @classmethod
    def _class_benchmarks(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        from purser.core.holdings import parse_class_benchmarks

        return None if v is None else parse_class_benchmarks(v, CLASSES)

    feed_stale_days: int | None = Field(None, ge=1, le=90)
    timezone: str | None = Field(
        None, description="IANA time zone name (e.g. America/New_York); the ledger day follows it"
    )
    ask_before: AskBefore | None = Field(
        None,
        description="Ask the person, through the agent's app, before a consequential write "
        "(closing an asset, a reconciliation adjustment, a starting balance, replacing the "
        "active budget). never: never ask. when_supported: ask when the agent's app can "
        "show a question, otherwise go ahead. always: ask, and refuse when the app cannot. "
        "DELETE /config/ask_before returns to never.",
    )
    event_callback_origins: list[str] | None = Field(
        None,
        description="Exact https origins (scheme, host and port) MCP event webhooks may be "
        "delivered to, e.g. https://agent-gateway.example.com; an empty list turns webhook "
        "delivery off",
    )

    @field_validator("event_callback_origins")
    @classmethod
    def _callback_origins(cls, v: list[str] | None) -> list[str] | None:
        from purser.network import parse_callback_origins

        return None if v is None else list(parse_callback_origins(v))

    @field_validator("timezone")
    @classmethod
    def _iana_timezone(cls, v: str | None) -> str | None:
        if v is not None and not clock.is_valid_timezone(v):
            raise ValueError("must be an IANA time zone name, e.g. America/New_York or UTC")
        return v

    @field_validator("ai_base_url", "grafana_url", "oidc_issuer")
    @classmethod
    def _http_url(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(("http://", "https://")):
            raise ValueError("must be an http(s) URL")
        return v

    @field_validator(
        "ai_api_key",
        "ai_model",
        "oidc_client_id",
        "oidc_client_secret",
        "price_api_key",
        "price_fallback_api_key",
    )
    @classmethod
    def _non_blank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("must not be blank")
        return v


# What the Security page says is encrypted: about a dozen plain phrases, each
# true of every column under it. Together the columns are exactly
# ``rotate_key.fernet_columns()`` (#1598): ``tests/test_config_api.py`` fails on
# an encrypted column that no phrase covers.
ENCRYPTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "bank feed answers, imported files and captured holdings, as received": (
        "raw_fetches.payload_enc",
    ),
    "bank connection credentials, saved bank link verification and update status, "
    "and waiting Plaid links": (
        "accounts.bank_link_evidence_enc",
        "connections.credential_enc",
        "plaid_link_sessions.hosted_url_enc",
        "plaid_link_sessions.link_token_enc",
    ),
    "payee names": ("payees.name_enc", "payees.display_name_enc"),
    "transaction descriptions, memos, change and void notes, and the terms a scheduled one "
    "was entered with": (
        "merge_entries.memo_enc",
        "postings.memo_enc",
        "transaction_memos.memo_enc",
        "transaction_voids.note_enc",
        "transactions.description_enc",
        "transactions.change_note_enc",
        "transactions.entry_terms_enc",
    ),
    "scheduled transactions' names, memos and bank text, and the notes and history "
    "of their expected amounts and dates": (
        "instance_certainty.amount_note_enc",
        "instance_certainty.date_note_enc",
        "instance_certainty.history_enc",
        "schedule_lines.memo_enc",
        "schedules.memo_enc",
        "schedules.name_enc",
        "schedules.payee_match_texts_enc",
        "slot_certainty.amount_note_enc",
        "slot_certainty.date_note_enc",
        "slot_certainty.history_enc",
    ),
    "rules' text, payees and notes": (
        "rules.match_text_enc",
        "rules.note_enc",
        "rules.payee_name_enc",
    ),
    "suggestions with their evidence and notes": (
        "suggestions.decision_note_enc",
        "suggestions.draft_enc",
        "suggestions.evidence_enc",
    ),
    "budget notes": ("budgets.notes_enc",),
    "notes, plan names and references on holdings, tax lots and equity awards, "
    "asset descriptions and notes on loan rates": (
        "asset_details.description_enc",
        "awards.grant_ref_enc",
        "awards.note_enc",
        "awards.plan_enc",
        "holdings_captures.source_note_enc",
        "loan_rates.note_enc",
        "lots.external_ref_enc",
        "lots.note_enc",
        "lots.plan_enc",
        "lots.void_note_enc",
        "position_events.note_enc",
        "position_events.source_note_enc",
    ),
    "saved results of edits to posted transactions and of tax lot and equity award updates": (
        "historical_edits.result_enc",
        "holdings_captures.result_enc",
    ),
    "Ask your agent requests and answers, with their context and changes": (
        "agent_request_entries.body_enc",
        "agent_request_entries.changes_enc",
        "agent_request_entries.suggested_change_enc",
        "agent_requests.anchor_context_enc",
        "agent_requests.prompt_enc",
    ),
    "audit log details and event content": (
        "audit_log.before_after_enc",
        "audit_log.detail_enc",
        "events.payload_enc",
    ),
    "webhook secrets, authorization headers, filters and delivery options, and the "
    "addresses, arguments and secrets of agents' event subscriptions": (
        "event_subscriptions.arguments_enc",
        "event_subscriptions.previous_secret_enc",
        "event_subscriptions.secret_enc",
        "event_subscriptions.url_enc",
        "webhook_subscriptions.auth_header_value_enc",
        "webhook_subscriptions.filters_enc",
        "webhook_subscriptions.openclaw_enc",
        "webhook_subscriptions.secret_enc",
    ),
    "secret settings such as API keys, token authorizations, the setup code, and the "
    "keys of Purser's certificate authority and hashes": (
        "api_tokens.authorization_enc",
        "app_settings.value_enc",
        "certificate_authority.private_key_enc",
        "encryption_keys.key_enc",
        "setup_code.code_enc",
    ),
}

ENCRYPTED_SCOPES = [
    *ENCRYPTED_COLUMNS,
    "transaction content hashes are keyed HMAC (dictionary-attack hardened)",
]


def _encryption_status(session: Session) -> EncryptionStatus:
    from purser import crypto
    from purser.models import EncryptionCanary

    canary = session.execute(select(EncryptionCanary)).scalar_one_or_none()
    canary_ok = False
    acknowledged_at = None
    if canary is not None:
        acknowledged_at = canary.key_acknowledged_at
        try:
            crypto.decrypt(canary.sentinel_enc)
            canary_ok = True
        except Exception:
            canary_ok = False
    return EncryptionStatus(
        field_encryption_active=canary_ok,
        canary_ok=canary_ok,
        key_fingerprint=crypto.key_fingerprint(),
        key_acknowledged_at=acknowledged_at,
        encrypted_scopes=ENCRYPTED_SCOPES,
    )


def _config_out(session: Session) -> ConfigOut:
    eff = appsettings.effective()
    persisted = appsettings.overrides()
    return ConfigOut(
        values=ConfigValues(
            sync_schedule=appsettings.sync_schedule(),
            update_checks_enabled=updates.checks_enabled(session),
            auto_match=appsettings.auto_match(),
            transfer_window_days=appsettings.transfer_window_days(),
            entry_match_days=appsettings.entry_match_days(),
            ai_provider=eff.ai_provider,
            ai_model=eff.ai_model,
            ai_base_url=eff.ai_base_url,
            ai_timeout_seconds=eff.ai_timeout_seconds,
            ai_min_confidence=eff.ai_min_confidence,
            ai_daily_limit=eff.ai_daily_limit,
            review_uncategorized=eff.review_uncategorized,
            attention_uncategorized_days=eff.attention_uncategorized_days,
            schedule_materialize_days=eff.schedule_materialize_days,
            grafana_url=eff.grafana_url,
            session_ttl_days=eff.session_ttl_days,
            session_idle_hours=eff.session_idle_hours,
            grant_ttl_days=eff.grant_ttl_days,
            audit_retention_days=eff.audit_retention_days,
            oidc_issuer=eff.oidc_issuer,
            oidc_client_id=eff.oidc_client_id,
            oidc_enabled=eff.oidc_enabled,
            oidc_auto_provision=eff.oidc_auto_provision,
            price_provider=eff.price_provider,
            price_fallback_provider=eff.price_fallback_provider,
            price_crypto_provider=eff.price_crypto_provider,
            price_stale_days=eff.price_stale_days,
            price_benchmarks=list(eff.price_benchmarks),
            price_class_benchmarks={
                cls: eff.price_class_benchmarks[cls]
                for cls in CLASSES
                if cls in eff.price_class_benchmarks
            },
            feed_stale_days=eff.feed_stale_days,
            timezone=eff.timezone,
            ask_before=appsettings.ask_before(),
            event_callback_origins=list(eff.event_callback_origins),
            **agent_ui_settings.presentation(session).model_dump(),
        ),
        overridden=sorted(
            k
            for k in persisted
            if k not in appsettings.PRICE_KEY_BINDINGS.values()
            and k not in appsettings.PLAID_KEYS
            and k not in agent_ui_settings.SERVER_KEYS
        ),
        ai_api_key_set=bool(eff.ai_api_key),
        ai_disclosure=[
            AiDisclosureOut(
                capability=d.capability, when=d.when, sends=[item.text for item in d.sends]
            )
            for d in ai_providers.DISCLOSURES
        ],
        oidc_client_secret_set=bool(eff.oidc_client_secret),
        # Set = the selected provider has a key entered for it (#698).
        price_api_key_set=appsettings.price_key_for(eff.price_provider) is not None,
        price_fallback_api_key_set=(
            appsettings.price_key_for(eff.price_fallback_provider) is not None
        ),
        sync_reschedule_live=scheduler.is_live(),
        plaid_enabled=get_settings().plaid_enabled,
        encryption=_encryption_status(session),
    )


@router.get("")
@live(SETTINGS)
def get_config(_: AdminToken, session: DbSession) -> ConfigOut:
    return _config_out(session)


class NetworkOut(BaseModel):
    """How this Purser is reached (#632, decision 117). Instance identity,
    read from the environment at startup: nothing here is editable at
    runtime, and switching is done on the host (the setup guide). The proxy
    fields describe this one request (#771): what a person opening the page
    through a reverse proxy needs to finish or check its setup."""

    reach: network.Reach = Field(
        description=(
            "this_machine: the port is published on loopback only. home_network: on "
            "another address (PURSER_BIND_ADDRESS=0.0.0.0), over plain HTTP. "
            "reverse_proxy: PURSER_PUBLIC_URL is https, so something in front of Purser "
            "terminates TLS. unknown: the deployment does not report how it publishes "
            "the port (Compose passes PURSER_BIND_ADDRESS); not guessed."
        )
    )
    public_url: str = Field(description="PURSER_PUBLIC_URL: the address Purser gives out.")
    mcp_url: str = Field(description="Where agents connect: the public URL plus /mcp.")
    allowed_hosts: list[str] = Field(
        description="PURSER_ALLOWED_HOSTS: other names agents may use (#633)."
    )
    bind_address: str | None = Field(
        description="PURSER_BIND_ADDRESS as the deployment reports it; null when it does not."
    )
    public_url_is_local: bool = Field(
        description="PURSER_PUBLIC_URL names localhost, so other machines cannot use it."
    )
    request_host: str = Field(description="The address (Host) this request was sent to.")
    request_host_accepted: bool = Field(
        description=(
            "Whether agents can connect at request_host: the public URL's host, an allowed "
            "name or a loopback name. False means the web UI is open at an address the MCP "
            "endpoint refuses with 421."
        )
    )
    guide_url: str = Field(
        description=(
            "The Docker Compose how-to's section on reaching Purser from other machines: "
            "this machine only, the home network and beyond."
        )
    )
    port_reach: network.PortReach = Field(
        description=(
            "Where Purser's own port is published, whatever the public URL says: "
            "this_machine (loopback), home_network (another address) or unknown (the "
            "deployment does not report it). With reach reverse_proxy, home_network means "
            "the plain-HTTP port is also open beside the proxy."
        )
    )
    via_proxy: bool = Field(
        description=(
            "This request carried a proxy's forwarded headers (X-Forwarded-For, "
            "X-Forwarded-Proto or Forwarded)."
        )
    )
    forwarded_trusted: bool | None = Field(
        description=(
            "Whether the server applied the proxy's forwarded headers. It does only for an "
            "address listed in FORWARDED_ALLOW_IPS, and for no address while that is unset "
            "(#784), a proxy on the same machine included. null when the request did not "
            "come through a proxy, or carried no X-Forwarded-For to compare."
        )
    )
    forwarded_allow_ips: str | None = Field(
        description=(
            "FORWARDED_ALLOW_IPS as Purser's environment sets it: the proxies whose "
            "forwarded headers are applied. null when unset, which trusts no proxy."
        )
    )
    forwarded_trusts_everyone: bool = Field(
        description=(
            "FORWARDED_ALLOW_IPS believes every address (*, 0.0.0.0/0 or ::/0): any client "
            "can then choose the address that sign-in throttling counts and the audit log "
            "records."
        )
    )
    proxy_address: str | None = Field(
        description=(
            "When forwarded_trusted is false: the address the proxy connected from, which "
            "is the value FORWARDED_ALLOW_IPS needs. Otherwise null."
        )
    )
    proxy_guide_url: str = Field(description="The reverse proxy how-to on the docs site.")


@router.get("/network")
@not_live("depends on the request")
def get_network(_: AdminToken, request: Request) -> NetworkOut:
    """How Purser is reached, the address agents connect to, whether the
    address this request used is one agents can use (#632), and what this
    request shows of a reverse proxy in front (#771). Admin scope: instance
    configuration, like the rest of /config."""
    settings = get_settings()
    public = settings.public_url.rstrip("/")
    host = request.headers.get("host", "")
    proxy = network.proxy_report(
        request.headers.get("x-forwarded-for"),
        request.headers.get("x-forwarded-proto"),
        request.headers.get("forwarded"),
        request.client.host if request.client else None,
        request.scope.get(PEER_TRUSTED),
    )
    trusted_proxies = network.trusted_proxies()
    return NetworkOut(
        reach=network.reach_mode(public, settings.bind_address),
        public_url=public,
        mcp_url=f"{public}/mcp",
        allowed_hosts=list(settings.allowed_hosts),
        bind_address=(settings.bind_address or "").strip() or None,
        public_url_is_local=network.public_url_is_local(public),
        request_host=host,
        request_host_accepted=network.accepts(host, public, settings.allowed_hosts),
        guide_url=network.guide_url(settings.docs_url),
        port_reach=network.port_reach(settings.bind_address),
        via_proxy=proxy.forwarded,
        forwarded_trusted=proxy.trusted,
        forwarded_allow_ips=trusted_proxies,
        forwarded_trusts_everyone=network.trusts_everyone(trusted_proxies),
        proxy_address=proxy.address,
        proxy_guide_url=network.proxy_guide_url(settings.docs_url),
    )


def _check_header_key(name: str, key: str | None) -> None:
    """A provider key travels in an HTTP header, which takes printable ASCII
    only: a key with a space or another character would fail every fetch.
    Checked here rather than by a field validator, whose 422 would echo the
    key back in the response."""
    if key is not None and not all("!" <= ch <= "~" for ch in key):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{name} must be printable ASCII without spaces (check for a pasted "
            "space, line break or lookalike character)",
        )


def _check_price_api_key(key: str | None) -> None:
    _check_header_key("price_api_key", key)


def _check_local_base_url(provider: str | None, base_url: str | None) -> None:
    """A provider declared local needs its own server's address: the cloud
    default never stands in for it (decision 133)."""
    if provider == "local" and ai_providers.needs_base_url(base_url):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "ai_provider 'local' needs ai_base_url: your server's OpenAI-compatible "
            "address, for example http://localhost:11434/v1",
        )


def _check_timezone_in_database(session: Session, name: str | None) -> None:
    """The readmodel views compute the ledger day in SQL (decision 105), so
    a zone Python knows but this Postgres does not would break them. The two
    tz databases agree on every IANA name in practice; this is the guard for
    when they do not."""
    if name is None:
        return
    known = session.execute(
        text("SELECT 1 FROM pg_timezone_names WHERE name = :name"), {"name": name}
    ).first()
    if known is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"timezone {name!r} is not known to the database's time zone data",
        )


_PRICE_KEY_ROLES = (
    (appsettings.PRICE_API_KEY, "price_provider", "price provider"),
    (appsettings.PRICE_FALLBACK_API_KEY, "price_fallback_provider", "fallback price provider"),
)


def _bind_price_keys(changes: dict[str, Any]) -> None:
    """Record, with each price key being saved, the provider it is entered
    for: its slot's provider once this change applies (#698). The key is
    then sent to that provider only."""
    eff = appsettings.effective()
    for slot, role, label in _PRICE_KEY_ROLES:
        if slot not in changes:
            continue
        provider = changes.get(role) or getattr(eff, role)
        if provider == "none":
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"choose the {label} before entering its key",
            )
        changes[appsettings.PRICE_KEY_BINDINGS[slot]] = provider


def _apply_schedule_window(session: Session, actor_token_id: uuid.UUID) -> None:
    from purser import schedules

    schedules.apply_window(session, actor_token_id=actor_token_id)
    session.commit()


@router.put("")
def update_config(body: ConfigUpdate, admin: AdminToken, session: DbSession) -> ConfigOut:
    if "price_api_key" in body.model_fields_set:
        _check_price_api_key(body.price_api_key)
    if "price_fallback_api_key" in body.model_fields_set:
        _check_header_key("price_fallback_api_key", body.price_fallback_api_key)
    if body.model_fields_set & {"price_provider", "price_fallback_provider"}:
        eff = appsettings.effective()
        primary = (
            body.price_provider if "price_provider" in body.model_fields_set else None
        ) or eff.price_provider
        fallback = (
            body.price_fallback_provider
            if "price_fallback_provider" in body.model_fields_set
            else None
        ) or eff.price_fallback_provider
        if fallback != "none" and fallback == primary:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "the fallback price provider must differ from the provider",
            )
    if "ai_api_key" in body.model_fields_set:
        _check_header_key("ai_api_key", body.ai_api_key)
    if body.model_fields_set & {"ai_provider", "ai_base_url"}:
        eff = appsettings.effective()
        _check_local_base_url(
            body.ai_provider if "ai_provider" in body.model_fields_set else eff.ai_provider,
            body.ai_base_url if "ai_base_url" in body.model_fields_set else eff.ai_base_url,
        )
    if "timezone" in body.model_fields_set:
        _check_timezone_in_database(session, body.timezone)
    changes: dict[str, Any] = {}
    for key in body.model_fields_set:
        value = getattr(body, key)
        if value is None and key not in NULLABLE_KEYS:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"{key} cannot be null; DELETE /config/{key} resets it to the env default",
            )
        if isinstance(value, SyncSchedule):
            value = value.model_dump()
        elif isinstance(value, Decimal):
            value = str(value)  # money stays a decimal string in the JSON column
        changes[key] = value
    _bind_price_keys(changes)
    presentation_changed = bool(changes.keys() & set(agent_ui_settings.PRESENTATION_KEYS))
    if "agent_ui_icon" in changes:
        icon_name = body.agent_ui_icon
        changes[agent_ui_settings.ICON_SVG] = (
            agent_ui_settings.download_icon(icon_name) if icon_name is not None else None
        )
    if changes:
        # The settings hold who may sign in and where data is sent.
        identity.lock_people(session, caller=admin)
        if presentation_changed:
            agent_ui_settings.lock_presentation(session)
        appsettings.set_values(session, changes, actor_token_id=admin.id)
        if presentation_changed:
            notify_agent_ui(session, "summary", {"settings": True})
        session.commit()
        appsettings.invalidate()
        # The daily sync time reads in the household zone (decision 111), so a
        # time zone change moves its trigger too.
        if appsettings.SYNC_SCHEDULE_KEY in changes or "timezone" in changes:
            scheduler.reschedule_sync()
        if appsettings.SCHEDULE_WINDOW_KEY in changes:
            _apply_schedule_window(session, admin.id)
    return _config_out(session)


@router.delete("/{key}")
def reset_config(key: str, admin: AdminToken, session: DbSession) -> ConfigOut:
    # The Plaid keys are not config keys here: they change only through
    # /plaid/keys, which takes admin scope (decision 206).
    if (
        key not in appsettings.ALL_KEYS
        or key in appsettings.PRICE_KEY_BINDINGS.values()
        or key in appsettings.PLAID_KEYS
        or key in agent_ui_settings.SERVER_KEYS
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown config key: {key}")
    if key in ("ai_provider", "ai_base_url"):
        eff, env = appsettings.effective(), get_settings()
        _check_local_base_url(
            env.ai_provider if key == "ai_provider" else eff.ai_provider,
            env.ai_base_url if key == "ai_base_url" else eff.ai_base_url,
        )
    identity.lock_people(session, caller=admin)
    presentation_changed = key in agent_ui_settings.PRESENTATION_KEYS
    if presentation_changed:
        agent_ui_settings.lock_presentation(session)
    appsettings.reset_value(session, key, actor_token_id=admin.id)
    if key == "agent_ui_icon":
        appsettings.reset_value(session, agent_ui_settings.ICON_SVG, actor_token_id=admin.id)
    if presentation_changed:
        notify_agent_ui(session, "summary", {"settings": True})
    if key in appsettings.PRICE_KEY_BINDINGS:
        appsettings.reset_value(
            session, appsettings.PRICE_KEY_BINDINGS[key], actor_token_id=admin.id
        )
    session.commit()
    appsettings.invalidate()
    if key in (appsettings.SYNC_SCHEDULE_KEY, "timezone"):
        scheduler.reschedule_sync()
    if key == appsettings.SCHEDULE_WINDOW_KEY:
        _apply_schedule_window(session, admin.id)
    return _config_out(session)


class AiCheckIn(BaseModel):
    """The provider setup to check. Each absent field falls back to the saved
    setting, so the settings card can check what is in its form before it is
    saved. Nothing here is stored."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["openai", "local", "anthropic"] | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = Field(
        None, description="A key to use instead of the stored one; never stored by this call."
    )
    use_stored_key: bool = Field(
        True,
        description="With no api_key: send the stored key (true) or no key at all (false). "
        "The stored key goes only to the saved provider and base URL: checking any other "
        "sends no key, and the answer says so (`key_sent`, `message`).",
    )
    timeout_seconds: int | None = Field(None, ge=AI_TIMEOUT_MIN_SECONDS, le=AI_TIMEOUT_MAX_SECONDS)

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(("http://", "https://")):
            raise ValueError("must be an http(s) URL")
        return v

    @field_validator("model")
    @classmethod
    def _non_blank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("must not be blank")
        return v.strip() if v is not None else v


class AiModelsOut(BaseModel):
    listed: bool = Field(description="False when the server offers no model list (HTTP 404/405).")
    models: list[str] = Field(description=f"Model ids, sorted; at most {ai_providers.MAX_MODELS}.")
    key_sent: bool = Field(description="Whether the request carried an API key.")
    message: str


class AiTestOut(BaseModel):
    ok: bool = Field(description="Reachable, authenticated, and the model answered as expected.")
    reachable: bool
    authenticated: bool | None = Field(description="None when the server's answers do not say.")
    model_listed: bool | None = Field(description="None when the server offers no model list.")
    answered: bool | None = Field(description="The model replied with the JSON Purser asks for.")
    network: Literal["this_machine", "private_network", "public_internet", "unknown"] = Field(
        description="Where the server's address resolves; a 'local' provider on the public "
        "internet gets a warning."
    )
    key_sent: bool
    elapsed_ms: int | None = Field(description="How long the model took to answer.")
    message: str = Field(description="What happened, in one or two sentences; never the key.")
    warning: str | None


STORED_KEY_HELD = (
    "The stored key was not sent: Purser sends it only to the saved provider and address. "
    "Enter this server's key to check with one."
)


@dataclasses.dataclass(frozen=True)
class _AiCheck:
    settings: Settings
    # A stored key exists and the call asked for it, but the destination
    # checked is not the saved one, so no key was sent (#667).
    stored_key_held: bool

    def message(self, text: str) -> str:
        return f"{text} {STORED_KEY_HELD}" if self.stored_key_held else text


def _ai_check_settings(body: AiCheckIn, request: Request) -> _AiCheck:
    """The setup a check runs with: the form's values over the saved ones.
    The stored key goes only where categorization would send it, the saved
    provider at the saved base URL (#667); any other destination gets the
    request's key or none. The call row records the host checked."""
    _check_header_key("api_key", body.api_key)
    saved = appsettings.effective()
    update: dict[str, Any] = {}
    if body.provider is not None:
        update["ai_provider"] = body.provider
    if body.base_url is not None:
        update["ai_base_url"] = body.base_url
    if body.model is not None:
        update["ai_model"] = body.model
    if body.timeout_seconds is not None:
        update["ai_timeout_seconds"] = body.timeout_seconds
    settings = saved.model_copy(update=update)
    if settings.ai_provider not in ai_providers.PROVIDERS or settings.ai_provider == "none":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "choose an AI provider to check")
    held = False
    if body.api_key is not None:
        key: str | None = body.api_key
    elif body.use_stored_key and saved.ai_api_key:
        target = ai_providers.destination(settings)
        if target is not None and target == ai_providers.destination(saved):
            key = saved.ai_api_key
        else:
            key, held = None, True
    else:
        key = None
    settings = settings.model_copy(update={"ai_api_key": key})
    target = ai_providers.destination(settings)
    request.state.audit_detail = {
        "ai_check": {
            "provider": settings.ai_provider,
            "host": ai_providers.host_of(target[1]) if target else None,
            "key_sent": bool(key),
        }
    }
    return _AiCheck(settings=settings, stored_key_held=held)


@router.post("/ai/models")
def ai_models(body: AiCheckIn, request: Request, _: AdminToken) -> AiModelsOut:
    """The models the provider offers, for picking one (#640). One GET to the
    server's model list; a server without one says so instead of failing.
    The stored key is sent only to the saved provider and base URL (#667)."""
    check = _ai_check_settings(body, request)
    settings = check.settings
    key_sent = bool(settings.ai_api_key)
    try:
        listing = ai_providers.list_models(settings)
    except ai_providers.AiProviderError as exc:
        return AiModelsOut(
            listed=False,
            models=[],
            key_sent=key_sent,
            message=check.message(ai_providers.failure_message(exc, settings)),
        )
    if not listing.listed:
        return AiModelsOut(
            listed=False,
            models=[],
            key_sent=key_sent,
            message=check.message("This server does not list its models: type the model name."),
        )
    return AiModelsOut(
        listed=True,
        models=listing.models,
        key_sent=key_sent,
        message=check.message(f"Found {len(listing.models)} models."),
    )


@router.post("/ai/test")
def ai_test(body: AiCheckIn, request: Request, _: AdminToken) -> AiTestOut:
    """Test connection (#640): reachable, authenticated, and the model
    answers in the JSON shape Purser parses. Two requests to the provider
    (its model list, and one short question), or three the first time a model
    refuses temperature 0 and is asked again without it. Messages never
    contain the key or the provider's reply. The stored key is sent only to
    the saved provider and base URL (#667)."""
    check = _ai_check_settings(body, request)
    report = ai_providers.check_connection(check.settings)
    log.info(
        "ai.connection_test",
        provider=check.settings.ai_provider,
        ok=report.ok,
        network=report.network,
        key_sent=report.key_sent,
    )
    out = dataclasses.asdict(report)
    return AiTestOut(**(out | {"message": check.message(report.message)}))


class ClockOut(BaseModel):
    ledger_today: date_type = Field(
        description="Today in the household time zone: the newest date a dated write accepts."
    )
    timezone: str = Field(description="The household time zone (IANA name) the ledger day uses.")


@clock_router.get("/clock")
@live(SETTINGS, CLOCK)
def get_clock(token: ReadToken) -> ClockOut:
    """The ledger day and the household time zone it follows (#471, decision
    105). Read scope: a client that dates a write (a share count, a position)
    needs the server's "today", which the time zone setting decides and which
    is not the browser's or UTC's date."""
    return ClockOut(ledger_today=clock.ledger_today(), timezone=clock.timezone_name())
