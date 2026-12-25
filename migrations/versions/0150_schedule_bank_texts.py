"""A schedule names a list of bank texts (issue #1622, decision 453).

``schedules.payee_match_text_enc`` held one text. ``payee_match_texts_enc``
holds the list, encrypted as one JSON value: each entry is ``{"text",
"anywhere"}``, where ``anywhere`` also finds the text inside a longer word.
Every stored text becomes a list of one whole-word text, so each rule keeps
what it matched. A schedule suggestion's draft carries the same field and is
rewritten the same way. The terms copied onto an occurrence when it was
entered are not: they stay on posted rows, which are immutable, and the
matcher reads both forms.

The downgrade keeps the first text of each list.

SCHEMA.md is regenerated in the same PR.

Revision ID: 0150
Revises: 0149
Create Date: 2026-12-24

"""

from collections.abc import Callable, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from purser import crypto

revision: str = "0150"
down_revision: str | None = "0149"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _listed(text: str | None) -> list[dict[str, Any]] | None:
    return None if text is None else [{"text": text, "anywhere": False}]


def _first(texts: list[dict[str, Any]] | None) -> str | None:
    return texts[0]["text"] if texts else None


def _swap(old: str, new: str) -> str:
    return f"""
ALTER TABLE schedules DROP CONSTRAINT schedules_{old}_check;
ALTER TABLE schedules DROP COLUMN {old}_enc;
ALTER TABLE schedules ADD CONSTRAINT schedules_{new}_check
  CHECK ((payee_match = 'automatic') = ({new}_enc IS NULL));
"""


def _rewrite_drafts(old: str, new: str, convert: Callable[[Any], Any]) -> None:
    bind = op.get_bind()
    for row in bind.execute(
        sa.text("SELECT id, draft_enc FROM suggestions WHERE kind = 'schedule'")
    ).all():
        draft = crypto.decrypt_json(bytes(row.draft_enc))
        if old not in draft:
            continue
        draft[new] = convert(draft.pop(old))
        bind.execute(
            sa.text("UPDATE suggestions SET draft_enc = :draft WHERE id = :id"),
            {"draft": crypto.encrypt_json(draft), "id": row.id},
        )


def upgrade() -> None:
    crypto.ensure_key()  # fail before any DDL
    bind = op.get_bind()
    op.execute("ALTER TABLE schedules ADD COLUMN payee_match_texts_enc BYTEA")
    # A household has tens of schedules, so one read holds them all.
    for row in bind.execute(
        sa.text(
            "SELECT id, payee_match_text_enc FROM schedules WHERE payee_match_text_enc IS NOT NULL"
        )
    ).all():
        texts = _listed(crypto.decrypt(bytes(row.payee_match_text_enc)))
        bind.execute(
            sa.text("UPDATE schedules SET payee_match_texts_enc = :texts WHERE id = :id"),
            {"texts": crypto.encrypt_json(texts), "id": row.id},  # type: ignore[arg-type]
        )
    op.execute(_swap("payee_match_text", "payee_match_texts"))
    _rewrite_drafts("payee_match_text", "payee_match_texts", _listed)


def downgrade() -> None:
    crypto.ensure_key()
    bind = op.get_bind()
    op.execute("ALTER TABLE schedules ADD COLUMN payee_match_text_enc BYTEA")
    for row in bind.execute(
        sa.text(
            "SELECT id, payee_match_texts_enc FROM schedules"
            " WHERE payee_match_texts_enc IS NOT NULL"
        )
    ).all():
        texts: Any = crypto.decrypt_json(bytes(row.payee_match_texts_enc))
        bind.execute(
            sa.text("UPDATE schedules SET payee_match_text_enc = :text WHERE id = :id"),
            {"text": crypto.encrypt(_first(texts) or ""), "id": row.id},
        )
    op.execute(_swap("payee_match_texts", "payee_match_text"))
    _rewrite_drafts("payee_match_texts", "payee_match_text", _first)
