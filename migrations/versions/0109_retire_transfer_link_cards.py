"""The transfer_link suggestion card is retired (issue #1228, DESIGN
decision 241).

Linking two rows now offers "Link these automatically from now on" and
creates the transfer_link rule with the link itself, so nothing files a
``transfer_link`` card any more. Every open one is withdrawn here, with an
audit row each (``suggestion.withdraw``, the system actor, reason
``retired``) as the nightly pass writes one. Rejected and accepted cards
stay as history; nothing reads them to suppress anything. Rules accepted
from a card, draft ones included, stay as they are.

Data only, no schema change. The downgrade does not reopen the cards.

Revision ID: 0109
Revises: 0108
Create Date: 2026-12-08

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from purser import crypto

revision: str = "0109"
down_revision: str | None = "0108"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def withdraw(bind: sa.Connection) -> int:
    """Withdraw the open transfer_link cards; how many."""
    rows = bind.execute(
        sa.text(
            "UPDATE suggestions SET status = 'withdrawn', decided_at = now(), decided_by = NULL,"
            " updated_at = now() WHERE kind = 'transfer_link' AND status = 'open'"
            " RETURNING id, fingerprint"
        )
    ).all()
    for suggestion_id, fingerprint in rows:
        # The columns audit.record writes for the system actor today, so the
        # row reads like any other system withdrawal.
        bind.execute(
            sa.text(
                "INSERT INTO audit_log (actor_token_id, action, entity_type, entity_id,"
                " before_after_enc, kind, detail_enc, actor_kind, channel, outcome,"
                " account_ids, data_types) VALUES (NULL, 'suggestion.withdraw',"
                " 'suggestion', :id, :ba, 'change', :detail, 'system', 'system', 'changed',"
                " ARRAY[]::uuid[], ARRAY[]::text[])"
            ),
            {
                "id": suggestion_id,
                "ba": crypto.encrypt_json(
                    {
                        "before": {"status": "open"},
                        "after": {"fingerprint": fingerprint, "reason": "retired"},
                    }
                ),
                "detail": crypto.encrypt_json({"identity": {"kind": "system", "name": "System"}}),
            },
        )
    return len(rows)


def upgrade() -> None:
    crypto.ensure_key()  # fail before any write: the audit payload needs the key
    withdraw(op.get_bind())


def downgrade() -> None:
    pass
