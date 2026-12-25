"""Migration 0146 (#1598, decision 439): a budget's notes are encrypted in
place, the readable column goes, a rotation covers the new one, and the way
down brings the text back."""

import os

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy.orm import Session

import purser.config
from purser import crypto
from purser.admin.rotate_key import rotate
from tests.test_migration_transaction_voids import scratch_db  # noqa: F401 (fixture re-export)

NOTES = {"Home": "Example note: caf\u00e9 budget\nsecond line", "Travel": None}
READABLE = sa.text("SELECT name, notes FROM budgets")
STORED = sa.text("SELECT name, notes_enc FROM budgets")
OTHER_COLUMNS = sa.text("SELECT to_jsonb(b) - 'notes' - 'notes_enc' FROM budgets b ORDER BY name")


def _open(value: object) -> str | None:
    return None if value is None else crypto.decrypt(bytes(value))  # type: ignore[call-overload]


def test_notes_are_encrypted_rotated_and_restored(
    scratch_db: tuple[Config, sa.Engine],  # noqa: F811
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0145")
    with engine.begin() as conn:
        conn.execute(
            sa.text("INSERT INTO budgets (name, notes, starts_on) VALUES (:n, :t, '2026-01-01')"),
            [{"n": name, "t": text} for name, text in NOTES.items()],
        )
        before = conn.execute(OTHER_COLUMNS).scalars().all()

    command.upgrade(cfg, "0146")
    with engine.connect() as conn:
        assert "notes" not in {c["name"] for c in sa.inspect(conn).get_columns("budgets")}
        stored = {name: _open(value) for name, value in conn.execute(STORED)}
        assert stored == NOTES
        assert conn.execute(OTHER_COLUMNS).scalars().all() == before

    old_key = os.environ["PURSER_ENCRYPTION_KEY"]
    new_key = Fernet.generate_key().decode()
    try:
        os.environ["PURSER_ENCRYPTION_KEY"] = f"{new_key},{old_key}"
        purser.config.get_settings.cache_clear()
        command.upgrade(cfg, "head")
        with Session(engine) as session:
            counts = rotate(session)
            session.commit()
        assert counts["budgets.notes_enc"] == 1
        os.environ["PURSER_ENCRYPTION_KEY"] = new_key
        purser.config.get_settings.cache_clear()
        with engine.connect() as conn:
            assert {name: _open(value) for name, value in conn.execute(STORED)} == NOTES

        command.downgrade(cfg, "0145")
        with engine.connect() as conn:
            assert dict(conn.execute(READABLE).tuples().all()) == NOTES
            assert conn.execute(OTHER_COLUMNS).scalars().all() == before
    finally:
        os.environ["PURSER_ENCRYPTION_KEY"] = old_key
        purser.config.get_settings.cache_clear()
