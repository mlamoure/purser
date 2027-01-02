"""Application settings, sourced from PURSER_* environment variables."""

from functools import lru_cache
from typing import Annotated, Self

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from purser.config_secrets import SecretFileError, read_secret_file

# The secrets a deployment may give as a file instead of a value (#760,
# decision 156): each setting and the field of its `_FILE` variable. The file
# holds exactly what the variable would; see Settings._secrets_from_files and
# purser.config_secrets, which reads the files.
SECRET_FILE_FIELDS = {
    "encryption_key": "encryption_key_file",
    "database_url": "database_url_file",
    "oidc_client_secret": "oidc_client_secret_file",
    "ai_api_key": "ai_api_key_file",
}


class Settings(BaseSettings):
    # hide_input_in_errors: a ValidationError's text would otherwise quote the
    # rejected input, and a secret must never reach a log line or a traceback
    # (#760). Each validator's message names its variable and the bad entry.
    model_config = SettingsConfigDict(
        env_prefix="PURSER_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    # Secrets are kept out of repr() (repr=False), so a logged or printed
    # Settings never shows them. Each may come from a file instead: see
    # SECRET_FILE_FIELDS and the *_file fields.
    database_url: str = Field(
        default="postgresql+psycopg://purser:purser@localhost:5432/purser", repr=False
    )
    database_url_file: str | None = None
    # Fernet key for data encrypted at rest (raw bank envelopes, SimpleFIN
    # access URLs, webhook secrets). REQUIRED at startup — every role command
    # fails fast without it (enforced in purser.crypto, not here, so the error
    # message stays actionable). Accepts comma-separated keys for rotation
    # (first key encrypts). Generate with `purser keygen`.
    encryption_key: str | None = Field(default=None, repr=False)
    encryption_key_file: str | None = None
    log_level: str = "INFO"
    # Set when running a dedicated `purser worker` so the API process skips jobs.
    disable_scheduler: bool = False
    # A copy started inert (#813, decision 200): no scheduler and no outbound
    # call (purser.inert); for a restored backup or a rehearsal copy.
    inert: bool = False
    host: str = "0.0.0.0"
    port: int = 8000
    # How many processes `purser serve` runs on its ports (#1435, decision
    # 376): one Python process answers one request's Python work at a time,
    # so reads in parallel need more than one. Above 1 the jobs run in a
    # separate `purser worker` (PURSER_DISABLE_SCHEDULER), never in serve.
    serve_processes: int = Field(default=1, ge=1, le=32)
    # The HTTPS port native clients connect to (#1332, decision 362), served
    # by `purser serve` beside the plain HTTP port above with a certificate
    # from Purser's own certificate authority (purser.tls). Browsers and
    # agents keep the HTTP port.
    # 0 turns it off (decision 362, #1350 review).
    https_port: int = Field(default=8443, ge=0, le=65535)
    # The port clients reach the HTTPS port at, when the deployment publishes
    # it on another (Compose passes its PURSER_HTTPS_HOST_PORT; the Helm chart
    # its Service port). Only the "Connect a device" link reads it; unset
    # means https_port.
    https_host_port: int | None = Field(default=None, ge=1, le=65535)
    # External base URL of this instance (cookie security + OIDC redirect URI).
    public_url: str = "http://localhost:8000"
    # Other exact names this machine is reached by (#633, decision 132): its
    # IP address, short host name, <name>.local. The MCP Host guard and the
    # admin's cross-site check accept them besides public_url's host and
    # localhost; public_url stays the address Purser gives out. A comma-
    # separated string in the environment; a wildcard or a malformed entry
    # stops startup (purser.network.parse_allowed_hosts).
    allowed_hosts: Annotated[tuple[str, ...], NoDecode] = ()
    # The address the deployment publishes Purser's port on, as it reports
    # it (#632): Compose passes its own PURSER_BIND_ADDRESS (127.0.0.1 by
    # default, 0.0.0.0 for the home network). Read only to report how Purser
    # is reached (purser.network.reach_mode); unset means the deployment does
    # not say, and the report says "unknown" rather than guess.
    bind_address: str | None = None
    # Browser-session lifetime. Absolute cap in days — single source for both
    # the token expiry and the cookie max-age. Idle timeout in hours — a
    # session with no request for this long stops authenticating (sliding:
    # any request refreshes it via last_used_at).
    session_ttl_days: int = 7
    session_idle_hours: int = 8
    # A signed-in device's sliding lifetime in days (#1330): a native client's
    # grant ends this long after its last token refresh. Browser sign-ins
    # follow the session lifetime above instead.
    grant_ttl_days: int = 90
    # Password sign-in throttling (issue #212, DESIGN decision 59), in-memory
    # per process. Failures count per email (casefolded) and per client
    # address; at the limit, POST /auth/login answers 429 + Retry-After
    # without checking the password, for a backoff that starts at
    # login_backoff_seconds and doubles per further failure up to
    # login_backoff_max_seconds. Success clears the email's count, never the
    # address's; a count is forgotten after login_failure_reset_seconds with
    # no failure and no lockout in force. A limit of 0 switches it off.
    login_max_failures: int = 5
    login_ip_max_failures: int = 20
    login_backoff_seconds: int = 30
    login_backoff_max_seconds: int = 900
    login_failure_reset_seconds: int = 3600
    # The largest request body accepted, in bytes (#429): bigger is refused
    # with 413 before it is buffered — FastAPI reads a body before it checks
    # credentials. 32 MiB holds decades of QIF/CSV history. 0 turns it off.
    max_request_bytes: int = 32 * 1024 * 1024
    # The largest Quicken for Mac data file POST /import/quicken (and its
    # preview) accepts, in bytes (#810). Those two routes take the file as a
    # multipart upload, read only after the caller is authenticated and
    # spooled to disk, so they have their own limit; every other request
    # keeps max_request_bytes. 0 turns it off.
    quicken_max_file_bytes: int = 1024 * 1024 * 1024
    # The most rows one file import (QIF, CSV or a Quicken data file's
    # registers; preview or commit) takes, a split row counting one per
    # split line (#970). The parsers stop at the first line past it. 0 turns
    # it off; a negative value stops startup.
    import_max_rows: int = Field(default=500_000, ge=0)
    # The most (line, entry) checks one import's category_overrides may cost,
    # counted before any matching (#970, core.import_overrides.MAX_PAIRS):
    # per line, the entries whose payee text the line's payee contains.
    # 0 turns it off; a negative value stops startup.
    import_max_override_checks: int = Field(default=10_000_000, ge=0)
    # Audit retention (issue #122): call + change rows older than this are
    # pruned nightly by audit.prune_daily. Uniform for reads and writes
    # (owner decision, DESIGN decision 31); the API floor (7d) keeps a
    # tamper-evidence window even if an admin turns it all the way down.
    audit_retention_days: int = 90
    # OIDC against a generic OpenID Provider (e.g. Authentik). Enabled when
    # issuer + client id + secret are all set.
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = Field(default=None, repr=False)
    oidc_client_secret_file: str | None = None
    # Auto-provision unknown OIDC subjects as member users (#211). Off by
    # default: an unknown subject gets "account not provisioned" instead of
    # a write-scoped account minted for anyone the OP will issue a token to.
    oidc_auto_provision: bool = False
    # Optional AI categorization (BYO provider). Off by default; the core is
    # fully functional without it (DESIGN §11). `local` is a model the user
    # runs behind an OpenAI-compatible API (decision 133): same code path as
    # `openai`, but it never falls back to the cloud default URL below.
    ai_provider: str = "none"  # none | openai | local | anthropic
    ai_base_url: str = "https://api.openai.com/v1"  # any OpenAI-compatible endpoint
    ai_api_key: str | None = Field(default=None, repr=False)
    ai_api_key_file: str | None = None
    ai_model: str | None = None
    # Seconds to wait for one provider answer. A model on modest hardware can
    # need longer than a hosted service; 30 is the value before #640.
    ai_timeout_seconds: int = 30
    # The model's confidence floor (#694, decision 141): an AI category guess
    # below it is not applied, so the row stays uncategorized and needs
    # review. 0 to 1.
    ai_min_confidence: float = Field(default=0.7, ge=0, le=1)
    # The most transactions the automatic categorization pass (after a sync,
    # POST /categorize/run) and asks by an API token (POST /categorize/ask,
    # MCP recategorize_with_ai; dry runs included, #876) together send to the
    # AI provider in one ledger day (#776, decision 161); the pass goes newest
    # first and the rest wait for a later day. 0 sends none. Rules and payee
    # memory are not limited, and neither is a person signed in to the web app
    # asking about chosen transactions.
    ai_daily_limit: int = Field(default=200, ge=0, le=10000)
    # Flag bank-sync rows with no category as needing review (#694, decision
    # 141). Reconciliation adjustments are flagged whatever this says.
    review_uncategorized: bool = True
    # Needs attention counts an uncategorized transaction toward its total
    # (the navigation's number, the Dashboard header, needs_attention's
    # `total`) only when its transaction date is the ledger day or one of
    # this many days before it (#750). The web page links to older rows in
    # Transactions. By transaction date, never by arrival, so a
    # first sync bringing months of history does not flood the count.
    attention_uncategorized_days: int = Field(default=90, ge=1, le=3650)
    # How far ahead scheduled transactions are created (#1674).
    schedule_materialize_days: int = Field(default=60, ge=30, le=365)
    # MCP Apps presentation layer (issue #72): directory holding the built
    # self-contained widget bundles served as ui://purser/* resources. The
    # image build drops them at /app/widgets; dev falls back to
    # frontend/dist-widgets when this dir has nothing to serve.
    widgets_dir: str = "/app/widgets"
    # Manually tracked holdings (#390, decision 89): the daily-close provider
    # (`none`, `tiingo` or `eodhd`), a fallback asked for what it cannot
    # answer (#686, decision 139; `none` by default), and how many days old
    # a close may be before a position is reported as priced on a stale
    # close. The providers' API keys are NOT env settings: they live only in
    # the encrypted app settings (Settings, Market data), because Purser is
    # the party that sends them.
    price_provider: str = "none"
    price_fallback_provider: str = "none"
    # Crypto prices (#1211, decision 239): `none` (default: nothing is asked)
    # or `coinbase` (public market data, no key). A symbol typed crypto is
    # asked only of it, a security never.
    price_crypto_provider: str = "none"
    price_stale_days: int = 7
    # Performance benchmarks (#1344, decision 345): up to five symbols the
    # daily price job fetches for comparison, the first the default line.
    # ETFs give total return; an index (``GSPC.INDX`` on EODHD) is price only.
    price_benchmarks: Annotated[tuple[str, ...], NoDecode] = ("SPY",)
    # The class ETFs of the blended benchmark "Your target mix" (#1347,
    # decision 374): one symbol per asset class, comma-separated
    # ``class=SYMBOL`` pairs in the environment. When set it is the whole
    # map: a class it leaves out has none, and an empty value means none.
    price_class_benchmarks: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=lambda: dict(_default_class_benchmarks())
    )
    # Feed freshness (#480): a mapped account whose bank balance date is more
    # than this many days old is stale (feed.stale fires once per frozen date).
    feed_stale_days: int = 4
    # Plaid, the second bank-feed provider (#688), is built but not released
    # (#1030): off, every /plaid route answers 404 and the UI shows no Plaid
    # entry point. On only to test it. The release that ships Plaid is
    # expected to remove this switch.
    plaid_enabled: bool = False
    # Where MCP event webhooks may be delivered (#721, decision 150): exact
    # https origins (scheme, host, port), comma-separated in the
    # environment. Empty by default, so webhook delivery is off until an
    # admin names an origin; events/poll works without it. The allowlist is
    # the destination check: a home network's own agent gateway is on a
    # private address, so "public addresses only" cannot be the rule.
    # Runtime-editable (Config, Settings -> Agents & API -> Events).
    event_callback_origins: Annotated[tuple[str, ...], NoDecode] = ()
    # Retention of the delivery log (#735, decision 150): finished webhook
    # deliveries (admin webhooks' and agents' event subscriptions', delivered
    # or failed) and ended event subscriptions older than this are pruned
    # nightly by webhooks.prune_daily. Never a delivery still waiting, and
    # never a row a lease, a replay or the handshake cache still needs. 30
    # days is the events replay ceiling; the floor (7) is how long a verified
    # callback is remembered. Env-only.
    delivery_retention_days: int = Field(default=30, ge=7, le=3650)
    # The household time zone (#471, decision 105): an IANA name whose
    # calendar date is the ledger day — "today" for schedules, matching,
    # suggestions, the digest, net worth, reconciliation, holdings and
    # feed freshness. Instants (audit, fetches, sessions) stay UTC, and so do
    # the scheduler's job times except the daily sync's and
    # transactions.book_due's. UTC by default, so existing installs keep
    # the day they had. Runtime-editable (Config, Settings).
    timezone: str = "UTC"
    # Optional Grafana base URL for links.grafana deep links on tool
    # responses (readmodel dashboards); links are omitted entirely when unset.
    grafana_url: str | None = None
    # Optional base URL of the deployed docs site (issue #156). search_docs
    # returns absolute links when set, site-relative paths when not. Instance
    # identity like public_url — env-only, never a runtime override.
    docs_url: str | None = None
    # Source URL for the public footer, GET /source and /llms.txt.
    source_url: str = "https://github.com/mlamoure/purser"

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _exact_host_names(cls, v: object) -> tuple[str, ...]:
        from purser.network import parse_allowed_hosts

        if isinstance(v, str):
            return parse_allowed_hosts(v)
        if isinstance(v, (list, tuple)):
            return parse_allowed_hosts(",".join(str(item) for item in v))
        raise ValueError("PURSER_ALLOWED_HOSTS must be a comma-separated list of host names")

    @field_validator("event_callback_origins", mode="before")
    @classmethod
    def _callback_origins(cls, v: object) -> tuple[str, ...]:
        from purser.network import parse_callback_origins

        if isinstance(v, (str, list, tuple)):
            return parse_callback_origins(v)
        raise ValueError("PURSER_EVENT_CALLBACK_ORIGINS must be a comma-separated list of origins")

    @field_validator("price_benchmarks", mode="before")
    @classmethod
    def _benchmarks(cls, v: object) -> tuple[str, ...]:
        if isinstance(v, (str, list, tuple)):
            from purser.core.holdings import parse_benchmarks

            return parse_benchmarks(v)
        raise ValueError("PURSER_PRICE_BENCHMARKS must be a comma-separated list of symbols")

    @field_validator("price_class_benchmarks", mode="before")
    @classmethod
    def _class_benchmarks(cls, v: object) -> dict[str, str]:
        if isinstance(v, (str, dict)):
            from purser.core.holdings import parse_class_benchmarks
            from purser.investments.allocation import CLASSES

            try:
                return parse_class_benchmarks(v, CLASSES)
            except ValueError as exc:
                raise ValueError(f"PURSER_PRICE_CLASS_BENCHMARKS: {exc}") from exc
        raise ValueError("PURSER_PRICE_CLASS_BENCHMARKS must be comma-separated class=SYMBOL pairs")

    @field_validator("timezone")
    @classmethod
    def _iana_timezone(cls, v: str) -> str:
        from purser.clock import is_valid_timezone

        if not is_valid_timezone(v):
            raise ValueError(f"PURSER_TIMEZONE must be an IANA time zone name, got {v!r}")
        return v

    @model_validator(mode="after")
    def _two_ports(self) -> Self:
        """The HTTPS port cannot be the HTTP port: one of the two servers
        would fail to bind (#1332)."""
        if self.https_port == self.port:
            raise ValueError(
                f"PURSER_HTTPS_PORT and PURSER_PORT are both {self.port}: the HTTPS port for "
                "the Purser apps needs a port of its own (8443 by default), or 0 to turn it off"
            )
        return self

    @model_validator(mode="after")
    def _secrets_from_files(self) -> Self:
        """Resolve each `_FILE` variable into its setting (#760, decision 156).

        An empty variable counts as unset (Compose passes `${VAR:-}`), both
        forms set is refused rather than one picked silently, and the file is
        read here, once per Settings: `get_settings()` builds one per process,
        so a changed file takes effect at the next start, like the
        environment. Failures raise SecretFileError (see its docstring for why
        it is not a ValueError)."""
        for field, file_field in SECRET_FILE_FIELDS.items():
            variable, file_variable = f"PURSER_{field.upper()}", f"PURSER_{file_field.upper()}"
            value_set = field in self.model_fields_set and getattr(self, field) != ""
            if getattr(self, field) == "":
                setattr(self, field, type(self).model_fields[field].default)
            if getattr(self, file_field) == "":
                setattr(self, file_field, None)
            path = getattr(self, file_field)
            if path is None:
                continue
            if value_set:
                raise SecretFileError(
                    f"{variable} and {file_variable} are both set; set only one of them"
                )
            setattr(self, field, read_secret_file(file_variable, path))
        return self

    @property
    def oidc_enabled(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret)

    @property
    def cookie_secure(self) -> bool:
        return self.public_url.startswith("https://")


def _default_class_benchmarks() -> dict[str, str]:
    from purser.core.holdings import DEFAULT_CLASS_BENCHMARKS

    return DEFAULT_CLASS_BENCHMARKS


# Variables Purser no longer reads, with what replaced them; create_app logs a
# warning for each one still set, so an upgrade does not ignore it silently.
REMOVED_ENV_VARS = {
    # #613: privacy is a per-call choice the agent makes (withhold), not a
    # user setting.
    "PURSER_PRIVACY_PURCHASE": "agents now ask for privacy per call with withhold",
    "PURSER_PRIVACY_AMOUNT": "agents now ask for privacy per call with withhold",
    # #694: a transaction needs review only for a reason (no category on a
    # bank-sync row, or a reconciliation adjustment), so nothing ages out and
    # no server-side pass clears rows.
    "PURSER_AI_REVIEW": "the server-side review pass was removed",
    "PURSER_REVIEW_MAX_AGE_DAYS": "rows no longer age out of review",
}


def removed_env_vars_set() -> dict[str, str]:
    """The removed variables still present in the environment."""
    import os

    return {name: why for name, why in REMOVED_ENV_VARS.items() if name in os.environ}


@lru_cache
def get_settings() -> Settings:
    return Settings()
