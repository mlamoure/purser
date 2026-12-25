"""Identity services: users, API tokens, sessions."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import Column, ColumnElement, Row, and_, delete, func, literal, or_, select, update
from sqlalchemy.orm import Session

from purser import appsettings, audit
from purser.admin import grants, oidc, security
from purser.logging import get_logger
from purser.models import ApiToken, AuditLog, Base, OAuthGrant, SetupCode, User

log = get_logger(__name__)

# Scopes a browser session carries; sessions resolve to token identities so
# there is exactly one audit mechanism (DESIGN §9).
MEMBER_SESSION_SCOPES = [security.SCOPE_READ, security.SCOPE_WRITE]
ADMIN_SESSION_SCOPES = [*MEMBER_SESSION_SCOPES, security.SCOPE_ADMIN]


def session_ttl() -> timedelta:
    """Absolute session lifetime; single source for token expiry AND cookie max-age."""
    return timedelta(days=appsettings.effective().session_ttl_days)


def session_idle() -> timedelta:
    """Sliding inactivity window: a session unused for this long stops authenticating."""
    return timedelta(hours=appsettings.effective().session_idle_hours)


def _last_seen(token: ApiToken) -> datetime:
    return token.last_used_at or token.created_at


class IdentityError(Exception):
    pass


def user_count(session: Session) -> int:
    return session.execute(select(func.count()).select_from(User)).scalar_one()


def create_user(
    session: Session,
    *,
    email: str,
    password: str | None,
    display_name: str | None = None,
    role: str = "member",
    oidc_issuer: str | None = None,
    oidc_subject: str | None = None,
    actor_token_id: uuid.UUID | None,
) -> User:
    user = User(
        email=email,
        display_name=display_name,
        role=role,
        oidc_issuer=oidc_issuer,
        oidc_subject=oidc_subject,
        password_hash=security.hash_password(password) if password else None,
    )
    session.add(user)
    session.flush()
    # First-run setup is over once any user exists (#657, decision 157): the
    # setup code goes with the first one, whether setup created it or SSO
    # provisioning did, so the row is present only while there is no user.
    session.execute(delete(SetupCode))
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="user.create",
        entity_type="user",
        entity_id=user.id,
        after={"email": email, "role": role, "oidc": oidc_subject is not None},
    )
    return user


def create_token(
    session: Session,
    *,
    user: User,
    name: str,
    scopes: list[str],
    expires_at: datetime | None = None,
    kind: str = "api",
    actor_token_id: uuid.UUID | None,
    replaces_token_id: uuid.UUID | None = None,
    grant_id: uuid.UUID | None = None,
) -> tuple[ApiToken, str]:
    """Create an API token; returns (row, raw_token). Raw token is shown once.

    ``kind`` is server-controlled: only the login paths pass 'session'. It is
    deliberately NOT exposed on the create endpoint — ledger origin attribution
    (human vs agent) keys off it. ``grant_id`` names the signed-in device a
    session belongs to (#1330); API tokens never have one.
    """
    retired = sorted(set(scopes) & set(security.RETIRED_SCOPES))
    if retired:
        use = sorted({security.RETIRED_SCOPES[s] for s in retired})
        raise IdentityError(
            f"retired scopes: {retired}; use {' and '.join(repr(u) for u in use)} (#436, #437)"
        )
    unknown = set(scopes) - set(security.ALL_SCOPES)
    if unknown:
        raise IdentityError(f"unknown scopes: {sorted(unknown)}")
    previous = session.get(ApiToken, replaces_token_id) if replaces_token_id else None
    if replaces_token_id and (
        previous is None or previous.kind != "api" or previous.user_id != user.id or kind != "api"
    ):
        raise IdentityError("replacement must name an API token belonging to this user")
    approver = session.get(ApiToken, actor_token_id) if actor_token_id else None
    approved_by = session.get(User, approver.user_id) if approver else None
    authorization = {
        "granted_at": datetime.now(UTC).isoformat(),
        "granted_by_id": str(approved_by.id) if approved_by else None,
        "granted_by": (approved_by.display_name or approved_by.email) if approved_by else None,
        "grant_token_id": str(actor_token_id) if actor_token_id else None,
        "scopes": scopes,
        "replaces_token_id": str(replaces_token_id) if replaces_token_id else None,
    }
    raw, token_hash = security.generate_token()
    token = ApiToken(
        user_id=user.id,
        name=name,
        kind=kind,
        token_hash=token_hash,
        scopes=scopes,
        expires_at=expires_at,
        integration_id=(previous.integration_id if previous else uuid.uuid4())
        if kind == "api"
        else None,
        authorization=authorization if kind == "api" else None,
        grant_id=grant_id,
    )
    session.add(token)
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="token.create",
        entity_type="api_token",
        entity_id=token.id,
        after={
            "name": name,
            "kind": kind,
            "scopes": scopes,
            "user_id": str(user.id),
            "integration_id": str(token.integration_id) if token.integration_id else None,
            "authorization": authorization,
            **({"grant_id": str(grant_id)} if grant_id else {}),
        },
    )
    return token, raw


def manages_user_tokens(actor: ApiToken) -> bool:
    """True when ``actor`` may see every token of its own user (decision 75):
    a session token (a human sign-in) or an admin-scoped token. Any other
    token — an agent's — sees only itself."""
    return actor.kind == "session" or security.is_admin(actor.scopes)


def may_manage_token(session: Session, actor: ApiToken, target: ApiToken) -> bool:
    """Whether ``actor`` may see and revoke ``target`` (decision 75, #355).

    A token always manages itself; an admin-scoped token manages any token; a
    session token manages every token of its own user. An agent token without
    admin scope manages only itself, so a leaked read-only token cannot sign
    the admin out or revoke its sibling agents."""
    if target.id == actor.id or grants.acts_as_admin(session, actor):
        return True
    return actor.kind == "session" and target.user_id == actor.user_id


def revoke_token(session: Session, *, token: ApiToken, actor_token_id: uuid.UUID | None) -> None:
    """Revoke a token (``token.revoke``). A session belonging to a signed-in
    device revokes the device's whole grant too (#1330, ``oauth.grant_revoke``):
    its other tokens and its refresh token end with it, so signing a device out
    is one act wherever it starts."""
    before = {"expires_at": token.expires_at.isoformat() if token.expires_at else None}
    if token.grant_id is not None:
        grant = session.execute(
            select(OAuthGrant).where(OAuthGrant.id == token.grant_id).with_for_update()
        ).scalar_one()
        grants.revoke(session, grant, actor_token_id=actor_token_id, reason="sign_out")
    token.expires_at = datetime.now(UTC)
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="token.revoke",
        entity_type="api_token",
        entity_id=token.id,
        before=before,
        after={"expires_at": token.expires_at.isoformat()},
    )


