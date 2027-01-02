"""Tags on transactions and split lines (issue #1728, decision 510).

``tags``: the list a person keeps, unique by name without regard to case.
Name and description are plaintext, as a category's are (DESIGN section 9.10).
``transaction_tags``: a tag on a register row, keyed by the row's public
identity (``stable_id``) as its memo is, so it follows corrections and writes
none. ``carried`` names what brought a tag from another row (a match, a
transfer, the pending row), so that one's undo takes it off again.
``posting_tags``: a tag on one line of a split, beside the line's posting, so
tagging a posted split's line, merging two tags and deleting one leave the
posted rows alone.

DESIGN.md section 3.1 is updated in the same PR.

Revision ID: 0167
Revises: 0166
"""

from alembic import op

revision = "0167"
down_revision = "0166"
branch_labels = None
depends_on = None

UPGRADE_DDL = """
CREATE TABLE tags (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name        TEXT NOT NULL CHECK (name <> ''),
  color       TEXT NOT NULL CHECK (color IN
                ('grey', 'blue', 'teal', 'green', 'olive', 'amber', 'rust', 'pink')),
  description TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX tags_name_key ON tags (lower(name));
CREATE TABLE transaction_tags (
  stable_id  UUID NOT NULL,
  tag_id     UUID NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  carried    UUID[] NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (stable_id, tag_id)
);
CREATE INDEX transaction_tags_tag ON transaction_tags (tag_id);
CREATE TABLE posting_tags (
  posting_id UUID NOT NULL REFERENCES postings(id) ON DELETE CASCADE,
  tag_id     UUID NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY (posting_id, tag_id)
);
CREATE INDEX posting_tags_tag ON posting_tags (tag_id);
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute("DROP TABLE posting_tags; DROP TABLE transaction_tags; DROP TABLE tags;")
