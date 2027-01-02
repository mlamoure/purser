"""SQLAlchemy ORM models.

The hand-written Alembic migrations are the schema, SCHEMA.md is the reference
generated from them, and DESIGN.md §3 says what the tables mean. These models
map the tables workstreams actually touch and grow incrementally with each
issue.
"""

import uuid
from datetime import date, datetime
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Column,
    FetchedValue,
    ForeignKey,
    Numeric,
    SmallInteger,
    Table,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, BYTEA, DATEMULTIRANGE, JSONB, TEXT
from sqlalchemy.dialects.postgresql import UUID as UUIDType
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, synonym
from sqlalchemy.types import UserDefinedType

from purser.crypto import EncryptedJSON, EncryptedText


class LtreeType(UserDefinedType[str]):
    """Minimal ltree mapping; values travel as dotted-path strings."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "LTREE"


class Base(DeclarativeBase):
    pass


def _tag_links(name: str, owner: str, target: str) -> Table:
    """The tags of a schedule, a schedule's line or a rule (#1728, migration 0169)."""
    return Table(
        name,
        Base.metadata,
        Column(owner, ForeignKey(target, ondelete="CASCADE"), primary_key=True),
        Column("tag_id", ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
    )


schedule_tags = _tag_links("schedule_tags", "schedule_id", "schedules.id")
schedule_line_tags = _tag_links("schedule_line_tags", "line_id", "schedule_lines.id")
rule_tags = _tag_links("rule_tags", "rule_id", "rules.id")


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    # Unique regardless of case (index on lower(email), migration 0041);
    # stored as entered. Look users up with service.email_matches.
    email: Mapped[str]
    display_name: Mapped[str | None]
    role: Mapped[str] = mapped_column(server_default="member")
    # An SSO link is the pair (issuer, subject), unique per pair (#429, D1).
    # A legacy link may carry a NULL issuer until its next sign-in records it.
    oidc_issuer: Mapped[str | None]
    oidc_subject: Mapped[str | None]
    password_hash: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    # When an administrator disabled the person (#1711); NULL means enabled.
    # Nothing of theirs gets in while it is set (``service.token_is_live``).
    # Decide on a fresh read (``service.is_disabled``, ``service.lock_user``),
    # never on this attribute of a user loaded earlier.
    disabled_at: Mapped[datetime | None]


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str]
    kind: Mapped[str] = mapped_column(server_default="api")  # api | session
    token_hash: Mapped[str]
    scopes: Mapped[list[str]] = mapped_column(ARRAY(TEXT))
    expires_at: Mapped[datetime | None]
    last_used_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    integration_id: Mapped[uuid.UUID | None]
    authorization: Mapped[dict[str, Any] | None] = mapped_column("authorization_enc", EncryptedJSON)
    # The signed-in device this session belongs to (#1330, migration 0122):
    # every session minted since then has one; API tokens never do.
    grant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("oauth_grants.id"))


class OAuthGrant(Base):
    """One signed-in device (#1330, decisions 313-316): a browser's
    ``purser-web`` sign-in or a native client's OAuth grant. Its access
    tokens are ``api_tokens`` rows of kind ``session`` carrying its id. While
    ``activated_at`` is NULL the grant is an authorization code waiting for
    its exchange, and ``expires_at`` is the code's expiry."""

    __tablename__ = "oauth_grants"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    client_id: Mapped[str]
    device_name: Mapped[str]
    role_access: Mapped[bool] = mapped_column(server_default=text("false"))
    scopes: Mapped[list[str]] = mapped_column(ARRAY(TEXT))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    activated_at: Mapped[datetime | None]
    last_used_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    code_hash: Mapped[str | None]
    code_challenge: Mapped[str | None]
    redirect_uri: Mapped[str | None]
    # Refresh tokens are ``purser_rt_<family>.<secret>``: the family is random
    # and fixed for the grant's life, only the current secret's hash is kept,
    # so a known family with any other secret is reuse (decision 313).
    refresh_family: Mapped[str | None]
    refresh_hash: Mapped[str | None]


class WebhookSubscription(Base):
    __tablename__ = "webhook_subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    url: Mapped[str]
    event_types: Mapped[list[str]] = mapped_column(ARRAY(TEXT))
    secret_enc: Mapped[bytes | None] = mapped_column(BYTEA)
    active: Mapped[bool] = mapped_column(server_default=text("true"))
    # Fan-out watermark over events.at (#219, decision 54): scans start here,
    # so a pass never re-walks the whole events table and a NEW subscription
    # (DEFAULT now()) receives no historical backlog.
    cursor_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    # A judged subscription's position is the (cursor_at, cursor_id) keyset
    # on events (#1014, migration 0088); the zero id means "from the start
    # of cursor_at", which is all an unjudged one keeps.
    cursor_id: Mapped[uuid.UUID] = mapped_column(
        server_default=text("'00000000-0000-0000-0000-000000000000'")
    )
    # When it started watching: created, or last turned back on (#1014). A
    # correction of a row first posted before this is never news to it.
    watching_since: Mapped[datetime] = mapped_column(server_default=text("now()"))
    # An event type added by an edit starts at the edit (#1014 review):
    # {type: ISO instant, or null for no limit}; "*" holds the instant for
    # every type not named, when "*" was added to a list of types.
    event_type_starts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    # Filters, corrections, an authorization header and the OpenClaw preset
    # (#1014, migration 0088, decision 184). The encrypted values are raw
    # Fernet bytes the code opens itself (``webhooks``), so a value that does
    # not decrypt never fails loading the row; rotate-key lists them.
    kind: Mapped[str] = mapped_column(server_default="generic")  # generic | openclaw
    filters_enc: Mapped[bytes | None] = mapped_column(BYTEA)  # JSON: webhook_data.Filters
    include_corrections: Mapped[bool] = mapped_column(server_default=text("false"))
    auth_header_name: Mapped[str | None]
    auth_header_value_enc: Mapped[bytes | None] = mapped_column(BYTEA)
    openclaw_enc: Mapped[bytes | None] = mapped_column(BYTEA)  # JSON: agent, channel, to, ...


class EventSubscription(Base):
    """An MCP Events webhook subscription (#721, decision 150): one per
    (token, callback URL, event name, canonical arguments), keyed by the
    derived ``handle`` the protocol calls the subscription ``id``. Owned by
    the token that created it; delivery stops when that token is revoked or
    expires, when the subscription's lease (``expires_at``) passes, or when
    its callback origin leaves the allowlist."""

    __tablename__ = "event_subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    handle: Mapped[str]
    token_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_tokens.id"))
    # The access token it was made (or last renewed) with (#1330): a native
    # grant's row is refreshed in place, and delivery stops when its token
    # is no longer this one.
    token_hash: Mapped[str]
    event_name: Mapped[str]
    # Canonical subscription arguments: filters may name accounts and amounts.
    arguments: Mapped[dict[str, Any]] = mapped_column("arguments_enc", EncryptedJSON)
    url: Mapped[str] = mapped_column("url_enc", EncryptedText)
    origin: Mapped[str]
    callback_key: Mapped[str]
    secret_enc: Mapped[bytes] = mapped_column(BYTEA)
    previous_secret_enc: Mapped[bytes | None] = mapped_column(BYTEA)
    previous_secret_until: Mapped[datetime | None]
    cursor_at: Mapped[datetime]
    cursor_id: Mapped[uuid.UUID]
    verified_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(server_default="active")
    ended_at: Mapped[datetime | None]
    end_reason: Mapped[str | None]
    last_delivery_at: Mapped[datetime | None]
    last_error: Mapped[str | None]
    failed_since: Mapped[datetime | None]
    # When the delivery job first could not read or judge this row (#735):
    # held (nothing fanned out or sent) while set, ended ``faulted`` after
    # event_subscriptions.UNREADABLE_GRACE, cleared when it reads again.
    unreadable_since: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    refreshed_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class EventCallbackRequest(Base):
    """A webhook receiver an agent asked for that is not on the allowlist
    (#781, decision 159): one row per (token, origin), recorded when
    ``events/subscribe`` is refused, so a person can allow it with one click
    instead of typing the origin. ``status`` is ``pending`` or ``dismissed``;
    an allowed request is deleted (the allowlist and the audit log are its
    record). A row nobody asked for again in 30 days lapses."""

    __tablename__ = "event_callback_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    token_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_tokens.id", ondelete="CASCADE"))
    # An exact https origin as the allowlist compares it: ASCII, no path.
    origin: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="pending")
    asks: Mapped[int] = mapped_column(server_default=text("1"))
    first_asked_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    last_asked_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    # Exactly one of the two (CHECK, migration 0070): an admin webhook's
    # delivery or an MCP event subscription's (#721).
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("webhook_subscriptions.id")
    )
    event_subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("event_subscriptions.id")
    )
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id"))
    status: Mapped[str] = mapped_column(server_default="pending")
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    last_attempt_at: Mapped[datetime | None]
    response_status: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    # When the delivery first could not be built because a stored value did
    # not decrypt under a key that matches the database (#757): retried, and
    # passed (``failed``) only after event_subscriptions.UNREADABLE_GRACE and
    # MAX_ATTEMPTS tries. Cleared when it reads again; kept on a passed row.
    unreadable_since: Mapped[datetime | None]
    # When it was passed that way (#757): set on exactly the rows the skip
    # path failed, with its audit row; a replay that queues it again clears it.
    skipped_at: Mapped[datetime | None]
    # A delivery queued before its subscription's filters could be applied
    # (the event's payload did not decrypt at fan-out, #757; an admin
    # webhook's too since #1014): the delivery applies them once the event
    # reads.
    match_pending: Mapped[bool] = mapped_column(server_default=text("false"))


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    # The order rows were written in (migration 0083): ``at`` is the writing
    # transaction's start, shared by every row it writes, and ``id`` is
    # random. NULL on rows from before 0083. Order by ``audit.latest_first``.
    seq: Mapped[int | None] = mapped_column(
        BigInteger, server_default=text("nextval('audit_log_seq')")
    )
    actor_token_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    action: Mapped[str]
    entity_type: Mapped[str]
    entity_id: Mapped[uuid.UUID | None]
    # Narrative payloads are encrypted (#137): they carry names/descriptions.
    before_after: Mapped[dict[str, Any] | None] = mapped_column("before_after_enc", EncryptedJSON)
    # read/write mark call rows (one per HTTP request / MCP tool call, with
    # detail); change marks per-entity before/after rows (issue #122).
    kind: Mapped[str] = mapped_column(server_default="change")
    request_id: Mapped[uuid.UUID | None]
    detail: Mapped[dict[str, Any] | None] = mapped_column("detail_enc", EncryptedJSON)
    # Plaintext skeleton id lifted out of before_after.after (#137): the
    # register's category-provenance badge filters on it (a JSONB path over
    # ciphertext can't). Populated at write time by audit.record().
    replacement_id: Mapped[uuid.UUID | None]
    # On new MCP call rows: extra fields observed in the returned result (#525).
    # Legacy rows without channel recorded only the include request (#437).
    disclosed: Mapped[list[str] | None] = mapped_column(ARRAY(TEXT))
    channel: Mapped[str | None]
    actor_kind: Mapped[str | None]
    integration_id: Mapped[uuid.UUID | None]
    outcome: Mapped[str | None]
    data_types: Mapped[list[str] | None] = mapped_column(ARRAY(TEXT))
    account_ids: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(UUIDType))
    # Integration call rows (#613): the fields the call asked to withhold, and
    # the payee/description/amount fields its answer returned with real values.
    # Plain so the audit view can filter on them; see privacy.audit_record.
    privacy_requested: Mapped[list[str] | None] = mapped_column(ARRAY(TEXT))
    identifiable: Mapped[list[str] | None] = mapped_column(ARRAY(TEXT))