# How stale ``last_used_at`` may be before a use writes it again (#1434):
# every request wrote the token row and committed it; a minute is nothing
# against the inactivity window (hours) and spares that write on all but one
# request a minute.
TOUCH_EVERY = timedelta(minutes=1)


def authenticate_token(session: Session, raw: str, *, touch: bool = True) -> ApiToken | None:
    """Resolve a raw bearer/session token to a live ApiToken row.

    ``touch=False`` leaves ``last_used_at`` alone: a re-run the server starts
    for a ``/live`` subscriber (#1331) is not the person using Purser, so it
    must not keep an idle session alive. A use writes ``last_used_at`` when
    it is older than ``TOUCH_EVERY``."""
    token = session.execute(
        select(ApiToken).where(ApiToken.token_hash == security.hash_token(raw))
    ).scalar_one_or_none()
    if token is None:
        return None
    now = datetime.now(UTC)
    if not token_is_live(token, now):
        return None
    if touch and (token.last_used_at is None or token.last_used_at <= now - TOUCH_EVERY):
        token.last_used_at = now
    return token


def token_is_live(token: ApiToken, now: datetime) -> bool:
    """The liveness rule every use of a token applies: not past its absolute
    expiry, and a session not idle for longer than the inactivity window
    (sliding: an authenticated request refreshes ``last_used_at`` when it is
    more than ``TOUCH_EVERY`` old). The
    MCP Events delivery job applies it before each delivery too (#740)."""
    if token.expires_at is not None and token.expires_at <= now:
        return False
    return not (token.kind == "session" and _last_seen(token) <= now - session_idle())


