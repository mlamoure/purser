"""Changing and resetting passwords (issues #785, #1556; decisions 164, 423).

Three paths, one rule for the new password (``MIN_LENGTH``, as at first-run
setup), and none of them ever lets anyone but the person know it:

- **Change.** A person signed in to the web app changes their own password,
  with the current one (``change``). Their other sign-ins end; the browser
  they are using gets a fresh session in place of its old one.
- **Reset.** An administrator (Settings, Users) or whoever runs ``purser
  reset-password`` on the host issues a one-time code for a user
  (``issue_reset``); the person enters their email, the code and a new
  password on Purser's reset page (``redeem``). The issuer learns a code, never
  the password. Issuing ends the user's sign-ins and their old password for
  good, so the code is what gets them back in. A code that expired or got lost
  is replaced by issuing another; there is nothing to cancel, since the old
  password is gone either way. Redeeming sets the password, ends every sign-in
  again and spends the code.
- **New user.** ``create_user`` makes the account with no usable password and
  the same kind of code, so whoever adds a person never knows their password.
- API tokens survive every path. They are separate credentials, each listed
  with its own revoke on Settings, Agents & API; a changed or forgotten
  password is no sign that one leaked, and ending them would cut off the
  person's agents. The pages say so.

The code reuses the setup code's pieces (``setup_code.generate`` and
``normalize``: 80 bits of Crockford base32, typed with any case, spaces or
hyphens). Unlike the setup code it is stored as a SHA-256 digest of its
normalized form, compared with ``hmac.compare_digest``: it is shown once, when
it is issued, and nothing ever prints it again. A digest of an 80-bit random
value cannot be reversed, so a copy of the database, even with the key,
yields no usable code.

A user who signs in only through SSO has no password, and none of these paths
gives them one: they refuse, and change nothing. An account set up as
SSO-only is meant to be ended at the identity provider; a Purser password
would be a second way in that outlives it. The first administrator always has
a password (setup requires one), so the host command can always recover the
installation through that account.

No password and no code is ever logged, returned (except the code, once, to
the administrator who issued it) or written to the audit log.
"""

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from purser import audit
from purser.admin import grants, security, service, setup_code
from purser.models import ApiToken, OAuthGrant, PasswordReset, User

# The rule a new password meets, the same as at first-run setup
# (``SetupRequest``).
MIN_LENGTH = 8

# How long a code works. An administrator may hand it over later in the day;
# the host command's person is at the host, so its code lapses sooner.
RESET_TTL = {"admin": timedelta(hours=24), "host": timedelta(hours=1)}

# Compared against when there is no outstanding code for the email entered,
# so a wrong email and a wrong code take the same steps.
_NO_CODE = hashlib.sha256(b"no outstanding reset code").hexdigest()

SSO_ONLY = (
    "{email} signs in only through SSO and has no Purser password, so there is nothing to "
    "reset. Fix the sign-in at the identity provider."
)
OWN_ACCOUNT = "Use Change password (Settings, Your account) for your own account."
HOST_CODE = (
    "A reset of {email} was started on the server Purser runs on (purser reset-password), "
    "so only the server can replace its code: the person uses that code, or whoever runs "
    "Purser runs the command again. The code lapses within an hour."
)
# One answer for every refused code: a wrong email, a wrong, used or expired
# code. Nothing in it says which.
REFUSED = (
    "That email and code do not match, or the code was used, replaced or has expired. "
    "Ask an administrator for a new code, or run purser reset-password on the host."
)
WRONG_CURRENT = "The current password is not right."
SESSION_ENDED = (
    "This sign-in ended while the password was being changed: the password was changed or "
    "reset elsewhere. Sign in again."
)
NO_PASSWORD = "You sign in through SSO and have no Purser password to change."


class PasswordError(Exception):
    """A request this module refuses, with the words to show the person."""


class SessionEnded(PasswordError):
    """A change whose own session ended while its current password was being
    verified: a change, a redemption or an issued code got there first."""


