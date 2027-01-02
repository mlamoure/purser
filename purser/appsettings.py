"""Persisted, admin-editable runtime configuration (issue #102).

Environment variables (``purser/config.py``) are the bootstrap defaults;
rows in ``app_settings`` override them. ``effective()`` returns a plain
``Settings`` object with the overrides applied, so consuming call sites
swap ``get_settings()`` for ``appsettings.effective()`` and nothing else.

The registry below is deliberately curated: infrastructure settings
(database URL, encryption key, bind host/port, public URL, log level)
are env-only and never editable at runtime. Secret values are Fernet-
encrypted at rest and write-only through the API.

Overrides are cached per-process for CACHE_TTL_SECONDS (session auth reads
them on every request). Writers must commit and then call ``invalidate()``;
the /config API layer does both. Every other serve process drops its copy
when the commit's live notice reaches it (``live.hub``, #1435, decision
376), so a write is seen everywhere within the notice's delivery; the TTL
bounds what a process without a listener (``purser worker``) can miss.
"""

import json
import threading
import time
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import JSON, select
from sqlalchemy.orm import Session

from purser import audit, crypto
from purser.agent_ui import settings as agent_ui_settings
from purser.config import Settings, get_settings
from purser.core import matching as core_matching
from purser.models import AppSetting