def login_with_password(
    session: Session, *, email: str, password: str, device_name: str | None = None
) -> tuple[User, str] | None:
    """Verify credentials and mint a session token (browser cookie value).

    Every call runs exactly one argon2 verification (issue #304): an unknown
    email, or an account with no password, is checked against
    ``security.dummy_password_hash()`` and refused whatever it returns. A
    shortcut there would answer measurably faster than a wrong password and
    tell a caller which emails have accounts."""
    user = find_user_by_email(session, email)
    if user is None or not user.password_hash:
        security.verify_password(security.dummy_password_hash(), password)
        return None
    verified = user.password_hash
    if not security.verify_password(verified, password):
        return None
    # Verified without a lock, so sign-ins to one account never queue behind
    # each other's argon2. Before the session exists, the password must still
    # be the one verified (#870): see ``lock_password_hash``. A sign-in whose
    # password was changed or reset meanwhile is refused like a wrong one.
    locked = lock_password_hash(session, user.id, for_write=False)
    if locked is None or locked.password_hash != verified:
        return None
    return user, _mint_session(session, user, "password", device_name=device_name)


def lock_password_hash(
    session: Session, user_id: uuid.UUID, *, for_write: bool
) -> Row[str | None] | None:
    """Lock a user's row and return its password hash as committed now
    (``None`` for no such user). The lock lasts until the transaction ends.

    Every path that creates a session from a password or writes a password
    hash takes it (#870, decision 164), always before any other row of the
    user's, so the paths cannot deadlock:

    - **Sign-in** (``for_write=False``) takes ``FOR SHARE`` after argon2 has
      verified the password and compares the hash it verified with this one.
      Shared locks do not conflict, so sign-ins never wait for each other.
    - **Change, redemption and issuing a code** (``for_write=True``) each
      write the hash and end the sessions. They take ``FOR NO KEY UPDATE``,
      the lock an ``UPDATE users`` takes anyway, before either; a change
      checks under it that its own session is live and the hash is the one
      it verified.

    The two conflict, so a sign-in either commits its session before a
    change or reset locks the row, and that change's ``end_sessions`` (a
    later statement, so a later snapshot under READ COMMITTED) ends it; or it
    waits, reads the hash the change committed and is refused. A plain
    ``INSERT`` into ``api_tokens`` takes only ``FOR KEY SHARE`` on the user,
    which does not conflict with an update of the hash: that gap is what
    this lock closes. No lock is ever held across an argon2 verification;
    the writers hash the new password before they lock."""
    stmt = select(User.password_hash).where(User.id == user_id)
    # Writers: FOR NO KEY UPDATE (key_share alone). Sign-in: FOR SHARE (read alone).
    return session.execute(stmt.with_for_update(read=not for_write, key_share=for_write)).first()


def record_refused_login(
    session: Session,
    *,
    email: str,
    ip: str | None,
    retry_after: int | None = None,
    limited_by: list[str] | None = None,
) -> None:
    """Audit a refused password sign-in (issue #212, decision 59).

    No principal resolved, so the row is unattributed (it groups under System).
    It carries the email as entered and the client address — never the
    password. ``retry_after`` marks an attempt the throttle refused before any
    password check (``auth.login_throttled``); without it the password was
    checked and wrong, or the account has none (``auth.login_failed``)."""
    after: dict[str, object] = {"email": email, "ip": ip}
    action = "auth.login_failed"
    if retry_after is not None:
        action = "auth.login_throttled"
        after["retry_after"] = retry_after
        after["limited_by"] = limited_by or []
    audit.record(session, actor_token_id=None, action=action, entity_type="user", after=after)