class HostCodeOutstanding(PasswordError):
    """An administrator tried to replace a code the host command issued, which
    is still outstanding: only the host replaces it (#870)."""


class PasswordSuperseded(PasswordError):
    """A change whose verified current password stopped being the account's
    password while it was being verified."""


@dataclass(frozen=True)
class IssuedReset:
    code: str  # as printed: XXXX-XXXX-XXXX-XXXX; shown once, never stored
    expires_at: datetime
    sessions_ended: int


def code_hash(code: str) -> str:
    """The stored form of a code: SHA-256 over its normalized form, so a code
    typed in lower case, with spaces or without hyphens is the same code."""
    return hashlib.sha256(setup_code.normalize(code).encode()).hexdigest()


def end_sessions(session: Session, user_id: uuid.UUID, *, keep: uuid.UUID | None = None) -> int:
    """Sign out every signed-in device of a user (#1330, decision 314), browser
    or native app, except the one whose session is ``keep``. Each device's
    grant is revoked, which expires its tokens (the hourly cleanup removes
    the ones nothing references) and closes its live sockets. A session from
    before grants with no grant is stamped expired the way a revoke does.
    API tokens are not sessions and are untouched. Returns how many ended."""
    now = datetime.now(UTC)
    kept = session.get(ApiToken, keep) if keep is not None else None
    ended = grants.end_for_user(
        session, user_id, keep_grant_id=kept.grant_id if kept is not None else None
    )
    stmt = (
        update(ApiToken)
        .where(
            ApiToken.user_id == user_id,
            ApiToken.kind == "session",
            ApiToken.grant_id.is_(None),
            or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now),
        )
        .values(expires_at=now)
        .execution_options(synchronize_session="fetch")
    )
    if keep is not None:
        stmt = stmt.where(ApiToken.id != keep)
    return ended + int(session.execute(stmt).rowcount or 0)  # type: ignore[attr-defined]


def _new_hash(new_password: str) -> str:
    """The stored form of a new password. Hashed before any row lock is taken
    (``service.lock_password_hash``), so no sign-in waits for argon2."""
    if len(new_password) < MIN_LENGTH:
        raise PasswordError(f"The new password needs at least {MIN_LENGTH} characters.")
    return security.hash_password(new_password)


def _host_code_outstanding(session: Session, user_id: uuid.UUID) -> bool:
    """Whether a code the host command issued is outstanding for the user."""
    return (
        session.execute(
            select(PasswordReset.user_id).where(
                PasswordReset.user_id == user_id,
                PasswordReset.issued_via == "host",
                PasswordReset.expires_at > datetime.now(UTC),
            )
        ).first()
        is not None
    )


# --------------------------------------------------------------------------
# Change (a signed-in person, their own password)
# --------------------------------------------------------------------------


def check_current(session: Session, user: User, current_password: str) -> str | None:
    """The hash ``current_password`` verified against, when it is the user's
    password; ``None`` otherwise. One argon2 verification whatever the
    account, like sign-in. ``change`` takes the hash back, to check under the
    row lock that it is still the stored one."""
    verified = user.password_hash
    if not verified:
        security.verify_password(security.dummy_password_hash(), current_password)
        return None
    return verified if security.verify_password(verified, current_password) else None