class AuditReceipt(Base):
    """Append-only completion evidence; the original call remains unchanged."""

    __tablename__ = "audit_receipts"
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("audit_log.id", ondelete="CASCADE"), primary_key=True
    )
    at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    state: Mapped[str]  # returned | interrupted; not proof of downstream receipt


class Connection(Base):
    __tablename__ = "connections"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    # The bank-feed provider (feed/providers, #688); CHECKed to the known ones.
    provider: Mapped[str] = mapped_column(server_default="simplefin")
    # The connection's credential, Fernet-encrypted (0084, #688): SimpleFIN's
    # access URL or a Plaid Item's access token. Decrypted only by the
    # connection's provider, at the moment of a call.
    credential_enc: Mapped[bytes | None] = mapped_column(BYTEA)
    # The column's name until 0084, kept as an ORM alias so SimpleFIN code and
    # tests that name the access URL keep working; it is the same attribute.
    access_url_enc = synonym("credential_enc")
    status: Mapped[str] = mapped_column(server_default="active")
    last_fetch_at: Mapped[datetime | None]
    # Historical backfill (issue #126): raw_fetches doesn't store request
    # params, so "how far back have we asked" is unrecoverable — track it here.
    # backfill_cursor is the oldest start-date fetched so far (NULL until the
    # first backfill run); backfill_complete latches once history is exhausted.
    backfill_cursor: Mapped[date | None]
    backfill_complete: Mapped[bool] = mapped_column(server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class PlaidItem(Base):
    """One Plaid Item, the Plaid side of a connection with ``provider =
    'plaid'`` (#688 slice 1b, migration 0084). Kept when the link is removed
    (``removed_at``), so Purser's count of the Items it created stays true:
    on a Trial plan a removed Item still counts."""

    __tablename__ = "plaid_items"

    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("connections.id"), primary_key=True)
    item_id: Mapped[str]
    institution_id: Mapped[str | None]
    institution_name: Mapped[str | None]
    environment: Mapped[str]
    products: Mapped[list[str]] = mapped_column(ARRAY(TEXT))
    billed_products: Mapped[list[str] | None] = mapped_column(ARRAY(TEXT))
    # The accounts Purser last knew for the Item: account_id, name, mask,
    # type, subtype, currency, balance_date (ISO). The duplicate-login check
    # compares them.
    accounts: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    consent_expires_at: Mapped[datetime | None]
    linked_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    removed_at: Mapped[datetime | None]


class PlaidLinkSession(Base):
    """A Plaid Hosted Link session Purser started (#688 slice 1b): a new link
    or a repair, and how it ended. The link token and the hosted URL are
    bearer values, held encrypted only while the session waits (CHECK)."""

    __tablename__ = "plaid_link_sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    purpose: Mapped[str]
    connection_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("connections.id"))
    environment: Mapped[str]
    state: Mapped[str] = mapped_column(server_default="waiting")
    link_token: Mapped[str | None] = mapped_column("link_token_enc", EncryptedText)
    hosted_url: Mapped[str | None] = mapped_column("hosted_url_enc", EncryptedText)
    expires_at: Mapped[datetime]
    institution_id: Mapped[str | None]
    institution_name: Mapped[str | None]
    accounts: Mapped[int | None]
    outcome: Mapped[str | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("api_tokens.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    finished_at: Mapped[datetime | None]


class IgnoredFeedAccount(Base):
    """A feed account an admin chose not to track (#560, decision 112): the
    same account delivered through a second bank login, or one that does not
    belong in the ledger. It stays unmapped and is no longer reported as
    waiting to be mapped. Mapping it removes the row."""

    __tablename__ = "ignored_feed_accounts"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), primary_key=True
    )
    external_id: Mapped[str] = mapped_column(primary_key=True)
    ignored_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class RawFetch(Base):
    """APPEND-ONLY (trigger-enforced). Never UPDATE or DELETE through this
    model — there is deliberately no code path that mutates it.

    ``payload_enc`` is Fernet over the canonical plaintext and
    ``content_hash`` is SHA-256 over that same plaintext, so idempotency is
    independent of the key. The plaintext of an uploaded file (QIF, CSV or a
    lot CSV) is the file verbatim (#127, decision 53). Everything else is
    JSON with sorted keys: a SimpleFIN answer, the bundle of one Plaid sync's
    calls, what the reader took from a Quicken file, the request of a lot,
    award or position-event capture. ``source`` discriminates; only a bank
    feed's rows have a ``connection_id`` (CHECK-enforced both ways). Read a
    feed row's account set via ``envelope.load``, which dispatches on
    ``source`` (#688); any other row via ``crypto.decrypt``.
    """

    __tablename__ = "raw_fetches"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    connection_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("connections.id"))
    fetched_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    content_hash: Mapped[str]
    payload_enc: Mapped[bytes] = mapped_column(BYTEA)
    source: Mapped[str] = mapped_column(server_default=text("'simplefin'"))
    # Verification carries bank account evidence, outside the import stream.
    bank_link_check: Mapped[bool] = mapped_column(server_default=text("false"))


class EncryptionCanary(Base):
    """Single row (id is CHECKed true) binding PURSER_ENCRYPTION_KEY to this
    database: startup decrypts the sentinel and fails closed on a mismatch.
    ``key_acknowledged_at`` records the wizard's "I recorded my key" step."""

    __tablename__ = "encryption_canary"

    id: Mapped[bool] = mapped_column(primary_key=True, server_default=text("true"))
    sentinel_enc: Mapped[bytes] = mapped_column(BYTEA)
    key_fingerprint: Mapped[str]
    key_acknowledged_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class SetupCode(Base):
    """The one-time code first-run setup needs (#657, decision 157). At most
    one row (id is CHECKed true), present only while no user exists: ``purser
    serve`` creates it at start and prints the code to its log, and the
    transaction that creates the first user deletes it. The code is
    Fernet-encrypted rather than hashed so that every start, and every API
    replica, prints the same code until setup is done."""

    __tablename__ = "setup_code"

    id: Mapped[bool] = mapped_column(primary_key=True, server_default=text("true"))
    code: Mapped[str] = mapped_column("code_enc", EncryptedText)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class CertificateAuthority(Base):
    """Purser's own certificate authority (#1332, decision 361). At most one
    row (id is CHECKed true), created by the first ``purser serve``
    (``purser.tls.ensure_authority``) and never changed: native clients pin
    it, so a new one would mean pairing every device again. The certificate
    is public; the private key is Fernet-encrypted like every other secret.
    The HTTPS port's server certificate is signed from it in memory by each
    serving process and never stored."""

    __tablename__ = "certificate_authority"

    id: Mapped[bool] = mapped_column(primary_key=True, server_default=text("true"))
    certificate: Mapped[str] = mapped_column(TEXT)
    private_key: Mapped[str] = mapped_column("private_key_enc", EncryptedText)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class PasswordReset(Base):
    """An outstanding one-time password reset code (#785, decision 164): at
    most one per user. An administrator issues it from Settings, Users (for a
    new user or a reset, decision 423), or ``purser reset-password`` on the
    host; the person redeems it with a password of their choice at ``POST
    /auth/password/reset``, which deletes the row. Only a SHA-256 digest of
    the normalized code is kept: the code is shown once, when it is issued,
    and never read back."""

    __tablename__ = "password_resets"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    code_hash: Mapped[str]
    issued_via: Mapped[str]  # admin | host
    expires_at: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class EncryptionKeys(Base):
    """Wrapped data-encryption keys (#137, decision 36). One row per purpose
    (``blind_index`` / ``content_hash``); ``key_enc`` is a random 32-byte DEK
    Fernet-wrapped by PURSER_ENCRYPTION_KEY. Loaded lazily + cached by
    ``purser.crypto._load_dek``; rotation re-wraps the two rows in place, so
    every blind index and content hash stays byte-identical."""

    __tablename__ = "encryption_keys"

    purpose: Mapped[str] = mapped_column(primary_key=True)
    key_enc: Mapped[bytes] = mapped_column(BYTEA)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class LoanTerms(Base):
    __tablename__ = "loan_terms"

    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str]
    original_amount: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    started_on: Mapped[date]
    first_payment_on: Mapped[date]
    term_months: Mapped[int]
    payment_frequency: Mapped[str]
    interest_method: Mapped[str]
    required_payment: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    interest_only_until: Mapped[date | None]
    balloon_on: Mapped[date | None]
    interest_category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL")
    )
    adjustable: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class LoanRate(Base):
    __tablename__ = "loan_rates"
    __table_args__ = (UniqueConstraint("account_id", "effective_on"),)

    # Encryption-key rotation rewrites a ciphertext under a single row id.
    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("loan_terms.account_id", ondelete="CASCADE")
    )
    effective_on: Mapped[date]
    annual_rate: Mapped[Decimal] = mapped_column(Numeric(7, 4))
    payment: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    note: Mapped[str | None] = mapped_column("note_enc", EncryptedText)