SYNC_SCHEDULE_KEY = "sync_schedule"
# The price provider's API key (#390, decision 89) is a standalone secret key,
# not an overlay: there is deliberately no PURSER_* env default for it. Purser
# is the party that sends it, so it lives only here, Fernet-encrypted and
# write-only like the other secrets.
PRICE_API_KEY = "price_api_key"
# The fallback provider's key (#686, decision 139), stored the same way.
PRICE_FALLBACK_API_KEY = "price_fallback_api_key"
# Which provider each stored key was entered for (#698). The two slots are
# roles (the provider, the fallback); a key is sent only to the provider it
# was entered for, so changing or swapping providers (Settings, PUT/DELETE
# /config, or PURSER_PRICE_PROVIDER) never hands one provider another's key.
# A key stored before the binding existed was Tiingo's, the only provider
# until #686; an unbound fallback key goes nowhere until it is entered again.
PRICE_KEY_BINDINGS = {
    PRICE_API_KEY: "price_api_key_provider",
    PRICE_FALLBACK_API_KEY: "price_fallback_api_key_provider",
}
_UNBOUND_PRICE_KEY_PROVIDER = {PRICE_API_KEY: "tiingo", PRICE_FALLBACK_API_KEY: None}
# A person's own Plaid keys (#688 slice 1b, DESIGN §7.7): standalone keys
# with no PURSER_* default, set by an administrator's sign-in or an admin API
# token (``PUT /plaid/keys``), never through ``PUT /config``. The client id
# and secret are secrets (Fernet, write-only); the environment (``sandbox`` or
# ``production``) says which Plaid host every call goes to.
PLAID_CLIENT_ID = "plaid_client_id"
PLAID_SECRET = "plaid_secret"
PLAID_ENVIRONMENT = "plaid_environment"
PLAID_KEYS = (PLAID_CLIENT_ID, PLAID_SECRET, PLAID_ENVIRONMENT)
SCHEDULE_WINDOW_KEY = "schedule_materialize_days"
# Keys that overlay Settings attributes 1:1 (names must match config.Settings).
OVERLAY_KEYS = (
    "ai_provider",
    "ai_model",
    "ai_base_url",
    "ai_api_key",
    # Provider answer timeout (#640, decision 133).
    "ai_timeout_seconds",
    "grafana_url",
    "session_ttl_days",
    "session_idle_hours",
    # A signed-in device's sliding lifetime (#1330).
    "grant_ttl_days",
    "audit_retention_days",
    # OIDC is runtime-editable (issue #105): OidcClient is built per request
    # and password login is independent, so an administrator with a password
    # (the first one always has one) can put a bad value right. Someone who
    # signs in only through SSO cannot sign in until then (#1690).
    # public_url (the redirect-URI base) stays env-only.
    "oidc_issuer",
    "oidc_client_id",
    "oidc_client_secret",
    "oidc_auto_provision",
    # The AI confidence floor and the "no category" review reason (#694,
    # decision 141).
    "ai_min_confidence",
    "review_uncategorized",
    # The automatic pass's daily limit on provider requests (#776, decision 161).
    "ai_daily_limit",
    # The look-back window of Needs attention's uncategorized count (#750).
    "attention_uncategorized_days",
    # How far ahead scheduled transactions are created (#1674).
    SCHEDULE_WINDOW_KEY,
    "price_provider",
    "price_fallback_provider",
    # The crypto price provider (#1211, decision 239): none | coinbase.
    "price_crypto_provider",
    "price_stale_days",
    # Performance benchmarks (#1344, decision 345): up to five symbols.
    "price_benchmarks",
    # The blended benchmark's class ETFs (#1347, decision 374): the whole map.
    "price_class_benchmarks",
    "feed_stale_days",
    # The household time zone (#471, decision 105): the ledger day follows it.
    "timezone",
    # Allowed MCP event webhook origins (#721, decision 150).
    "event_callback_origins",
)
# "Ask me before" (#722, decision 151): whether Purser asks the person, through
# the agent's client (MCP elicitation), before a consequential write. A
# standalone key like the sync schedule: the person's own choice in Settings,
# with no PURSER_* environment default. Absent means "never".
ASK_BEFORE_KEY = "ask_before"
ASK_BEFORE_VALUES = ("never", "when_supported", "always")
# "When a bank row arrives for something Purser already recorded" (#1047,
# decision 186): the one household option for every automatic settle path —
# transfers, scheduled bills, hand entries, split entries. ``when_certain``
# (absent: the default) matches on its own when the match is certain;
# ``recommend`` leaves every match for the person to approve. A standalone
# key like "Ask me before": no PURSER_* default.
AUTO_MATCH_KEY = "auto_match"
# The household's transfer window (#798, decision 195): how many days apart two
# bank rows of exactly opposite amounts may be and still pair as a transfer
# (on their own when certain, otherwise a card), 0 to 7; absent = 5. Past it,
# up to 7 days, a pair is only recommended. Standalone like auto_match: no
# PURSER_* default.
TRANSFER_WINDOW_KEY = "transfer_window_days"
# The household's entry match window (#1186, decision 222): how many days a
# bank row's date may be from a one-off entry's (an expected row no schedule
# made) and still settle it by exact amount, 0 to 14; absent = 5. The late
# rule's grace for a hand entry follows it. Standalone like the transfer
# window: no PURSER_* default.
ENTRY_MATCH_KEY = "entry_match_days"
# Other uncategorized transactions (#796): the person snoozed the
# recommendation until a day (an ISO date) or chose not to see it again
# ("always"). Standalone like "Ask me before": no PURSER_* default, no field
# in Settings; absent means shown. Written by attention.dismiss.
UNCATEGORIZED_OTHER_HIDDEN_KEY = "uncategorized_other_hidden"
UPDATE_CHECKS_KEY = "update_checks_enabled"
ALL_KEYS = (
    UPDATE_CHECKS_KEY,
    SYNC_SCHEDULE_KEY,
    ASK_BEFORE_KEY,
    AUTO_MATCH_KEY,
    TRANSFER_WINDOW_KEY,
    ENTRY_MATCH_KEY,
    UNCATEGORIZED_OTHER_HIDDEN_KEY,
    PRICE_API_KEY,
    PRICE_FALLBACK_API_KEY,
    *PRICE_KEY_BINDINGS.values(),
    *PLAID_KEYS,
    *agent_ui_settings.ALL_KEYS,
    *OVERLAY_KEYS,
)
SECRET_KEYS = frozenset(
    {
        "ai_api_key",
        "oidc_client_secret",
        PRICE_API_KEY,
        PRICE_FALLBACK_API_KEY,
        PLAID_CLIENT_ID,
        PLAID_SECRET,
    }
)
CACHE_TTL_SECONDS = 30.0