def change(
    session: Session, *, token: ApiToken, user: User, verified_hash: str, new_password: str
) -> tuple[int, str | None]:
    """Set a new password for the session's own user, after the caller has
    checked the current one (``check_current``, which gave ``verified_hash``),
    and audit ``user.password_change``.

    The current password was verified without a lock, so the change first
    locks the user's row (``service.lock_password_hash``) and refuses when,
    meanwhile, its own session ended (``SessionEnded``: an issued code, a
    redemption or another change ended it) or the stored hash stopped being
    the verified one (``PasswordSuperseded``). Without that, a change that
    had verified the old password could land after a redemption and put a
    password of its choosing back (#870). Nothing is written when it refuses.

    Every session ends. Return the count of other sessions ended and, for
    a browser only, the replacement cookie. An app must sign in again.

    It meets no outstanding reset code, since issuing one replaced the hash
    this change would have to verify. The one exception lasts at most 24
    hours after the upgrade that brought #1556: a code issued before it left
    the old password working, and stays valid after a change."""
    new_hash = _new_hash(new_password)
    locked = service.lock_password_hash(session, user.id, for_write=True)
    session.refresh(token)  # a fresh read, after the lock
    if not service.token_is_live(token, datetime.now(UTC)):
        raise SessionEnded(SESSION_ENDED)
    if locked is None or locked.password_hash != verified_hash:
        raise PasswordSuperseded(WRONG_CURRENT)
    user.password_hash = new_hash
    replace_browser = grants.from_browser(session, token)
    others = end_sessions(session, user.id, keep=token.id)
    audit.record(
        session,
        actor_token_id=token.id,
        action="user.password_change",
        entity_type="user",
        entity_id=user.id,
        after={"sessions_ended": others, "session_replaced": replace_browser},
    )
    # The replacement session is this device's again, under its name (#1330).
    device = session.get(OAuthGrant, token.grant_id) if token.grant_id else None
    end_sessions(session, user.id)
    # Native sessions must go through OAuth again. Never issue a browser cookie to them.
    if not replace_browser:
        return others, None
    raw = service._mint_session(
        session, user, "password", device_name=device.device_name if device else None
    )
    return others, raw


def record_change_refused(
    session: Session,
    *,
    token: ApiToken,
    user: User,
    ip: str | None,
    retry_after: int | None = None,
) -> None:
    """Audit a refused change: the current password was wrong
    (``auth.password_change_failed``) or the sign-in throttle refused it before
    any check (``auth.password_change_throttled``). Attributed to the session,
    with the client address; never a password."""
    after: dict[str, object] = {"ip": ip}
    action = "auth.password_change_failed"
    if retry_after is not None:
        action = "auth.password_change_throttled"
        after["retry_after"] = retry_after
    audit.record(
        session,
        actor_token_id=token.id,
        action=action,
        entity_type="user",
        entity_id=user.id,
        after=after,
    )


# --------------------------------------------------------------------------
# Reset codes
# --------------------------------------------------------------------------


def issue_reset(
    session: Session, *, user: User, via: str, actor_token_id: uuid.UUID | None
) -> IssuedReset:
    """Reset a user's password: end the old one and issue a one-time code to
    choose a new one with, replacing any outstanding code.

    ``via`` is ``admin`` (an administrator's session, ``actor_token_id``) or
    ``host`` (``purser reset-password``, unattributed: whoever controls the
    host controls the installation). In the caller's one transaction the
    user's sessions end and their password hash becomes that of a discarded
    secret (``security.unusable_password_hash``), so the old password is
    refused like any wrong one while the account still counts as one with a
    password and can be issued another code. Refuses a user without a
    password (SSO only). The caller commits and shows the code.

    The replacement is hashed first, then the user's row is locked
    (``service.lock_password_hash``): a sign-in finishing at the same moment
    either commits first and is ended here, or waits, finds the hash it
    verified gone and is refused.

    An administrator (``via="admin"``) cannot replace an outstanding code the
    host issued (``HostCodeOutstanding``, #870): the host is where recovery
    is rooted, and an administrator someone else made could otherwise replace
    the owner's code with one it redeems itself. The host replaces any code."""
    unusable = security.unusable_password_hash()
    locked = service.lock_password_hash(session, user.id, for_write=True)
    if locked is None or not locked.password_hash:
        raise PasswordError(SSO_ONLY.format(email=user.email))
    if via == "admin" and _host_code_outstanding(session, user.id):
        raise HostCodeOutstanding(HOST_CODE.format(email=user.email))
    user.password_hash = unusable
    return _issue_code(session, user=user, via=via, actor_token_id=actor_token_id)