class Schedule(Base):
    __tablename__ = "schedules"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    # The schedule's label (#534): derived, never entered — the memo, else the
    # payee, else (a transfer) the counterparty account's name. It is what the
    # rule writes as its instances' description.
    name: Mapped[str] = mapped_column("name_enc", EncryptedText)
    # Free-text note (#534), encrypted like every narrative field.
    memo: Mapped[str | None] = mapped_column("memo_enc", EncryptedText)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    payee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payees.id"))
    category_path: Mapped[str | None] = mapped_column(LtreeType)
    # Transfer schedules (#232, decision 56): the other real account. Set
    # -> instances are two-leg expected transfers; NULL -> flat instances
    # against category_path. CHECK-enforced: never both.
    counterparty_account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    rrule: Mapped[str]
    # The RRULE anchor (#231, decision 55): every expansion counts from it, so
    # anchor-sensitive rules (no BYMONTHDAY/BYDAY) are stable across
    # materializations and never drift to the row's creation time.
    dtstart: Mapped[date]
    amount_type: Mapped[str]
    amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    estimate_basis: Mapped[str | None]
    # How many payments ``rolling_avg`` reads; NULL under every other basis.
    estimate_window: Mapped[int | None] = mapped_column(SmallInteger)
    # Statement-cycle sizing of a card payment (#674, decision 136), used when
    # the counterparty card has a closing day: how much is paid
    # (statement_balance | cycle_to_date | minimum_due | fixed |
    # current_balance) and how
    # payments after the next are estimated (statement_average |
    # same_cycle_last_year | last_statement | fixed | none, the average over
    # ``later_window`` statements). Both NULL = the estimate basis sizes every payment.
    payment_amount: Mapped[str | None]
    later_estimate: Mapped[str | None]
    later_window: Mapped[int | None] = mapped_column(SmallInteger)
    # fixed | estimated (#512, decision 108): whether the rule's dates are the
    # dates or only approximate when an occurrence lands.
    date_type: Mapped[str] = mapped_column(server_default="fixed")
    currency: Mapped[str] = mapped_column(server_default="USD")
    # Cache: the earliest live expected instance's date (an overdue one
    # counts — it is still due), else the next rrule occurrence. Refreshed by
    # materialization and by every instance edit (#231).
    next_due: Mapped[date | None]
    # Whether the occurrence enters the pending ledger when due (decision 250).
    autopost_policy: Mapped[str] = mapped_column(server_default="auto_post")
    timing_varies: Mapped[bool] = mapped_column(server_default=text("false"))
    # How far a bank row may differ from an occurrence whose amount is an
    # estimate for the match to be certain (#705, decisions 142 and 186):
    # exact (the same amount), within (the amount or the percent of the
    # scheduled amount) or any; the date within match_days. Whether a certain
    # match settles on its own is the household's auto_match. CHECK-enforced:
    # within needs a tolerance, the others carry none.
    amount_match: Mapped[str] = mapped_column(server_default="exact")
    within_amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    within_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    match_days: Mapped[int] = mapped_column(SmallInteger, server_default="3")
    # The bank-text rule (#1186, #1622, decision 224): automatic (the payee),
    # or the bank's texts named by the person: equals (one text) | contains
    # (a list, any of them), each {"text", "anywhere"} and the list encrypted
    # like every narrative field. A bank row that fails a set rule is no
    # candidate for the schedule's occurrences. CHECK-enforced: the list is
    # NULL exactly when the mode is automatic.
    payee_match: Mapped[str] = mapped_column(server_default="automatic")
    payee_match_texts: Mapped[list[dict[str, Any]] | None] = mapped_column(
        "payee_match_texts_enc", EncryptedJSON
    )
    source: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="active")
    ended_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    # What a settled occurrence's bank row is split into (#1079, decision
    # 189), and where a differing bank amount goes: line | category |
    # uncategorized (a new split schedule's, decision 492) | ask;
    # ``difference_account_id`` is the line's target (line; NULL = the
    # largest line in the row's direction) or the category (category).
    on_difference: Mapped[str] = mapped_column(server_default="line")
    difference_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL")
    )

    payee: Mapped["Payee | None"] = relationship()
    lines: Mapped[list["ScheduleLine"]] = relationship(
        order_by="ScheduleLine.position", cascade="all, delete-orphan", passive_deletes=True
    )
    # Put on each transaction the schedule plans (#1728).
    tags: Mapped[list["Tag"]] = relationship(secondary=schedule_tags, passive_deletes=True)


class ScheduleLine(Base):
    """One split line of a schedule (#1079, decision 189): a category or
    another real account (``account_id``; NULL once that account was
    deleted), its amount in the flat form's sign, and a memo, encrypted like
    every narrative field."""

    __tablename__ = "schedule_lines"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    schedule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("schedules.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(SmallInteger)
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL")
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    memo: Mapped[str | None] = mapped_column("memo_enc", EncryptedText)
    takes_difference: Mapped[bool] = mapped_column(server_default=text("false"))
    from_loan_terms: Mapped[bool] = mapped_column(server_default=text("false"))

    account: Mapped["Account | None"] = relationship()
    # Put on the split line written from this one (#1728).
    tags: Mapped[list["Tag"]] = relationship(secondary=schedule_line_tags, passive_deletes=True)

    @property
    def tag_ids(self) -> tuple[uuid.UUID, ...]:
        return tuple(tag.id for tag in self.tags)


class Suggestion(Base):
    """A thing Purser thinks the user should do (#233, DESIGN decision 57):
    a typed draft of the target object plus the state the target must not
    carry — evidence, confidence, a stable fingerprint, snooze, a scoped
    rejection, and what accepting produced. One row per fingerprint, ever:
    re-detection upserts the open row; a rejected row is durable suppression.
    ``draft``/``evidence``/``decision_note`` are encrypted (narrative layer,
    #137); the skeleton (kind, status, fingerprint, ids) stays plaintext."""

    __tablename__ = "suggestions"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    kind: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="open")
    fingerprint: Mapped[str]
    source: Mapped[str]
    detector: Mapped[str | None]
    detector_version: Mapped[int | None]
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    subject_account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    subject_payee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payees.id"))
    subject_schedule_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("schedules.id", ondelete="CASCADE")
    )
    subject_schedule: Mapped[Schedule | None] = relationship()
    counterparty_account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    draft: Mapped[dict[str, Any]] = mapped_column("draft_enc", EncryptedJSON)
    evidence: Mapped[dict[str, Any] | None] = mapped_column("evidence_enc", EncryptedJSON)
    snooze_until: Mapped[date_type | None]
    seen_count: Mapped[int] = mapped_column(server_default="1")
    last_seen_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    decided_at: Mapped[datetime | None]
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    decision_note: Mapped[str | None] = mapped_column("decision_note_enc", EncryptedText)
    reject_scope: Mapped[str | None]
    result_entity_type: Mapped[str | None]
    result_entity_id: Mapped[uuid.UUID | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class Payee(Base):
    __tablename__ = "payees"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    name: Mapped[str] = mapped_column("name_enc", EncryptedText)
    # Blind index over normalize_payee(name) (#137): a non-unique plaintext
    # index that replaces the old normalized_name column, so payee identity
    # (resolve_payee, register payee filter, schedule detection) resolves by
    # equality without decrypting. Callers compute crypto.blind_index(
    # core.normalize_payee(name)).
    name_bidx: Mapped[str]
    # Payee ALIASING (#174, decision 46): a retroactive `rename` rule points
    # this payee at the friendly one. Reads resolve through the chain and
    # payee_memory reads the whole alias group, so consolidation reaches
    # memory retroactively — where re-pointing
    # transactions.payee_id could not, migration 0005 having made that column
    # immutable on posted rows. Reversible: clear it.
    merged_into_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payees.id"))

    display_name: Mapped[str | None] = mapped_column("display_name_enc", EncryptedText)
    display_name_bidx: Mapped[str | None]
    alias_target: Mapped["Payee | None"] = relationship(remote_side=[id])

    @property
    def label(self) -> str:
        """The display correction shared by the group, or this payee's own name."""
        survivor = self.alias_target if self.merged_into_id is not None else self
        return (survivor.display_name if survivor is not None else None) or self.name


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    stable_id: Mapped[uuid.UUID] = mapped_column(server_default=FetchedValue())
    is_reversal: Mapped[bool] = mapped_column(server_default=text("false"))
    # A released expected continues on its clone. The rejected match and
    # its original supersession still describe the earlier settlement.
    reopened_from_id: Mapped[uuid.UUID | None]
    date: Mapped[date]
    payee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payees.id"))
    description: Mapped[str | None] = mapped_column("description_enc", EncryptedText)
    status: Mapped[str] = mapped_column(server_default="pending")
    origin: Mapped[str]
    content_hash: Mapped[str | None]
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("schedules.id"))
    # Terms captured when an occurrence enters the ledger. Includes bank
    # text and template memos, so the entire document is encrypted.
    entry_terms: Mapped[dict[str, Any] | None] = mapped_column("entry_terms_enc", EncryptedJSON)
    # Schedule instances (#231, decision 55): ``occurrence_date`` is the rule
    # slot the instance fills — materialization is idempotent on
    # (schedule_id, occurrence_date), so editing ``date`` ("landed two days
    # early") never re-materializes a duplicate. A user skip (void) keeps the
    # slot; a rule-edit/pause resync releases it (sets NULL) so the slot can
    # come back. ``schedule_pinned_at`` marks a token-bearing edit: pinned
    # instances are never amount-refreshed or voided by rule changes.
    occurrence_date: Mapped[date_type | None]
    schedule_pinned_at: Mapped[datetime | None]
    change_note: Mapped[str | None] = mapped_column("change_note_enc", EncryptedText)
    source_fetch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("raw_fetches.id"))
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"))
    reverses_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    # The ledger day a hand entry was first entered (migration 0083, #824
    # round 4): set only on the copy an undone match leaves of one, so the
    # late rule keeps the entry's age while ``created_at`` stays the copy's
    # real creation time (the search text cache scans new rows by it).
    entered_on: Mapped[date_type | None]
    # "Remind me tomorrow" on a late expected row (migration 0106, #1188,
    # decision 231): the ledger day Needs attention lists it again. Read by
    # the Late bills and Unmatched entries types only; the row's date, the
    # forecast and matching never see it.
    remind_on: Mapped[date_type | None]
    # A split transaction's marker (#590, decision 118): its OWN account, the
    # real leg that keeps the bank's amount. Set on every split (QIF-imported
    # or user-made, migration 0057 backfilled the former) and on a split's
    # reversal; a split is never a transfer, whatever its postings look like.
    split_account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    split_line_date: Mapped[date_type | None]

    postings: Mapped[list["Posting"]] = relationship(back_populates="transaction")
    payee: Mapped[Payee | None] = relationship()