def email_matches(email: str) -> ColumnElement[bool]:
    """``User.email`` equals ``email`` regardless of case (#429, D4). Both
    sides are lowered in the database, so the comparison is the one the
    unique index on ``lower(email)`` enforces."""
    return func.lower(User.email) == func.lower(email)


def find_user_by_email(session: Session, email: str) -> User | None:
    return session.execute(select(User).where(email_matches(email))).scalar_one_or_none()


class OidcLoginError(Exception):
    """The OP authenticated the subject, but Purser refuses the login (#211)."""


LINKED_ELSEWHERE = (
    "this account is linked to a different SSO identity; ask an administrator to unlink it"
)


def login_with_oidc(
    session: Session,
    *,
    issuer: str,
    subject: str,
    email: str,
    email_verified: bool,
    display_name: str | None,
    allow_provision: bool,
    device_name: str | None = None,
) -> tuple[User, str]:
    """Resolve the user for an OIDC identity and mint a session.

    An identity is the pair (issuer, subject): a subject is unique only at
    its provider (#429, D1). ``issuer`` is the validated ``iss`` of a sign-in,
    so it is always the provider this instance is configured with. In order:

    1. The pair is linked: sign in.
    2. A legacy link (NULL issuer, migration 0041) with this subject: the
       sign-in comes from the configured provider, which is the only one that
       could have made it, so it claims the link and records the issuer.
    3. An account with this email, compared regardless of case (D4), when the
       OP asserts ``email_verified`` — an OP that issues tokens carrying
       unverified, subject-chosen emails must not take over a local account:
       - not linked: link it;
       - linked through another provider: relink (a provider migration);
       - linked to another subject of this provider, or a legacy link: refuse
         and audit (D2). Only an administrator's unlink frees it.
    4. Otherwise provision a member, only when the admin enabled
       ``oidc_auto_provision`` (default off) and the email is verified.

    A refusal raises ``OidcLoginError``; it may leave an audit row that the
    caller commits."""
    issuer = oidc.issuer_key(issuer)
    user = session.execute(
        select(User).where(User.oidc_issuer == issuer, User.oidc_subject == subject)
    ).scalar_one_or_none()
    if user is not None:
        return user, _mint_session(session, user, "oidc", device_name=device_name)

    legacy = session.execute(
        select(User).where(User.oidc_issuer.is_(None), User.oidc_subject == subject)
    ).scalar_one_or_none()
    if legacy is not None:
        legacy.oidc_issuer = issuer
        audit.record(
            session,
            actor_token_id=None,
            action="user.oidc_issuer_recorded",
            entity_type="user",
            entity_id=legacy.id,
            before={"oidc_issuer": None},
            after={"oidc_issuer": issuer},
        )
        return legacy, _mint_session(session, legacy, "oidc", device_name=device_name)

    existing = find_user_by_email(session, email)
    if existing is not None:
        if not email_verified:
            raise OidcLoginError(
                "the identity provider did not assert email_verified;"
                " refusing to link this email to an existing account"
            )
        previous = existing.oidc_issuer
        if existing.oidc_subject is not None and previous in (issuer, None):
            audit.record(
                session,
                actor_token_id=None,
                action="user.link_oidc_refused",
                entity_type="user",
                entity_id=existing.id,
                after={"email": email, "issuer": issuer, "linked_issuer": previous},
            )
            raise OidcLoginError(LINKED_ELSEWHERE)
        relink = existing.oidc_subject is not None
        existing.oidc_issuer = issuer
        existing.oidc_subject = subject
        after: dict[str, object] = {"email": email, "issuer": issuer}
        if relink:
            after["previous_issuer"] = previous
        audit.record(
            session,
            actor_token_id=None,
            action="user.link_oidc",
            entity_type="user",
            entity_id=existing.id,
            after=after,
        )
        return existing, _mint_session(session, existing, "oidc", device_name=device_name)

    if not allow_provision:
        raise OidcLoginError(
            "account not provisioned; ask the admin to create your user"
            " or enable OIDC auto-provisioning"
        )
    if not email_verified:
        raise OidcLoginError(
            "the identity provider did not assert email_verified; refusing to auto-provision"
        )
    user = create_user(
        session,
        email=email,
        password=None,
        display_name=display_name,
        oidc_issuer=issuer,
        oidc_subject=subject,
        actor_token_id=None,
    )
    return user, _mint_session(session, user, "oidc", device_name=device_name)