def create_user(
    session: Session,
    *,
    email: str,
    display_name: str | None,
    role: str,
    actor_token_id: uuid.UUID,
) -> tuple[User, IssuedReset]:
    """Add a person who chooses their own password (#1556): the account, with
    no usable password, and the one-time code to set one with, valid as long
    as one an administrator issues. Audits ``user.create`` and
    ``user.password_reset_issued``. The caller commits and shows the code."""
    unusable = security.unusable_password_hash()
    user = service.create_user(
        session,
        email=email,
        password=None,
        display_name=display_name,
        role=role,
        actor_token_id=actor_token_id,
    )
    user.password_hash = unusable
    return user, _issue_code(session, user=user, via="admin", actor_token_id=actor_token_id)


def _issue_code(
    session: Session, *, user: User, via: str, actor_token_id: uuid.UUID | None
) -> IssuedReset:
    """Store a new code for ``user``, end their sessions and audit it. The
    caller has made the password unusable."""
    code = setup_code.generate()
    expires_at = datetime.now(UTC) + RESET_TTL[via]
    values: dict[str, object] = {
        "code_hash": code_hash(code),
        "issued_via": via,
        "expires_at": expires_at,
    }
    # One statement replaces the row, so two issues racing for one user both
    # succeed (the later commit wins) instead of the loser hitting the primary
    # key. A redemption already running spends the code only while the old
    # digest is still stored, so a replaced code cannot be spent.
    session.execute(
        insert(PasswordReset)
        .values(user_id=user.id, **values)
        .on_conflict_do_update(
            index_elements=[PasswordReset.user_id],
            set_={**values, "created_at": datetime.now(UTC)},
        )
    )
    ended = end_sessions(session, user.id)
    after: dict[str, object] = {
        "via": via,
        "expires_at": expires_at.isoformat(),
        "sessions_ended": ended,
    }
    if via == "host":
        after["command"] = "purser reset-password"
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="user.password_reset_issued",
        entity_type="user",
        entity_id=user.id,
        after=after,
    )
    session.flush()
    return IssuedReset(code=code, expires_at=expires_at, sessions_ended=ended)


def unused_resets(session: Session) -> dict[uuid.UUID, datetime]:
    """Each user's code nobody has used yet: when it lapses, or lapsed. A
    lapsed one counts too, since the password it replaced is gone and only a
    new code gets the person in."""
    rows = session.execute(select(PasswordReset.user_id, PasswordReset.expires_at))
    return {user_id: expires_at for user_id, expires_at in rows}


def redeem(
    session: Session, *, email: str, code: str, new_password: str, browser_cookie: str | None = None
) -> User | None:
    """Spend a reset code: the user whose new password is now set, or ``None``.

    Every refusal looks the same from outside: one query (the email's
    outstanding code, if any), one constant-time comparison against its digest
    or a stand-in, and ``None`` for a wrong email, a wrong code, a spent code
    and an expired one alike. On success the password is set, every session
    of the user ends and ``user.password_reset`` is audited. The caller
    commits.

    ``browser_cookie`` is the session cookie the request carried, if any. The
    browser is about to hold the code's account instead, so that sign-in ends
    too, whoever's it is (``token.revoke``, as signing out does): another tab
    would otherwise go on showing the previous account while its writes go out
    as this one. Only a session ends this way, never an API token, and only
    when the code was right.

    The code is spent by one ``DELETE ... WHERE`` its digest still matches
    and it has not expired, ``RETURNING`` the row. The statement locks the
    row: of two redemptions racing with one code the second waits, finds the
    row gone and is refused, and a code replaced while a redemption runs
    cannot set the password either. Nothing changes unless
    that statement returns a row.

    Before it, the user's row is locked (``service.lock_password_hash``; the
    user's row before its reset row, the order issuing takes them in), so a
    sign-in that verified an earlier password while this runs is refused,
    never left with a session (#870)."""
    found = session.execute(
        select(PasswordReset.user_id, PasswordReset.code_hash).where(
            PasswordReset.user_id.in_(select(User.id).where(service.email_matches(email)))
        )
    ).first()
    stored = found.code_hash if found else _NO_CODE
    matched = hmac.compare_digest(code_hash(code).encode(), stored.encode())
    if not matched or found is None:
        return None
    new_hash = _new_hash(new_password)
    if service.lock_password_hash(session, found.user_id, for_write=True) is None:
        return None
    spent = session.execute(
        delete(PasswordReset)
        .where(
            PasswordReset.user_id == found.user_id,
            PasswordReset.code_hash == stored,
            PasswordReset.expires_at > datetime.now(UTC),
        )
        .returning(PasswordReset.issued_via)
        .execution_options(synchronize_session=False)
    ).scalar_one_or_none()
    if spent is None:
        return None
    user = session.get(User, found.user_id, populate_existing=True)
    assert user is not None  # the reset row's foreign key
    user.password_hash = new_hash
    ended = end_sessions(session, user.id)
    audit.record(
        session,
        actor_token_id=None,
        action="user.password_reset",
        entity_type="user",
        entity_id=user.id,
        after={"issued_via": spent, "sessions_ended": ended},
    )
    previous = (
        service.authenticate_token(session, browser_cookie, touch=False) if browser_cookie else None
    )
    if previous is not None and previous.kind == "session":
        service.revoke_token(session, token=previous, actor_token_id=previous.id)
    return user