_MASK_SET = "set"
_MASK_UNSET = "unset"

_lock = threading.Lock()
_cache: tuple[float, dict[str, Any]] | None = None
# Moved by every invalidate(): a read that began before one never caches
# what it read, which may predate the write being announced (#1435).
_generation = 0


class SyncSchedule(BaseModel):
    """User-facing SimpleFIN sync schedule.

    Presets rather than raw cron. ``hour``/``minute`` apply to ``daily`` only
    and are a wall-clock time in the household time zone (``timezone``,
    decision 111): the scheduler reads the daily trigger in that zone, so the
    sync keeps its time on the clock across daylight-saving changes. The
    interval presets stay anchored in UTC so every one lands a fresh sync just
    before the 06:45 UTC matching job, and ``hourly`` (24 runs/day) sits
    exactly at the SimpleFIN Bridge budget — the per-connection fetch guard
    fails soft beyond it.
    """

    model_config = ConfigDict(extra="forbid")

    preset: Literal["daily", "every_12h", "every_6h", "hourly"] = "daily"
    hour: int | None = Field(
        None, ge=0, le=23, description="Daily only: the hour in the household time zone."
    )
    minute: int | None = Field(
        None, ge=0, le=59, description="Daily only: the minute in the household time zone."
    )

    @model_validator(mode="after")
    def _shape(self) -> "SyncSchedule":
        if self.preset == "daily":
            if self.hour is None:
                self.hour = 6
            if self.minute is None:
                self.minute = 30
        elif self.hour is not None or self.minute is not None:
            raise ValueError("hour/minute apply only to the daily preset")
        return self

    @property
    def follows_household_zone(self) -> bool:
        """True when the trigger reads in the household time zone (daily);
        the interval presets read in UTC."""
        return self.preset == "daily"

    def to_cron(self) -> dict[str, int | str]:
        if self.preset == "daily":
            assert self.hour is not None and self.minute is not None  # validator
            return {"hour": self.hour, "minute": self.minute}
        if self.preset == "every_12h":
            return {"hour": "6-23/12", "minute": 30}  # 06:30, 18:30 UTC
        if self.preset == "every_6h":
            return {"hour": "0-23/6", "minute": 30}  # 00/06/12/18:30 UTC
        return {"minute": 30}  # hourly, at :30


DEFAULT_SYNC_SCHEDULE = SyncSchedule()


def invalidate() -> None:
    """Drop the cached overrides (call after committing a write)."""
    global _cache, _generation
    with _lock:
        _cache = None
        _generation += 1


def _decode(row: AppSetting) -> Any:
    if row.value_enc is not None:
        return json.loads(crypto.decrypt(row.value_enc))
    return row.value


def overrides() -> dict[str, Any]:
    """Decoded app_settings rows, cached for CACHE_TTL_SECONDS."""
    global _cache
    with _lock:
        if _cache is not None and time.monotonic() - _cache[0] < CACHE_TTL_SECONDS:
            return _cache[1]
        generation = _generation
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        rows = session.execute(select(AppSetting)).scalars().all()
        decoded = {row.key: _decode(row) for row in rows if row.key in ALL_KEYS}
    with _lock:
        if generation == _generation:
            _cache = (time.monotonic(), decoded)
    return decoded


def effective() -> Settings:
    """Env-based Settings with any persisted overrides applied."""
    overlay = {k: v for k, v in overrides().items() if k in OVERLAY_KEYS}
    if not overlay:
        return get_settings()
    return get_settings().model_copy(update=overlay)


def price_key_for(provider: str) -> str | None:
    """The stored API key entered for price provider ``provider``, from
    either slot (#686, #698), or None. Read for that provider's call only;
    it never leaves the server and is never logged."""
    values = overrides()
    for slot, binding in PRICE_KEY_BINDINGS.items():
        raw = values.get(slot)
        if not (isinstance(raw, str) and raw.strip()):
            continue
        if values.get(binding, _UNBOUND_PRICE_KEY_PROVIDER[slot]) == provider:
            return raw
    return None