def unlink_oidc(session: Session, *, user: User, actor_token_id: uuid.UUID | None) -> None:
    """Remove a user's SSO link (admin only; #429, D2). The account keeps its
    password, if any; its next SSO sign-in with a verified email links again,
    from whichever provider is configured then."""
    if user.oidc_subject is None:
        raise IdentityError("user has no SSO link")
    before = {"oidc_issuer": user.oidc_issuer}
    user.oidc_issuer = None
    user.oidc_subject = None
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="user.unlink_oidc",
        entity_type="user",
        entity_id=user.id,
        before=before,
        after={"oidc_issuer": None},
    )


def token_reference_columns() -> list[Column[object]]:
    """Every column holding a foreign key to ``api_tokens.id``, from the ORM metadata.

    Derived rather than listed so a table that later gains a token FK is an
    attribution anchor for ``cleanup_sessions`` without anyone remembering to
    add it (#473). ``tests/test_identity.py`` pins this set to the migrated
    database's own foreign keys, so a migration-only FK fails CI.
    """
    columns = [
        fk.parent
        for table in Base.metadata.sorted_tables
        for fk in table.foreign_keys
        if fk.column.table is ApiToken.__table__ and fk.column.name == "id"
    ]
    return sorted(columns, key=lambda c: (c.table.name, c.name))