def record_reset_refused(
    session: Session, *, email: str, ip: str | None, retry_after: int | None = None
) -> None:
    """Audit a refused redemption: unattributed (nobody is signed in), with
    the email as entered and the client address, never the code or a
    password. ``retry_after`` marks one the throttle refused before any
    comparison (``auth.password_reset_throttled``)."""
    after: dict[str, object] = {"email": email, "ip": ip}
    action = "auth.password_reset_failed"
    if retry_after is not None:
        action = "auth.password_reset_throttled"
        after["retry_after"] = retry_after
    audit.record(session, actor_token_id=None, action=action, entity_type="user", after=after)


# --------------------------------------------------------------------------
# The host command
# --------------------------------------------------------------------------


def reset_password_command(email: str) -> int:
    """``purser reset-password EMAIL``: issue a host reset code and print it
    with where to use it. Returns the exit status. Run again, it replaces the
    account's outstanding code, whoever issued it.

    Written with ``typer.echo`` to this command's own output, never through
    the logger: under ``docker compose exec`` or ``kubectl exec`` that output
    goes back to the terminal that ran the command and not to the container's
    log. Nothing is read from a prompt or an argument but the email, so no
    password reaches shell history."""
    import typer

    from purser import network
    from purser.config import get_settings
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        user = service.find_user_by_email(session, email)
        if user is None:
            with_password = session.execute(
                select(User.email, User.role)
                .where(User.password_hash.is_not(None))
                .order_by(User.created_at)
            ).all()
            typer.echo(f"error: no user has the email {email}.", err=True)
            if with_password:
                typer.echo("Users with a password:", err=True)
                for address, role in with_password:
                    typer.echo(f"  {address} ({role})", err=True)
            return 1
        try:
            issued = issue_reset(session, user=user, via="host", actor_token_id=None)
        except PasswordError as exc:
            typer.echo(f"error: {exc} Nothing was changed.", err=True)
            return 1
        session.commit()
        address = user.email
    minutes = int(RESET_TTL["host"].total_seconds() // 60)
    page = network.reset_page_url(get_settings().public_url)
    typer.echo(f"Reset code for {address}: {issued.code}")
    typer.echo(
        f"Open {page} (or choose Forgot your password? on the sign-in page), then enter "
        f"the email, this code and a new password. The code works once, within {minutes} "
        "minutes."
    )
    typer.echo(
        f"The old password no longer works, and {issued.sessions_ended} signed-in device(s) "
        "were signed out. API tokens keep working."
    )
    return 0