class TransactionMemo(Base):
    """A person's or an agent's memo on a register row (#1487, decision 413,
    migration 0142): keyed by the row's public identity (``stable_id``,
    shared by its revisions), so it follows corrections, a pending row's
    posted successor and conversions. An annotation outside the posted guard:
    setting it writes no correction. Removing it deletes the row; who and
    when are on the audit row."""

    __tablename__ = "transaction_memos"

    stable_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    memo: Mapped[str] = mapped_column("memo_enc", EncryptedText)
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class Tag(Base):
    """One of a person's tags (#1728, decision 510, migration 0167), unique by
    name without regard to case. ``color`` is one of ``purser.tags.COLORS``."""

    __tablename__ = "tags"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    name: Mapped[str]
    color: Mapped[str]
    description: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class TransactionTag(Base):
    """A tag on a register row (#1728), keyed by the row's public identity as
    its memo is. ``carried`` names the schedule that put it on its planned
    payment, and the matches, transfers and pending rows that brought it from
    another row; empty when it was put on this one."""

    __tablename__ = "transaction_tags"

    stable_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    tag_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )
    carried: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUIDType), server_default=text("'{}'"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class TransactionTagOff(Base):
    """A tag a person or an agent took off a transaction (#1728): nothing but
    a person or an agent puts it back. ``from_line``: off a split line, and the
    transaction had it nowhere else. ``carried`` names the matches, transfers
    and pending rows that brought this from another row, as a tag's does."""

    __tablename__ = "transaction_tags_off"

    stable_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    tag_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )
    from_line: Mapped[bool] = mapped_column(server_default=text("false"))
    carried: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUIDType), server_default=text("'{}'"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class PostingTag(Base):
    """A tag on one line of a split (#1728), beside the line's posting and
    outside the posted guard."""

    __tablename__ = "posting_tags"

    posting_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("postings.id", ondelete="CASCADE"), primary_key=True
    )
    tag_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )


class ClearedMark(Base):
    """A person's, an agent's or a reconcile's "cleared" on one side of a
    register row (#1455, decisions 392, 393 and 457, migration 0141): keyed by
    the row's public identity (``stable_id``, kept through corrections) and
    the side's account. ``marked_on`` is the ledger day it was marked, the
    date the mark shows. Bank evidence wins over it when it reads
    (``purser.clearing``); unmarking deletes the row."""

    __tablename__ = "cleared_marks"

    stable_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    marked_on: Mapped[date_type]


class CategoryChoice(Base):
    """The category a person or an agent chose for a register row (#1611,
    migration 0158): keyed by the row's public identity (``stable_id``, kept
    through corrections), outside the posted guard, so confirming the category
    a posted row has writes no correction. It counts only while ``category_id``
    is the row's current category (``hand_entries.current_choice``)."""

    __tablename__ = "category_choices"

    stable_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    category_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    # The writing transaction's start, as its audit row's ``at``.
    chosen_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class TransactionVoid(Base):
    """A void of a pending or posted row (#637, decision 174, migration
    0082): ``original_id`` is the row taken out of the books, ``head_id`` the
    zero row its correction wrote (None for a voided pending, whose status
    turned void). Live while ``restored_at`` is None — ``purser.voids`` holds
    THE predicate every pool reads. A guarded purge NULLs the row ids and
    keeps ``account_id`` and ``content_hash``, so a replay re-applies it."""

    __tablename__ = "transaction_voids"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    original_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"))
    head_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"))
    # The bank line's first row: where the voided row's correction chain
    # starts (the import row pools of bank rows read). None after a purge.
    bank_row_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"))
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    content_hash: Mapped[str | None]
    prior_status: Mapped[str]  # pending | posted
    note: Mapped[str | None] = mapped_column("note_enc", EncryptedText)
    # What the void took out of the starting balance's stored posted and
    # pending-inclusive sums, and what its restore put back (decision 123;
    # ``starting_balance.counted_for_line`` reads them). None for nothing.
    starting_given_posted: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    starting_given_pending: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    starting_taken_posted: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    starting_taken_pending: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    restored_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    restored_at: Mapped[datetime | None]
    # A pending's void closed because the bank posted the charge under the
    # voided pending's identity: the posted row (it counts; restored_at is
    # when, restored_by None).
    posted_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"))


class Merge(Base):
    """A merge (#1042, decision 185, migration 0089): a set of split entries
    — ``[Account]`` lines of splits, each a leg on ``account_id`` — settled
    by a set of that account's bank rows with an equal total
    (``kind = feed_rows``), or entries a person kept as they are because the
    feed will not send their row (``kind = kept``, no rows, no ledger
    change). A settled entry's leg and each row's category leg sit on
    ``equity.split_clearing``, so the destination's postings are the bank's
    rows on the bank's dates (``purser.merges``). Live while ``unmerged_at``
    is None; an unmerge keeps the record."""

    __tablename__ = "merges"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    kind: Mapped[str]  # feed_rows | kept
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    # Settled at import on its own (an exact, unique one-to-one match).
    automatic: Mapped[bool] = mapped_column(server_default=text("false"))
    # Written by migration 0089 from a split line's backing rows (decision 180).
    converted: Mapped[bool] = mapped_column(server_default=text("false"))
    suggestion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("suggestions.id", ondelete="SET NULL")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("api_tokens.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    unmerged_at: Mapped[datetime | None]
    unmerged_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("api_tokens.id", ondelete="SET NULL")
    )
    unmerge_reason: Mapped[str | None]

    entries: Mapped[list["MergeEntry"]] = relationship(
        back_populates="merge", order_by="MergeEntry.position"
    )
    rows: Mapped[list["MergeRow"]] = relationship(
        back_populates="merge", order_by="MergeRow.position"
    )


class HistoricalEdit(Base):
    """A retry receipt and the inverse operations for a reviewed edit. ``id``
    is the caller's retry key, the one id Purser does not make itself."""

    __tablename__ = "historical_edits"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    anchor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="SET NULL")
    )
    preview_token: Mapped[str]
    result: Mapped[dict[str, Any]] = mapped_column("result_enc", EncryptedJSON)


class HistoricalEditFragment(Base):
    """A voided fragment restores with its whole edit."""

    __tablename__ = "historical_edit_fragments"

    void_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transaction_voids.id", ondelete="CASCADE"), primary_key=True
    )
    edit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("historical_edits.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED")
    )


class MergeEntry(Base):
    """One split entry a merge settles or keeps: the split's correction root
    (the identity a re-split keeps), the leg it books on the merge's account,
    and the line's memo, by which a settled leg on ``equity.split_clearing``
    is shown again as its ``[Account]`` line. ``starting_posted`` /
    ``starting_pending`` are what the merge took out of the account's
    starting balance's stored sums (decision 174's move), put back by an
    unmerge."""

    __tablename__ = "merge_entries"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    merge_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("merges.id", ondelete="CASCADE"))
    split_root: Mapped[uuid.UUID] = mapped_column(ForeignKey("transactions.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(SmallInteger)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    memo: Mapped[str | None] = mapped_column("memo_enc", EncryptedText)
    starting_posted: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    starting_pending: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))

    merge: Mapped[Merge] = relationship(back_populates="entries")


class MergeRow(Base):
    """One bank row a merge's entries are settled by: its correction root
    (a pending's posted successor takes its place), its bank identity (a
    purge and replay re-merge by it), its leg on the account, and the
    category it had, which an unmerge gives back."""

    __tablename__ = "merge_rows"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    merge_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("merges.id", ondelete="CASCADE"))
    row_root: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="SET NULL")
    )
    position: Mapped[int] = mapped_column(SmallInteger)
    bank_key: Mapped[str]
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    prior_category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL")
    )

    merge: Mapped[Merge] = relationship(back_populates="rows")


