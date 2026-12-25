"""The transaction_voids migration (issue #637, decision 174): it upgrades,
its downgrade refuses while a void is live (dropping the table would bring
every voided row back into the pools) and names what the drop loses, and
once every void is restored, the remedy it names, it downgrades and upgrades
cleanly (#918: a restore keeps its record, so the refusal must not count
restored records)."""

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.orm import Session

import purser.config
import purser.db
from purser import crypto, ledger, voids
from purser.core import ledger as core
from purser.models import ApiToken, User
from tests.conftest import TEST_ENCRYPTION_KEY, today


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_voids WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_voids"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_voids"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _revision(cfg: Config) -> tuple[str, str]:
    for script in ScriptDirectory.from_config(cfg).walk_revisions():
        if (script.doc or "").startswith("Void a posted bank row"):
            assert isinstance(script.down_revision, str)
            return script.revision, script.down_revision
    raise AssertionError("no transaction_voids migration")


def test_upgrade_downgrade_upgrade(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    revision, previous = _revision(cfg)
    # One head, and this migration on its line (later migrations follow it,
    # as #824's 0083 does).
    script = ScriptDirectory.from_config(cfg)
    (head,) = script.get_heads()
    assert revision in {s.revision for s in script.walk_revisions("base", head)}
    # The service writes the current schema, so the void is made at head and
    # the downgrade to before this migration passes the later ones on its way.
    command.upgrade(cfg, head)
    # A posted row voided through the service, as a person or an agent does.
    with _app_on(engine), Session(engine) as session:
        token = _token(session)
        account = ledger.create_account(
            session, name="Checking", type_="checking", path="assets.checking", actor_token_id=None
        )
        category = ledger.ensure_category_path(session, "expenses.subs", actor_token_id=None)
        row = ledger.create_flat_transaction(
            session,
            account_ref=str(account.id),
            category_ref=str(category.id),
            amount=Decimal("-12.99"),
            date=today(),
            payee_name="Streamco",
            requested_status=core.Status.POSTED,
            token=token,
        )
        voided = voids.void(session, tx_id=row.id, token=token)
        session.commit()
        token_id = token.id
    with pytest.raises(sa.exc.DBAPIError, match="holds live voids") as refused:
        command.downgrade(cfg, previous)
    message = str(refused.value)
    assert "restore every void" in message
    for loss in ("reason and note", "starting-balance moves", "restore itself", "settle a bill"):
        assert loss in message, loss
    # The remedy the refusal names: restore the void. Its record stays,
    # marked restored, and no longer blocks the downgrade.
    with _app_on(engine), Session(engine) as session:
        token = session.get(ApiToken, token_id)
        assert token is not None and voided.voided_id is not None
        voids.restore(session, tx_id=voided.voided_id, token=token)
        session.commit()
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM transaction_voids")).scalar_one() == 1
    command.downgrade(cfg, previous)
    with engine.connect() as conn:
        tables = set(
            conn.execute(
                sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            ).scalars()
        )
    assert "transaction_voids" not in tables
    command.upgrade(cfg, revision)
    assert {
        "bank_row_id",
        "duplicate_of_hash",
        "starting_given_pending",
        "starting_taken_posted",
    } <= _void_columns(engine)


def test_dropping_the_reasons_keeps_every_void(scratch_db: tuple[Config, sa.Engine]) -> None:
    """Migration 0144 (#1574, decision 427): the reason columns go, each void
    and its note stay, and the downgrade gives a posted void a reason the
    older checks accept."""
    cfg, engine = scratch_db
    command.upgrade(cfg, "0143")
    account, kept_copy = uuid.uuid4(), uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO accounts (id, name, type, path) "
                "VALUES (:a, 'Checking', 'checking', 'assets.checking')"
            ),
            {"a": account},
        )
        conn.execute(
            sa.text(
                "INSERT INTO transactions (id, stable_id, date, status, origin) "
                "VALUES (:t, :t, :d, 'void', 'system')"
            ),
            {"t": kept_copy, "d": today()},
        )
        # One void of each reason (as a purge leaves them) and a voided pending.
        for reason, note, other, posted in (
            ("duplicate", None, kept_copy, True),
            ("information_only", None, None, True),
            ("other", b"note", None, True),
            (None, None, None, False),
        ):
            conn.execute(
                sa.text(
                    "INSERT INTO transaction_voids (account_id, content_hash, prior_status, "
                    "reason, duplicate_of, duplicate_of_hash, note_enc) "
                    "VALUES (:a, :h, :p, :r, :o, :oh, :n)"
                ),
                {
                    "a": account,
                    "h": f"hash-{reason}",
                    "p": "posted" if posted else "pending",
                    "r": reason,
                    "o": other,
                    "oh": "kept" if other else None,
                    "n": note,
                },
            )
    kept = sa.text(
        "SELECT content_hash, prior_status, note_enc FROM transaction_voids ORDER BY content_hash"
    )
    with engine.connect() as conn:
        before = conn.execute(kept).all()
    command.upgrade(cfg, "0144")
    with engine.connect() as conn:
        assert conn.execute(kept).all() == before and len(before) == 4
    assert not {"reason", "duplicate_of", "duplicate_of_hash"} & _void_columns(engine)
    command.downgrade(cfg, "0143")
    with engine.connect() as conn:
        assert conn.execute(kept).all() == before
        reasons = conn.execute(
            sa.text("SELECT prior_status, reason FROM transaction_voids GROUP BY 1, 2 ORDER BY 1")
        ).all()
    assert [tuple(r) for r in reasons] == [("pending", None), ("posted", "information_only")]
    command.upgrade(cfg, "0144")


def _void_columns(engine: sa.Engine) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'transaction_voids'"
                )
            ).scalars()
        )


def _token(session: Session) -> ApiToken:
    user = User(email=f"void_{uuid.uuid4().hex[:8]}@example.com")
    session.add(user)
    session.flush()
    token = ApiToken(
        user_id=user.id,
        name=f"tok_{uuid.uuid4().hex[:8]}",
        token_hash=uuid.uuid4().hex,
        scopes=["read", "write"],
        kind="session",
    )
    session.add(token)
    session.flush()
    return token


@contextmanager
def _app_on(engine: sa.Engine) -> Iterator[None]:
    """Point the app's own engine (its key store reads through it) at the
    scratch database for the block, and back afterwards."""
    old = os.environ.get("PURSER_DATABASE_URL")

    def reset() -> None:
        purser.config.get_settings.cache_clear()
        purser.db.get_engine.cache_clear()
        purser.db.get_sessionmaker.cache_clear()
        crypto.reset_dek_cache()

    os.environ["PURSER_DATABASE_URL"] = engine.url.render_as_string(hide_password=False)
    reset()
    try:
        yield
    finally:
        purser.db.get_engine().dispose()
        if old is None:
            os.environ.pop("PURSER_DATABASE_URL", None)
        else:
            os.environ["PURSER_DATABASE_URL"] = old
        reset()