def cleanup_sessions(session: Session) -> tuple[int, int]:
    """Hygiene for kind='session' rows (DESIGN §9). Returns (deleted, stamped).

    Hard-deletes dead sessions (absolute-expired, revoked, or idle-timed-out)
    that nothing references — sessions whose only trace is their own
    login/logout bookkeeping, which is deleted with them. Dead sessions
    referenced by any foreign key to ``api_tokens`` (transactions.created_by,
    matches.decided_by, app_settings.updated_by, … — see
    ``token_reference_columns``) or by any other audit row are attribution
    anchors: those are stamped expired and retained forever.
    """
    now = datetime.now(UTC)
    dead = and_(
        ApiToken.kind == "session",
        or_(
            ApiToken.expires_at <= now,
            func.coalesce(ApiToken.last_used_at, ApiToken.created_at) <= now - session_idle(),
        ),
    )
    # Bookkeeping = audit rows the session wrote about its own login/logout.
    # Anything else it acted on (a transaction, a token it minted, another
    # token it revoked) makes it an attribution anchor.
    # A sign-out that revoked the session's own device (#1330) is the same
    # bookkeeping as a self-revoke.
    bookkeeping = or_(
        AuditLog.action == "auth.login",
        and_(AuditLog.action == "token.revoke", AuditLog.entity_id == ApiToken.id),
        and_(AuditLog.action == "oauth.grant_revoke", AuditLog.entity_id == ApiToken.grant_id),
    )
    # Every other referencing row anchors the session outright; deleting it
    # would violate that foreign key and roll back the whole pass (#473).
    anchored = or_(
        select(AuditLog.id).where(AuditLog.actor_token_id == ApiToken.id, ~bookkeeping).exists(),
        *(
            select(literal(1)).select_from(col.table).where(col == ApiToken.id).exists()
            for col in token_reference_columns()
            if col is not AuditLog.__table__.c.actor_token_id
        ),
    )
    # The rows are locked as they are chosen (a row a request or a refresh
    # holds is skipped until the next pass), and each statement below checks
    # them again: a native grant's refresh revives its access row in place
    # (#1330), and one landing in between must not be lost.
    doomed = (
        session.execute(
            select(ApiToken.id)
            .where(dead, ~anchored)
            .with_for_update(skip_locked=True, of=ApiToken)
        )
        .scalars()
        .all()
    )
    if doomed:
        still_dead = select(ApiToken.id).where(ApiToken.id.in_(doomed), dead)
        session.execute(delete(AuditLog).where(AuditLog.actor_token_id.in_(still_dead)))
        doomed = (
            session.execute(
                delete(ApiToken)
                .where(ApiToken.id.in_(doomed), dead, ~anchored)
                .returning(ApiToken.id)
            )
            .scalars()
            .all()
        )
    # Retained dead sessions get their death stamped, so a later change to
    # the idle timeout cannot bring them back and listing stays a pure expiry
    # check. Only a native grant's refresh revives its own access row, by
    # design (decision 313).
    unstamped = (
        session.execute(
            select(ApiToken.id).where(
                dead, or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now)
            )
        )
        .scalars()
        .all()
    )
    stamped = 0
    if unstamped:
        stamped = int(
            session.execute(
                update(ApiToken)
                .where(
                    ApiToken.id.in_(unstamped),
                    dead,
                    or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now),
                )
                .values(expires_at=now)
                .execution_options(synchronize_session=False)
            ).rowcount  # type: ignore[attr-defined]
            or 0
        )
    # Signed-in devices that are over and that no token refers to any more
    # (#1330): a browser grant whose session was just deleted, a revoked or
    # expired native grant, an authorization code never exchanged.
    grants_deleted = len(
        session.execute(
            delete(OAuthGrant).where(grants.dead_unreferenced()).returning(OAuthGrant.id)
        ).all()
    )
    if doomed or stamped or grants_deleted:
        after: dict[str, object] = {"deleted": len(doomed), "stamped_expired": stamped}
        if grants_deleted:
            after["grants_deleted"] = grants_deleted
        audit.record(
            session,
            actor_token_id=None,
            action="session.cleanup",
            entity_type="api_token",
            after=after,
        )
    return len(doomed), stamped


def cleanup_sessions_job() -> None:
    """Hourly scheduler job wrapping cleanup_sessions in its own DB session."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as db:
        deleted, stamped = cleanup_sessions(db)
        db.commit()
    if deleted or stamped:
        log.info("session cleanup", deleted=deleted, stamped_expired=stamped)


def _mint_session(
    session: Session, user: User, method: str, *, device_name: str | None = None
) -> str:
    """A browser sign-in: a ``purser-web`` grant for this device (#1330,
    decision 315) and the session that grant owns, the cookie's value.
    ``device_name`` is read from the browser's User-Agent by the route."""
    scopes = list(ADMIN_SESSION_SCOPES if user.role == "admin" else MEMBER_SESSION_SCOPES)
    expires_at = datetime.now(UTC) + session_ttl()
    grant = grants.create_web(
        session, user=user, scopes=scopes, device_name=device_name, expires_at=expires_at
    )
    token, raw = create_token(
        session,
        user=user,
        name=f"session:{method}:{user.email}",
        scopes=scopes,
        expires_at=expires_at,
        kind="session",
        actor_token_id=None,
        grant_id=grant.id,
    )
    audit.record(
        session,
        actor_token_id=token.id,
        action="auth.login",
        entity_type="user",
        entity_id=user.id,
        after={"method": method},
    )
    return raw