class Posting(Base):
    __tablename__ = "postings"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("transactions.id"))
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    currency: Mapped[str] = mapped_column(server_default="USD")
    memo: Mapped[str | None] = mapped_column("memo_enc", EncryptedText)
    takes_difference: Mapped[bool] = mapped_column(server_default=text("false"))

    transaction: Mapped[Transaction] = relationship(back_populates="postings")
    account: Mapped["Account"] = relationship()
    # A split line's tags (#1728); other postings have none.
    tag_links: Mapped[list[PostingTag]] = relationship(
        cascade="all, delete-orphan", passive_deletes=True
    )


class HoldingsSnapshot(Base):
    __tablename__ = "holdings_snapshots"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    as_of: Mapped[date]
    symbol: Mapped[str]
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    cost_basis: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    market_value: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    lot_id: Mapped[uuid.UUID | None]  # v2 hedge; always NULL in v1
    raw_fetch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("raw_fetches.id"))
    # Manually tracked holdings (#390, decision 88): ``feed`` rows come from
    # the bank feed; ``manual`` rows are the projection of a position's events and
    # prices (purser.holdings.projection), one per (account, date, position),
    # carrying the close they used and its date. An account's rows are one
    # source at a time (accounts.holdings_source).
    source: Mapped[str] = mapped_column(server_default="feed")
    position_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("positions.id"))
    price: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    price_as_of: Mapped[date | None]
    # Manual rows: a trade's cash not yet on the account that day, included
    # in market_value (decision 104, migration 0043); NULL when none.
    in_transit: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))


class Position(Base):
    """One symbol held in one brokerage account (#390, decision 88). On a
    hand-tracked account its share count is the history of its
    ``position_events``; on an account whose holdings come from the feed the
    feed's rows are the count, and the position, opened by the first lot
    capture of the symbol, carries its lots (``purser.holdings.held``). At
    most one OPEN position per (account, symbol) (partial unique index).
    ``opened_on`` is the earliest event date (a reversal never moves it
    later; the price job reads the held span from the effective events);
    ``closed_at`` is set only while the position holds nothing."""

    __tablename__ = "positions"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    symbol: Mapped[str]
    name: Mapped[str | None]
    opened_on: Mapped[date]
    closed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class PositionEvent(Base):
    """APPEND-ONLY (trigger-enforced): a correction is a reversal row
    (``reverses_id``), never an edit. ``quantity`` is absolute for
    ``set_quantity`` and the delta for ``buy``/``sell``. ``created_at`` is
    ``clock_timestamp()``, so events recorded in one transaction keep their
    order; the timeline orders by ``(occurred_on, created_at, id)``."""

    __tablename__ = "position_events"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    position_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("positions.id"))
    occurred_on: Mapped[date]
    kind: Mapped[str]  # set_quantity | buy | sell | vest | transfer_out | split
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    price: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    fees: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    cost_basis: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    reverses_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("position_events.id"))
    replaces_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("position_events.id"))
    origin: Mapped[str]  # manual | agent | import
    note: Mapped[str | None] = mapped_column("note_enc", EncryptedText)
    source_note: Mapped[str | None] = mapped_column("source_note_enc", EncryptedText)
    actor_token_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))
    # A trade's cash (#390 phase 1b, decision 103): where a sale's proceeds go
    # (cash | none) and where a buy's money came from (cash | none), when it
    # settles, and the cash row itself — posted by Purser against
    # equity.securities, or a feed row linked to the trade. On a reversal row,
    # the row that undid that cash.
    proceeds_to: Mapped[str | None]
    funded_from: Mapped[str | None]
    settle_on: Mapped[date | None]
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"))
    # A vest (#393, decision 107): the gross units that vested and those
    # withheld for tax; ``quantity`` is the net shares delivered, ``price`` the
    # fair market value per share. NULL on every other kind (CHECK).
    gross_quantity: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    withheld_quantity: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    # A split (#624, decision 127): every share becomes numerator/denominator
    # shares at the start of ``occurred_on``; quantity 0, nothing else.
    split_numerator: Mapped[int | None]
    split_denominator: Mapped[int | None]
    # A sell that is a split's cash in lieu of a fractional share names it.
    in_lieu_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("position_events.id"))
    # A buy that is the purchase of a lot the position already holds (#639,
    # decision 167): that lot, adopted from a capture. Set at insert; a
    # reversal releases it (and carries none, CHECK).
    links_lot_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("lots.id"))
    # Not a column (``__allow_unmapped__``): for a linked buy, the day its lot
    # starts counting in the capture; filled by
    # ``holdings.projection.position_events`` (decision 167).
    __allow_unmapped__ = True
    link_absorbed_by: date | None = None


class HoldingsCapture(Base):
    """One applied observation of a broker's lots or awards (#393, decision
    107), or one committed batch of position events (decision 368).
    APPEND-ONLY (trigger). ``request_hash`` (keyed) is the exact
    request: a retry of it is a no-op. ``content_hash`` (keyed) is its
    economic content without the as-of, captured-at and source note: a later
    capture with the same content is a repeat observation (``repeat_of``),
    recorded for freshness and changing nothing else. ``symbols`` are the
    symbols a lots capture covered."""

    __tablename__ = "holdings_captures"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    kind: Mapped[str]  # lots | awards | events
    as_of: Mapped[date]
    captured_at: Mapped[datetime]
    completeness: Mapped[str]  # complete | partial
    symbols: Mapped[list[str]] = mapped_column(ARRAY(TEXT))
    request_hash: Mapped[str]
    content_hash: Mapped[str]
    plan_hash: Mapped[str]
    repeat_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("holdings_captures.id"))
    raw_fetch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_fetches.id"))
    source_note: Mapped[str | None] = mapped_column("source_note_enc", EncryptedText)
    result: Mapped[dict[str, Any]] = mapped_column("result_enc", EncryptedJSON)
    origin: Mapped[str]
    actor_token_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))


class Lot(Base):
    """A tax lot of one position (#393, decision 107): opened by exactly one
    event (a buy with a lot, a vest) or adopted from one capture. It counts
    from ``effective_on`` (an adopted lot from the END of its capture's
    as-of day). ``quantity`` is the lot at that moment; its remaining
    quantity is that less its live dispositions. Basis is per-share and
    total, or unknown (both NULL). Identity is immutable (trigger)."""

    __tablename__ = "lots"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    position_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("positions.id"))
    acquired_on: Mapped[date]
    effective_on: Mapped[date]
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    basis_per_share: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    cost_basis: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    basis_source: Mapped[str | None]
    acquisition: Mapped[str]
    # The label shown (plan_enc) and the capture identity (plan_bidx, set
    # once) are apart since 0126: a name the person sets changes the label
    # only (decision 337), and plan_set_by_person keeps captures off it.
    plan: Mapped[str | None] = mapped_column("plan_enc", EncryptedText)
    plan_bidx: Mapped[str | None]
    plan_set_by_person: Mapped[bool] = mapped_column(server_default=text("false"))
    external_ref: Mapped[str | None] = mapped_column("external_ref_enc", EncryptedText)
    external_ref_bidx: Mapped[str | None]
    ordinal: Mapped[int]
    opened_by_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("position_events.id"))
    capture_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("holdings_captures.id"))
    origin: Mapped[str]
    actor_token_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    note: Mapped[str | None] = mapped_column("note_enc", EncryptedText)
    voided_at: Mapped[datetime | None]
    void_note: Mapped[str | None] = mapped_column("void_note_enc", EncryptedText)
    voided_by_token_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))


class LotDisposition(Base):
    """Shares of one lot (``lot_id``) or of the unallocated remainder
    (``lot_id`` NULL) leaving with one ``sell`` / ``transfer_out`` event, or
    a closed lot a broker's capture reported (``capture_id``, decision 366;
    ``lot_id`` NULL when Purser never held that lot).
    APPEND-ONLY (trigger): a reversed event's dispositions stay and count for
    nothing; a broker's closed lot may be voided, once."""

    __tablename__ = "lot_dispositions"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    # A sale's or transfer out's event, or (0130, decision 366) the capture
    # that recorded a broker's closed lot: exactly one.
    event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("position_events.id"))
    capture_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("holdings_captures.id"))
    position_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("positions.id"))
    lot_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("lots.id"))
    # A closed lot's own: its acquisition day (a lot Purser never held has
    # none to read it from), which of identical sales it is, the broker's
    # disallowed loss (shown, never applied), and its void.
    acquired_on: Mapped[date | None]
    occurrence: Mapped[int | None]
    wash_sale_adjustment: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    voided_at: Mapped[datetime | None]
    disposed_on: Mapped[date]
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    cost_basis: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    proceeds: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    realized_gain: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    term: Mapped[str | None]
    method: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))


