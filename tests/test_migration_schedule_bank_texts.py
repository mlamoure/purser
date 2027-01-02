"""Migration 0150 (#1622, decision 453): each schedule's one bank text becomes
a list of one, in the schedule and in an open proposal's draft, the terms on an
entered occurrence stay as they are and still match, a key rotation covers the
new column, and the way down brings the first text back."""

import os
from types import SimpleNamespace
from typing import Any, cast

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy.orm import Session

import purser.config
from purser import crypto, matching
from purser.admin.rotate_key import rotate
from purser.core.matching import BankText, PayeeRule
from tests.test_migration_schedule_payee_match import _refused, _schedule
from tests.test_migration_transaction_voids import scratch_db  # noqa: F401 (fixture re-export)

RULES = {"automatic": None, "equals": "XSTRM MEDIA", "contains": "caf\u00e9 0042"}


def _texts(engine: sa.Engine, column: str) -> dict[str, Any]:
    decode = crypto.decrypt if column == "payee_match_text_enc" else crypto.decrypt_json
    with engine.connect() as conn:
        rows = conn.execute(sa.text(f"SELECT payee_match, {column} AS enc FROM schedules"))
        return {r.payee_match: None if r.enc is None else decode(bytes(r.enc)) for r in rows}


def _draft(engine: sa.Engine) -> dict[str, Any]:
    with engine.connect() as conn:
        found = conn.execute(sa.text("SELECT draft_enc FROM suggestions")).scalar_one()
    return dict(crypto.decrypt_json(bytes(found)))


def test_each_text_becomes_a_list_and_comes_back(
    scratch_db: tuple[Config, sa.Engine],  # noqa: F811
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0149")
    others = sa.text(
        "SELECT to_jsonb(s) - 'payee_match_text_enc' - 'payee_match_texts_enc' - 'name_enc'"
        " FROM schedules s"
        " ORDER BY payee_match"
    )
    draft = {"name": "Example", "payee_match": "contains", "payee_match_text": "xstrm"}
    with engine.begin() as conn:
        first = _schedule(conn)
        copy = (
            "INSERT INTO schedules (name_enc, account_id, category_path, rrule, dtstart,"
            " amount_type, amount, source, payee_match, payee_match_text_enc)"
            " SELECT name_enc, account_id, category_path, rrule, dtstart, amount_type, amount,"
            " source, :mode, :text FROM schedules WHERE id = :id"
        )
        for mode, bank_text in RULES.items():
            if bank_text is not None:
                params = {"mode": mode, "text": crypto.encrypt(bank_text), "id": first}
                conn.execute(sa.text(copy), params)
        conn.execute(
            sa.text(
                "INSERT INTO suggestions (kind, fingerprint, source, draft_enc)"
                " VALUES ('schedule', 'example', 'agent', :draft)"
            ),
            {"draft": crypto.encrypt_json(draft)},
        )
        before = conn.execute(others).scalars().all()

    command.upgrade(cfg, "0150")
    listed = {
        mode: None if bank_text is None else [{"text": bank_text, "anywhere": False}]
        for mode, bank_text in RULES.items()
    }
    assert _texts(engine, "payee_match_texts_enc") == listed
    assert _draft(engine) == {
        "name": "Example",
        "payee_match": "contains",
        "payee_match_texts": [{"text": "xstrm", "anywhere": False}],
    }
    with engine.connect() as conn:
        assert conn.execute(others).scalars().all() == before
    statement = "UPDATE schedules SET payee_match = :m, payee_match_texts_enc = :t WHERE id = :s"
    assert _refused(engine, statement, m="contains", t=None, s=first)
    assert _refused(engine, statement, m="automatic", t=crypto.encrypt_json({}), s=first)

    old_key = os.environ["PURSER_ENCRYPTION_KEY"]
    new_key = Fernet.generate_key().decode()
    try:
        os.environ["PURSER_ENCRYPTION_KEY"] = f"{new_key},{old_key}"
        purser.config.get_settings.cache_clear()
        command.upgrade(cfg, "head")
        with Session(engine) as session:
            counts = rotate(session)
            session.commit()
        assert counts["schedules.payee_match_texts_enc"] == 2
        os.environ["PURSER_ENCRYPTION_KEY"] = new_key
        purser.config.get_settings.cache_clear()
        assert _texts(engine, "payee_match_texts_enc") == listed

        command.downgrade(cfg, "0149")
        assert _texts(engine, "payee_match_text_enc") == RULES
        # 0168 wrote its amount as a choice, which has no way back.
        assert _draft(engine).items() >= draft.items()
        with engine.connect() as conn:
            assert conn.execute(others).scalars().all() == before
    finally:
        os.environ["PURSER_ENCRYPTION_KEY"] = old_key
        purser.config.get_settings.cache_clear()


def test_terms_entered_before_the_list_still_match() -> None:
    def rule(**terms: Any) -> PayeeRule | None:
        entry = SimpleNamespace(entry_terms=terms, schedule_id=None)
        return matching._payee_rule(cast(Session, None), cast(Any, entry))

    assert rule(payee_match="contains", payee_match_text="xstrm") == PayeeRule(
        "contains", (BankText("xstrm"),)
    )
    assert rule(payee_match="automatic", payee_match_text=None) is None
    assert rule(
        payee_match="contains", payee_match_texts=[{"text": "xstrm", "anywhere": True}]
    ) == PayeeRule("contains", (BankText("xstrm", anywhere=True),))