def sync_schedule() -> SyncSchedule:
    raw = overrides().get(SYNC_SCHEDULE_KEY)
    if raw is None:
        return DEFAULT_SYNC_SCHEDULE
    return SyncSchedule.model_validate(raw)


def ask_before() -> Literal["never", "when_supported", "always"]:
    """The "Ask me before" setting (#722): ``never`` unless a person chose
    otherwise in Settings. An unrecognised stored value reads as ``never``,
    today's behaviour, rather than failing every tool call."""
    raw = overrides().get(ASK_BEFORE_KEY)
    if raw == "when_supported":
        return "when_supported"
    if raw == "always":
        return "always"
    return "never"


def auto_match() -> Literal["recommend", "when_certain"]:
    """The household's matching option (#1047): ``when_certain`` unless a
    person chose ``recommend`` in Settings."""
    return "recommend" if overrides().get(AUTO_MATCH_KEY) == "recommend" else "when_certain"


def matches_on_its_own() -> bool:
    """Whether a certain match may settle without the person's approval:
    the one test every automatic settle path reads (decision 186)."""
    return auto_match() == "when_certain"


def transfer_window_days() -> int:
    """The household's transfer window in days (decision 195): the stored
    choice, or the default 5. A value the API could not have stored reads as
    the default rather than failing every pass."""
    raw = overrides().get(TRANSFER_WINDOW_KEY)
    if (
        isinstance(raw, int)
        and not isinstance(raw, bool)
        and 0 <= raw <= core_matching.TRANSFER_WINDOW_SETTING_MAX_DAYS
    ):
        return raw
    return core_matching.TRANSFER_WINDOW_DEFAULT_DAYS


def entry_match_days() -> int:
    """The household's entry match window in days (decision 222): the stored
    choice, or the default 5. A value the API could not have stored reads as
    the default rather than failing every pass."""
    raw = overrides().get(ENTRY_MATCH_KEY)
    if (
        isinstance(raw, int)
        and not isinstance(raw, bool)
        and 0 <= raw <= core_matching.ENTRY_MATCH_MAX_DAYS
    ):
        return raw
    return core_matching.ENTRY_MATCH_DEFAULT_DAYS


def _masked(key: str, value: Any) -> Any:
    if key in SECRET_KEYS:
        return _MASK_SET if value is not None else _MASK_UNSET
    return value


def set_values(session: Session, changes: dict[str, Any], *, actor_token_id: UUID | None) -> None:
    """Upsert override rows and write one audit entry for the whole change.

    Values must already be validated (the /config API models do). The caller
    commits, then calls ``invalidate()``.
    """
    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    for key, value in changes.items():
        if key not in ALL_KEYS:
            raise ValueError(f"unknown config key: {key}")
        row = session.get(AppSetting, key)
        before[key] = _masked(key, _decode(row)) if row is not None else None
        after[key] = _masked(key, value)
        if key in SECRET_KEYS:
            value_col, enc_col = None, crypto.encrypt(json.dumps(value))
        else:
            # JSON.NULL: an explicit null override must land as JSON null,
            # not SQL NULL (which the CHECK reserves for secret rows).
            value_col, enc_col = (JSON.NULL if value is None else value), None
        if row is None:
            session.add(
                AppSetting(key=key, value=value_col, value_enc=enc_col, updated_by=actor_token_id)
            )
        else:
            row.value = value_col
            row.value_enc = enc_col
            row.updated_at = datetime.now(UTC)
            row.updated_by = actor_token_id
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="config.update",
        entity_type="config",
        before=before,
        after=after,
    )


def reset_value(session: Session, key: str, *, actor_token_id: UUID | None) -> bool:
    """Remove one override (the env default applies again). False = no row.

    The caller commits, then calls ``invalidate()``.
    """
    if key not in ALL_KEYS:
        raise ValueError(f"unknown config key: {key}")
    row = session.get(AppSetting, key)
    if row is None:
        return False
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="config.reset",
        entity_type="config",
        before={key: _masked(key, _decode(row))},
        after={key: None},
    )
    session.delete(row)
    return True