class Award(Base):
    """An equity grant (#393, decision 107): its facts and, in
    ``award_vests``, its vest schedule. Never read by anything that values
    holdings or net worth: units are not owned until they vest."""

    __tablename__ = "awards"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    symbol: Mapped[str]
    grant_ref: Mapped[str] = mapped_column("grant_ref_enc", EncryptedText)
    grant_ref_bidx: Mapped[str]
    granted_on: Mapped[date]
    plan: Mapped[str | None] = mapped_column("plan_enc", EncryptedText)
    # The person (or their agent) named it (decision 337, migration 0126).
    plan_set_by_person: Mapped[bool] = mapped_column(server_default=text("false"))
    granted_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    cancelled_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10), server_default=text("0"))
    reported_vested_quantity: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    reported_as_of: Mapped[date | None]
    origin: Mapped[str]
    actor_token_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    note: Mapped[str | None] = mapped_column("note_enc", EncryptedText)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class AwardVest(Base):
    """One vest of an award: ``scheduled`` (``quantity`` units), ``vested``
    (linked to the lot holding its net shares, and to the vest event when
    Purser recorded one) or ``forfeited``."""

    __tablename__ = "award_vests"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    award_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("awards.id"))
    vest_date: Mapped[date]
    ordinal: Mapped[int] = mapped_column(server_default=text("1"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    status: Mapped[str]
    vest_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("position_events.id"))
    lot_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("lots.id"))
    vested_gross: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    vested_withheld: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    vested_net: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    vested_fmv: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class SecurityPrice(Base):
    """A daily close for one symbol from one source (#390, decision 89):
    ``manual`` (recorded by a person or an agent) or a provider. Feed-implied
    prices are computed on read and never stored."""

    __tablename__ = "security_prices"

    symbol: Mapped[str] = mapped_column(primary_key=True)
    price_date: Mapped[date] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(primary_key=True)
    close: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    # A provider's day-over-day total return (#1344, decision 345): its
    # adjusted close over its adjusted close on the previous row of the same
    # answer. NULL on manual closes and an answer's first row.
    total_return_factor: Mapped[Decimal | None] = mapped_column(Numeric(30, 20))
    fetched_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class PriceAnswered(Base):
    """The date ranges a provider has answered for good for one symbol
    (#390, decision 89): closes, or a definitive "nothing" (an empty answer
    or a not-found for dates at least 3 days old). They are the coverage
    ``core.fetch_windows`` subtracts from what the positions need, so a range
    the provider has nothing for (before a listing, a weekend after a
    sell-out, an unknown ticker) is asked for once, and a gap between two
    answered ranges is still asked for. Read and widened through SQL
    (``prices._answered`` / ``_record_answered``)."""

    __tablename__ = "price_answered"

    symbol: Mapped[str] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(primary_key=True)
    answered: Mapped[Any] = mapped_column(DATEMULTIRANGE)
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class SecuritySetting(Base):
    """Per-symbol price settings (#686, decision 139): the symbol's ticker
    as each provider spells it (``aliases``, provider name -> ticker), and
    ``price_by_hand``: the symbol is never sent to a provider. ``kind``
    (#1211, decision 239): ``security`` or ``crypto``; a crypto symbol is
    priced only by the crypto provider, a security never by it."""

    __tablename__ = "security_settings"

    symbol: Mapped[str] = mapped_column(primary_key=True)
    price_by_hand: Mapped[bool] = mapped_column(server_default=text("false"))
    kind: Mapped[str] = mapped_column(server_default=text("'security'"))
    aliases: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class SecurityMix(Base):
    """A security's asset mix (#1345, decision 348): its share of each asset
    class in percent, the eight summing to exactly 100 (CHECKed). Keyed by
    ``investments.allocation.mix_key``: ASCII whitespace stripped, then a
    ticker upper-cased, otherwise the text as sent, so a plan fund with no
    ticker can be classified. ``origin``: ``manual`` (a person) or ``agent``. No
    row: the holding is Unclassified."""

    __tablename__ = "security_mixes"

    symbol: Mapped[str] = mapped_column(primary_key=True)
    us_stocks: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    international_stocks: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    bonds: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    cash: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    real_estate: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    commodities: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    crypto: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    other: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    origin: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class TargetMix(Base):
    """The person's target asset mix for a scope (#1347, decision 373): all
    investment accounts (both keys null), an account group
    (``investment_group``) or one investment account (``account_id``), at
    most one per scope. The classes are ``SecurityMix``'s, in percent,
    summing to exactly 100 (CHECKed). ``origin``: ``manual`` or ``agent``."""

    __tablename__ = "target_mixes"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE")
    )
    investment_group: Mapped[str | None]
    us_stocks: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    international_stocks: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    bonds: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    cash: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    real_estate: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    commodities: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    crypto: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    other: Mapped[Decimal] = mapped_column(Numeric(7, 4), server_default=text("0"))
    origin: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class ClearingOpen(Base):
    """A side of a live register row, on an account with a bank feed, whose
    clearing is not settled (#1432, migration 0149): the only sides the
    not-cleared set is read from. Triggers put a side in when anything its
    clearing is read from changes, and give it a new ``version``;
    ``purser.clearing_open.settle`` takes the settled ones out."""

    __tablename__ = "clearing_open"

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(BigInteger, server_default=FetchedValue())


class NetWorthDaily(Base):
    __tablename__ = "net_worth_daily"

    as_of: Mapped[date] = mapped_column(primary_key=True)
    currency: Mapped[str] = mapped_column(primary_key=True, server_default="USD")
    assets: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    liabilities: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    net_worth: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    computed_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class AccountRunningBalance(Base):
    """Derived running balance per (real account, chain-head pending|posted
    transaction) — decision 37. Rebuildable at any time from postings; never
    authoritative. ``date``/``created_at`` are ordering-key copies for
    join-free register and as-of lookups."""

    __tablename__ = "account_running_balances"

    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    date: Mapped[date]
    created_at: Mapped[datetime]
    currency: Mapped[str] = mapped_column(server_default="USD")
    delta: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    balance: Mapped[Decimal] = mapped_column(Numeric(20, 4))


class BalanceWatermark(Base):
    """Singleton dirty-watermark (decision 38): ``running_dirty_from`` is
    consumed synchronously at commit (before_commit hook), the networth
    cursor asynchronously by ``networth.consume_watermark``. The row's
    UPDATE lock is the recompute mutex."""

    __tablename__ = "balance_watermark"

    id: Mapped[bool] = mapped_column(primary_key=True, server_default=text("true"))
    running_dirty_from: Mapped[date | None]
    networth_dirty_from: Mapped[date | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class Match(Base):
    __tablename__ = "matches"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    expected_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("transactions.id"))
    posted_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("transactions.id"))
    score: Mapped[float]
    variance: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    state: Mapped[str]
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    # When the match was confirmed or rejected (#705); NULL while proposed and
    # on rows decided before migration 0066.
    decided_at: Mapped[datetime | None]
    # The schedule amount match that settled it (exact | within | any,
    # decisions 142 and 186); NULL
    # for the matcher's certain tier and for a person's confirm.
    auto_rule: Mapped[str | None]
    # Why the matcher proposed instead of confirming (estimate | ambiguous |
    # payee | difference | price_changed), or returned: a person sent the
    # pair back to review.
    review_reason: Mapped[str | None]
    # A pending transfer stays pending when its grouped bank match is released.
    # Set on the proposal so it can expire if the receiver leaves that path.
    restore_expected_status: Mapped[str | None]
    # The category a person or an agent named for this match's difference
    # (decision 493); NULL leaves it to the schedule's rule. Kept so the
    # posted row takes it when the match carries on from its pending.
    difference_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL")
    )


