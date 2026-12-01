"""The one-time setup code (issue #657, decision 157).

Until the first administrator exists, ``POST /auth/setup`` is the one write
Purser accepts without a credential: whoever submits the wizard first becomes
the administrator and is then shown the encryption key. Two callers could get
there before the owner: another device on the home network, and a page in the
owner's own browser that reaches Purser through DNS rebinding. Neither can
read Purser's log, so setup asks for a code that is printed only there.

Lifecycle:

- ``purser serve`` calls ``announce()`` after the migrations. While no user
  exists it makes sure the single ``setup_code`` row exists and prints the
  code as one log line. The row is created once; a later start, or another
  API replica, prints the same code, so any of those lines is the one to use.
- ``POST /auth/setup`` compares the submitted code in constant time
  (``matches``). Creating a user deletes the row in the same transaction
  (``service.create_user``): the administrator setup creates, or a member
  that SSO provisioning created first. There is then nothing left to guess.

The code is stored Fernet-encrypted, like every other secret Purser keeps,
and not hashed: a hash could be printed only once, and a restart before
setup (the setup guide's home-network step recreates the container and its
log) would strand the person or silently change the code under them.

Guessing is limited by the code's size, 80 random bits, and slowed by a
per-address throttle on the route (``admin.throttle``); each wrong code and
the first refusal of each lockout are audited. The code is never
logged anywhere but in that line, never returned by the API and never
written to the audit log.
"""

import hmac
import json
import secrets
import sys
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from purser import audit
from purser.admin import service
from purser.models import SetupCode

# Crockford's base32 alphabet: no I, L, O or U, so a code read aloud or typed
# from a terminal has no look-alike characters.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
GROUPS = 4
GROUP_LENGTH = 4  # 16 symbols of 5 bits: 80 bits

# What a person may type for a symbol the alphabet leaves out.
_LOOK_ALIKES = str.maketrans({"O": "0", "I": "1", "L": "1"})

# The advisory lock ``POST /auth/setup`` takes before it counts users. Issuing
# a code takes it too, so a code is never created beside a setup that is
# committing, and two processes starting together create one row.
BOOTSTRAP_LOCK = "SELECT pg_advisory_xact_lock(1347773011, 1)"

LOG_EVENT = "first-run setup code: enter it in the setup wizard to create the administrator"

# Shown as they are by the wizard, so they are written for the person there.
WRONG_CODE = (
    "That setup code is not right. Use the value of setup_code in the line Purser "
    "prints to its log when it starts (docker compose logs purser | grep setup_code). "
    "The code stays the same until the admin account exists."
)
NO_CODE_ISSUED = (
    "This instance has not issued a setup code yet. Restart Purser: it prints the "
    "code to its log when it starts."
)


def generate() -> str:
    """A fresh code, as printed: four groups of four, ``K7QM-2XPA-9TDW-4HRC``."""
    symbols = "".join(secrets.choice(ALPHABET) for _ in range(GROUPS * GROUP_LENGTH))
    return "-".join(symbols[i : i + GROUP_LENGTH] for i in range(0, len(symbols), GROUP_LENGTH))


def normalize(entered: str) -> str:
    """The form two codes are compared in: letters and digits only, upper
    case, look-alikes folded. Case, spaces and hyphens are how a person types
    a code, not part of it."""
    kept = "".join(ch for ch in entered.upper() if ch.isalnum())
    return kept.translate(_LOOK_ALIKES)


def ensure(session: Session) -> str | None:
    """The code first-run setup is waiting for, created if there is none yet;
    ``None`` once a user exists. The caller commits."""
    session.execute(text(BOOTSTRAP_LOCK))
    if service.user_count(session) > 0:
        return None
    row = session.get(SetupCode, True)
    if row is None:
        row = SetupCode(id=True, code=generate())
        session.add(row)
        audit.record(
            session,
            actor_token_id=None,
            action="auth.setup_code_issued",
            entity_type="system",
        )
        session.flush()
    return row.code


def matches(session: Session, entered: str) -> bool | None:
    """Whether ``entered`` is the outstanding code, compared in constant time;
    ``None`` when no code has been issued, so nothing can match."""
    row = session.get(SetupCode, True)
    if row is None:
        return None
    return hmac.compare_digest(normalize(entered).encode(), normalize(row.code).encode())


def record_refused(
    session: Session, *, ip: str | None, reason: str, retry_after: int | None = None
) -> None:
    """Audit a refused setup attempt. Unattributed (no principal exists yet),
    with the client address and the reason, and never the code that was
    entered. ``retry_after`` marks an attempt the throttle refused before the
    code was compared (``auth.setup_throttled``); the route records only the
    first such refusal of each lockout."""
    after: dict[str, object] = {"ip": ip, "reason": reason}
    action = "auth.setup_failed"
    if retry_after is not None:
        action = "auth.setup_throttled"
        after["retry_after"] = retry_after
    audit.record(session, actor_token_id=None, action=action, entity_type="system", after=after)


def announce() -> None:
    """Print the setup code as one log line, when first-run setup is open.

    Called by ``purser serve`` at every start. Written straight to stdout in
    the shape of the structured log, and not through the logger, so that
    ``PURSER_LOG_LEVEL`` cannot hide the one line setup depends on."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        code = ensure(session)
        session.commit()
    if code is None:
        return
    line = {
        "setup_code": code,
        "event": LOG_EVENT,
        "level": "info",
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    sys.stdout.write(json.dumps(line) + "\n")
    sys.stdout.flush()