class Event(Base):
    __tablename__ = "events"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    type: Mapped[str]
    entity_type: Mapped[str | None]
    entity_id: Mapped[uuid.UUID | None]
    # Encrypted (#137): event payloads carry account paths / descriptions.
    payload: Mapped[dict[str, Any]] = mapped_column("payload_enc", EncryptedJSON)
    # Plaintext structural idempotency id lifted out of payload (#137): the
    # once-only emit guards (transfer pair_key, forecast shortfall key) filter
    # on it, since a JSONB path over ciphertext can't. NULL for events without
    # a dedup identity. Populated at emit time.
    dedup_key: Mapped[str | None]
    transaction_refs: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    name: Mapped[str]
    type: Mapped[str]
    is_virtual: Mapped[bool] = mapped_column(server_default=text("false"))
    path: Mapped[str] = mapped_column(LtreeType)
    # One-line, classifier-oriented description (categories; DESIGN §3.2).
    description: Mapped[str | None]
    currency: Mapped[str] = mapped_column(server_default="USD")
    external_id: Mapped[str | None]
    connection_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("connections.id"))
    # Feed sync-from (issue #154, decision 40): the importer skips feed rows
    # dated strictly before it — manual < boundary <= feed (DESIGN §7.1).
    # NULL = unscoped. Real accounts only (CHECK, migration 0018).
    feed_start: Mapped[date | None]
    # Last reliable account-list observation for this mapping. It stays
    # available during an interruption even when the audit trail is pruned.
    bank_link_evidence: Mapped[dict[str, Any] | None] = mapped_column(
        "bank_link_evidence_enc", EncryptedJSON
    )
    # Feed sign inversion (issue #170, decision 43): the importer negates
    # this account's feed transaction amounts AFTER content-hashing — row
    # identity stays the bytes the bank sent, so flipping the flag never
    # re-imports history. Real accounts only (CHECK, migration 0019).
    feed_invert: Mapped[bool] = mapped_column(server_default=text("false"))
    # Drift-basis pin (issue #307, decision 83): posted_only | pending_inclusive
    # overrides the basis the sync history selects (decision 64); NULL =
    # learned. Real accounts only (CHECK, migration 0033).
    drift_basis_override: Mapped[str | None]
    # Where a brokerage account's holdings come from (#390, decision 88):
    # ``feed`` (SimpleFIN snapshots) or ``manual`` (positions projected into
    # snapshots). Exclusive per account; brokerage only (CHECK, migration
    # 0036); admin-set like the other feed configuration.
    holdings_source: Mapped[str] = mapped_column(server_default="feed")
    # When holdings_source last changed; NULL until it first does. A feed
    # fetch taken before the switch back to the feed is inside the manual
    # period (the importer skips its holdings); the first taken after it ends
    # the period (projection.end_manual_period), and manual_period_open says
    # one still waits to be ended (set by the switch to manual).
    holdings_source_changed_at: Mapped[datetime | None]
    manual_period_open: Mapped[bool] = mapped_column(server_default=text("false"))
    # The feed balance of a manually tracked brokerage account is its CASH
    # (#390 phase 1b, decision 103): an admin opt-in that puts the account in
    # the post-sync drift check, comparing that balance with its postings.
    # Only on brokerage + holdings_source='manual' (CHECK, migration 0043).
    feed_balance_is_cash: Mapped[bool] = mapped_column(server_default=text("false"))
    # After each sync, post a visible system adjustment against
    # equity.securities so a feed-holdings brokerage account's postings plus
    # holdings equal the balance its broker reported in the same fetch (#591,
    # decision 119). On for feed-holdings brokerage accounts by default
    # (create_account, migration 0058), and only there (CHECK).
    balance_true_up: Mapped[bool] = mapped_column(server_default=text("false"))
    # What kind of investment account a brokerage account is, the group it
    # sits under and its tax type (#1343, decision 336, migration 0126): set
    # on every brokerage account and on nothing else (CHECK). Display and
    # scoping only: nothing that values holdings or net worth reads them.
    investment_kind: Mapped[str | None]
    investment_group: Mapped[str | None]
    tax_treatment: Mapped[str | None]
    # What this account's feed's cost_basis is when it is neither shares x
    # purchase price nor the purchase price (#1325, decision 339): ``total``
    # (SimpleFIN's convention), ``per_share`` or ``ignore`` (stored NULL). Brokerage only (CHECK,
    # migration 0125); admin-set like the other feed configuration.
    feed_cost_basis: Mapped[str] = mapped_column(server_default="total")
    # How a sell recorded in Purser that names no lots draws on them when
    # every share is in a lot that day (#1346, decision 370, migration 0131):
    # fifo (the default), lifo or hifo. Only a brokerage account takes
    # another than fifo (CHECK); an account whose holdings come from the
    # feed records no sale, so nothing reads it there.
    lot_method: Mapped[str] = mapped_column(server_default="fifo")
    min_balance: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    credit_limit: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    # The day of the month a credit card's statement closes, 1..31 (a day
    # past the month's end is its last day): card payments are sized from
    # the balance on that day (#674, decision 136). Credit cards only.
    statement_close_day: Mapped[int | None] = mapped_column(SmallInteger)
    # None follows the account's feed default. Zero is an explicit Never.
    transfer_alert_days: Mapped[int | None] = mapped_column(SmallInteger)
    # Lifecycle timestamps (real accounts only; CHECK + trigger enforce the
    # invariants — DESIGN §3.4). hidden_at hides an account from the default
    # /accounts listing; closed_at makes it read-only (no new postings).
    hidden_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]
    # A favorite of the household's (#1580, decision 428; migration 0145):
    # listed first in its group. Display only, real accounts only (CHECK).
    favorite_at: Mapped[datetime | None]
    # A loan secured by a hand-valued asset (a mortgage on a house, a car
    # loan; #567): the asset's equity is its value plus the loans pointing at
    # it (ledger sign). Loans only, pointing at a property account (service).
    secured_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class AccountReconciliation(Base):
    """One reconcile: "the statement said X on D" (#268, decision 215). A plain
    record, never re-checked: the same date may be reconciled again, each
    time posting the difference that remains.

    ``target_balance`` and ``adjustment`` are in ledger sign; the adjustment is
    what Purser posted to reach the target (0 = the ledger already matched, and
    then there is no adjustment transaction — DB CHECK)."""

    __tablename__ = "account_reconciliations"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    as_of: Mapped[date]
    basis: Mapped[str] = mapped_column(server_default="posted")  # posted | pending_inclusive
    target_balance: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    adjustment: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    adjustment_tx_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"))
    # A person's or an agent's acceptance of the adjustment (#694, decision
    # 141, migration 0065): until then, and while the adjustment's live head
    # still books to expenses.reconciliation_adjustments, it needs review.
    adjustment_accepted_at: Mapped[datetime | None]
    adjustment_accepted_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class AssetDetails(Base):
    """What a hand-valued asset is (#567): one row per property account.
    ``kind`` is a label and an icon, nothing more; ``description`` (an
    address, a VIN, a note) is narrative and encrypted."""

    __tablename__ = "asset_details"

    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(server_default="other")
    acquired_on: Mapped[date | None]
    description: Mapped[str | None] = mapped_column("description_enc", EncryptedText)
    # How old the asset's value may get before the daily check calls it stale
    # (#568); NULL = never.
    revalue_after_days: Mapped[int | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class AssetValueChange(Base):
    """A change in a hand-valued asset's value recorded through the value-change
    path (#566, decision 113), with the caller's optional ``reference``: a
    repeated reference on the account answers with the first change and posts
    nothing. The change itself is the transaction (asset vs equity.revaluation);
    this row only carries the reference. Targets (reconcile) are recorded in
    account_reconciliations instead."""

    __tablename__ = "asset_value_changes"
    __table_args__ = (UniqueConstraint("account_id", "reference"),)

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    reference: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class ShareMovement(Base):
    """APPEND-ONLY (trigger-enforced): one share movement a provider states
    (#688 slice 2, migration 0087): Plaid's investment transactions. Not a
    ``position_events`` row: those belong to accounts whose holdings are
    entered in Purser (decision 88). A cancellation is a new row, recorded as
    Plaid states it (decision 193): the quantity Plaid states (0 when none)
    and ``cancels_ref``, the Plaid id of the row it cancels, which a reader
    finds by its identity on the same account. ``quantity`` is signed
    (a buy positive, a sale negative); ``amount`` is the provider's cash
    amount in the account's ledger sign, as stated (fees separate);
    ``security_ref`` the provider's security id, an external id."""

    __tablename__ = "share_movements"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    kind: Mapped[str]
    occurred_on: Mapped[date]
    occurred_at: Mapped[datetime | None]
    posted_on: Mapped[date]
    symbol: Mapped[str]
    security_ref: Mapped[str | None]
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    price: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    fees: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    currency: Mapped[str | None]
    provider_type: Mapped[str | None]
    provider_subtype: Mapped[str | None]
    # The identity of its cash row (``transactions.content_hash`` of the row
    # Plaid's id gives), so the link is read, never stored as a pointer that
    # a purge would cut: a cash row that lands later, or is purged and
    # replayed, is still found.
    cash_identity: Mapped[str]
    cancels_ref: Mapped[str | None]
    source: Mapped[str]
    identity_hash: Mapped[str]
    raw_fetch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_fetches.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))


class BrokerageTrueUp(Base):
    """One balance true-up of a feed-holdings brokerage account (#591,
    decision 119): the system adjustment ``transaction_id`` (account vs
    equity.securities) made from fetch ``raw_fetch_id``, which reported
    ``reported`` with holdings worth ``holdings_value``. UNIQUE per (account,
    fetch): one fetch never adjusts an account twice. The register labels the
    row from this table."""

    __tablename__ = "brokerage_true_ups"
    __table_args__ = (UniqueConstraint("account_id", "raw_fetch_id"),)

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    raw_fetch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_fetches.id"))
    balance_date: Mapped[date]
    reported: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    holdings_value: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class AiCategoryAsk(Base):
    """One answer the AI provider gave about one transaction's category
    (#776, decision 161). The automatic categorization pass reads it two
    ways: a row already asked with the current ``provider`` and ``model`` is
    not sent again (dry runs aside), and the ``counted`` rows of a ledger day
    are that day's count against ``ai_daily_limit``. ``trigger`` is ``auto``
    (the pass, always counted) or ``request`` (a person or an agent asked
    about chosen rows; counted when an API token asked, #876). ``dry_run``:
    a dry run, whose answer was not applied (``outcome`` is what it would
    have been). ``outcome``: ``applied``, ``unchanged`` (the answer was the
    category the row already had), ``below_confidence``, ``no_answer``
    (unparseable or outside the offered list), ``transfer`` (no ledger change),
    or ``refused`` (e.g. the row or the category changed meanwhile). A provider
    failure writes no row. ``suggested_path`` records the model's answer.
    No payee,
    description or amount is stored here."""

    __tablename__ = "ai_category_asks"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE")
    )
    asked_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    ledger_day: Mapped[date]
    provider: Mapped[str]
    model: Mapped[str]
    trigger: Mapped[str]
    outcome: Mapped[str]
    suggested_path: Mapped[str | None]
    confidence: Mapped[float | None]
    counted: Mapped[bool] = mapped_column(server_default=text("false"))
    dry_run: Mapped[bool] = mapped_column(server_default=text("false"))


class AccountStartingBalance(Base):
    """An account's starting balance from the bank (#585, decision 123): the
    system entry ``transaction_id`` (account vs equity.opening_balances; None
    while the amount is zero and nothing was ever posted) and what it is
    derived from. ``reported`` is the bank's figure in fetch ``raw_fetch_id``;
    ``posted_before``/``pending_before`` are the account's two ledger sums at
    that moment; ``horizon`` is the earliest row the account then held. The
    entry is ``reported`` less the sum on ``basis`` less every row that has
    since arrived dated before the horizon (``amount``, ledger sign)."""

    __tablename__ = "account_starting_balances"

    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="SET NULL")
    )
    raw_fetch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_fetches.id"))
    balance_date: Mapped[date | None]
    reported: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    posted_before: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    pending_before: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    basis: Mapped[str]  # posted_only | pending_inclusive
    horizon: Mapped[date]
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class AppSetting(Base):
    """Admin-editable runtime configuration override (one row per key).

    Env vars are the bootstrap defaults; a row here overrides them. Exactly
    one of value / value_enc is set (DB CHECK): non-secret values are plain
    JSONB, secret values are Fernet over their JSON encoding. Registry of
    valid keys lives in purser/appsettings.py.
    """

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(primary_key=True)
    # none_as_null: secret rows need SQL NULL here (the CHECK demands exactly
    # one of value/value_enc); an explicit JSON null override is written via
    # the sqlalchemy.JSON.NULL sentinel instead.
    value: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
    value_enc: Mapped[bytes | None] = mapped_column(BYTEA)
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))


class Rule(Base):
    """A deterministic instruction that runs on new transactions (#174,
    DESIGN decision 46).

    The predicate columns mirror ``purser.core.rules.Predicate``; the service
    layer decrypts ``match_text`` and hands the pure core a frozen Predicate.
    Which action columns may be set is enforced by ``rules_action_shape`` in
    migration 0020 — one shape per ``type``.

    ``state='draft'`` never executes: ``rules.load_active()`` is the only
    loader and filters ``state='active'``, which is what makes the
    propose/commit gate structural rather than a convention.
    """

    __tablename__ = "rules"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    type: Mapped[str]  # categorize | rename | transfer_link
    state: Mapped[str] = mapped_column(server_default="draft")
    priority: Mapped[int] = mapped_column(server_default=text("100"))  # lower runs first

    # -- predicate (every column optional; AND of whatever is set) ----------
    account_ids: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(UUIDType))
    match_field: Mapped[str | None]
    match_mode: Mapped[str | None]
    match_text: Mapped[str | None] = mapped_column("match_text_enc", EncryptedText)
    amount_exact: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    amount_min: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    amount_max: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    direction: Mapped[str | None]  # debit | credit, on the post-feed_invert sign
    effective_from: Mapped[date | None]

    # -- action (exactly one shape per type) --------------------------------
    # categorize: may name a VIRTUAL account (an ordinary category) or a REAL
    # one, which is the [account] transfer sugar (decision 46, clarification 2).
    category_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    # rename: a name, tags (``rule_tags``, #1728) or both.
    payee_name: Mapped[str | None] = mapped_column("payee_name_enc", EncryptedText)
    tags: Mapped[list["Tag"]] = relationship(secondary=rule_tags, passive_deletes=True)
    pair_account_a: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    pair_account_b: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    # transfer_link only (migration 0029, decision 66): how many days apart the
    # pair's two legs may post; NULL is the household transfer window (195).
    # rules_window_shape keeps it NULL on other types and within 0..14.
    window_days: Mapped[int | None]
    # transfer_link only (migration 0030, decision 67): the declared pair links
    # only rows where either leg's payee is in this payee's ALIAS GROUP
    # (rules.alias_group, resolved when the rule loads), so a rename that
    # aliases the payee keeps the rule in scope. NULL is the whole pair.
    # rules_payee_scope_shape keeps it NULL on other types.
    payee_scope_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payees.id"))

    note: Mapped[str | None] = mapped_column("note_enc", EncryptedText)
    applied_count: Mapped[int] = mapped_column(server_default=text("0"))
    last_applied_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class InstanceStatement(Base):
    """A card statement balance recorded against a card-payment instance
    (#351, DESIGN §6, decision 80): the figure as printed (owed, positive),
    its closing date when known, and who recorded it. A side table: it
    annotates the instance, whose amount moves through the ordinary transfer
    edit. Deleted with its transaction (FK
    cascade) and by ``reset_instance``; copied onto a clone when the feed
    re-opens the instance (``matching.release_settlement``)."""

    __tablename__ = "instance_statements"

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    statement_balance: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    statement_date: Mapped[date | None]
    # The statement's minimum payment, when recorded (#674): a schedule whose
    # payment_amount is minimum_due pays it.
    minimum_due: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    source: Mapped[str]  # human | agent (the recording token's kind)
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    recorded_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class InstanceCertainty(Base):
    """What is estimated about one schedule occurrence and why (#512, DESIGN
    §6, decision 108). The ``original_*`` columns are the estimate the slot
    first materialized with, written once and never updated; the
    ``amount_*`` / ``date_*`` columns are the state set on THIS occurrence
    (NULL = the rule's), which counts only while the instance still carries
    ``*_value``. Copied onto a clone by ``matching.release_settlement``;
    ``reset_instance`` clears the per-dimension states, never the original."""

    __tablename__ = "instance_certainty"

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    schedule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("schedules.id"))
    occurrence_date: Mapped[date]
    history: Mapped[list[dict[str, Any]] | None] = mapped_column("history_enc", EncryptedJSON)
    amount_overridden: Mapped[bool | None]
    original_amount: Mapped[Decimal] = mapped_column(Numeric(20, 4))
    original_date: Mapped[date]
    original_amount_basis: Mapped[str]
    original_date_basis: Mapped[str]  # fixed | estimated
    original_window: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    original_backfilled: Mapped[bool] = mapped_column(server_default=text("false"))
    original_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    amount_state: Mapped[str | None]  # estimated | confirmed
    amount_value: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    amount_source: Mapped[str | None]
    amount_as_of: Mapped[date | None]
    amount_note: Mapped[str | None] = mapped_column("amount_note_enc", EncryptedText)
    amount_set_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    amount_set_at: Mapped[datetime | None]
    date_state: Mapped[str | None]
    date_value: Mapped[date | None]
    date_source: Mapped[str | None]
    date_as_of: Mapped[date | None]
    date_note: Mapped[str | None] = mapped_column("date_note_enc", EncryptedText)
    date_set_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    date_set_at: Mapped[datetime | None]


class SlotCertainty(Base):
    """Evidence on a rule slot that has no instance yet (#518, DESIGN §6,
    decision 109): the per-dimension columns of ``InstanceCertainty`` keyed
    by ``(schedule_id, occurrence_date)``. ``amount_value`` is the projected
    leg the evidence was given against, never a value the forecast uses.
    When the slot materializes the evidence moves onto the instance
    (``materialized_at`` set); a released instance writes it back."""

    __tablename__ = "slot_certainty"
    __table_args__ = (UniqueConstraint("schedule_id", "occurrence_date"),)

    # A surrogate key keeps encrypted-column rotation on its established keyset
    # path. The schedule/date pair remains the unique public occurrence identity.
    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )

    schedule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("schedules.id", ondelete="CASCADE"))
    occurrence_date: Mapped[date]
    original: Mapped[dict[str, Any]] = mapped_column(JSONB)
    history: Mapped[list[dict[str, Any]] | None] = mapped_column("history_enc", EncryptedJSON)
    materialized_into: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="SET NULL")
    )
    materialized_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    amount_state: Mapped[str | None]  # estimated | confirmed
    amount_value: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    amount_source: Mapped[str | None]
    amount_as_of: Mapped[date | None]
    amount_note: Mapped[str | None] = mapped_column("amount_note_enc", EncryptedText)
    amount_set_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    amount_set_at: Mapped[datetime | None]
    date_state: Mapped[str | None]
    date_value: Mapped[date | None]
    date_source: Mapped[str | None]
    date_as_of: Mapped[date | None]
    date_note: Mapped[str | None] = mapped_column("date_note_enc", EncryptedText)
    date_set_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    date_set_at: Mapped[datetime | None]


class Budget(Base):
    """A tracking budget (#706, DESIGN §3.8, decision 143): a named set of
    targets on categories, measured against the ledger. It never assigns
    money, holds a balance or writes to the ledger. At most one is active
    (partial unique index); an archived one is never active (CHECK)."""

    __tablename__ = "budgets"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    name: Mapped[str]
    notes: Mapped[str | None] = mapped_column("notes_enc", EncryptedText)
    # The first day of a month: monthly lines have no budget before it.
    starts_on: Mapped[date]
    is_active: Mapped[bool] = mapped_column(server_default=text("false"))
    archived_at: Mapped[datetime | None]
    copied_from_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("budgets.id", ondelete="SET NULL")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class BudgetLine(Base):
    """One effective-dated version of a budget's target on a category.

    The version in effect for a month is the latest dated on or before it; a
    yearly version is dated January 1. ``amount`` None ends the line from
    ``effective_from``; ``month_amounts`` (monthly versions only) holds twelve
    per-calendar-month amounts, January first, a None element falling back to
    ``amount``."""

    __tablename__ = "budget_lines"
    __table_args__ = (UniqueConstraint("budget_id", "account_id", "effective_from"),)

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    budget_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("budgets.id", ondelete="CASCADE"))
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"))
    effective_from: Mapped[date]
    period: Mapped[str]  # monthly | yearly
    amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    month_amounts: Mapped[list[Decimal | None] | None] = mapped_column(ARRAY(Numeric(20, 4)))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class AgentRequest(Base):
    __tablename__ = "agent_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    mode: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="queued")
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    queued_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    anchors: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    view: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # Read ciphertext per field so an unreadable entry does not fail a whole queue read.
    anchor_context_enc: Mapped[bytes] = mapped_column(BYTEA)
    prompt_enc: Mapped[bytes] = mapped_column(BYTEA)
    prompt_version: Mapped[str]
    claimed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    claimed_at: Mapped[datetime | None]
    lease_until: Mapped[datetime | None]
    answered_at: Mapped[datetime | None]
    outcome: Mapped[str | None]
    seen_at: Mapped[datetime | None]
    seen_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class AgentRequestClaim(Base):
    __tablename__ = "agent_request_claims"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_requests.id", ondelete="CASCADE")
    )
    token_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_tokens.id"))
    claimed_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    ended_at: Mapped[datetime | None]
    ended_by: Mapped[str | None]


class AgentRequestEntry(Base):
    __tablename__ = "agent_request_entries"
    __table_args__ = (UniqueConstraint("request_id", "seq"),)

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_requests.id", ondelete="CASCADE")
    )
    seq: Mapped[int]
    at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    kind: Mapped[str]
    author_user: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    author_token: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id"))
    body_enc: Mapped[bytes] = mapped_column(BYTEA)
    refs: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))
    changes_enc: Mapped[bytes | None] = mapped_column(BYTEA)
    suggested_change_enc: Mapped[bytes | None] = mapped_column(BYTEA)
    mode: Mapped[str | None]
    outcome: Mapped[str | None]
