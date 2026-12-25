"""The register sides whose clearing is not settled, kept current by triggers (issue #1432).

``clearing_open``: one row per (live transaction, account with a bank feed)
side that can still be in the account's not-cleared set. Before, every read
of the set went over the account's whole history to rule its rows out. A side
leaves the table when ``purser.clearing_open.settle`` has read its evidence
and found it settled; the triggers below put it back in the transaction that
changes anything that evidence is read from, whoever writes it:

- ``transactions``: insert (its own sides open with its postings), delete,
  and an update of ``status``, ``origin``, ``source_fetch_id``,
  ``content_hash``, ``split_account_id``, ``superseded_by`` or
  ``reverses_id``;
- ``postings``: insert, delete, and a move to another account or transaction;
- ``events`` of the types clearing reads: insert and delete;
- ``matches``: insert, delete, and an update of either row;
- ``cleared_marks``: delete;
- ``audit_log`` rows of ``transfer.convert``: delete (the retention);
- ``accounts``: an update of ``connection_id`` or ``is_virtual``.

A change to one row reopens the sides of every row its bank line lives on in: forward
through ``superseded_by`` and ``reverses_id``. ``version`` lets ``settle``
drop only what no write reopened while it was reading.

Every live side starts open, so the first ``settle`` after the upgrade (the
next sync or the nightly job) does the reading; until then a read costs what
it did.

``transactions_entry_terms``: the waiting transfer sides, the other set the
same reads take, are the pending entries and the scheduled ones that keep
their terms. Without an index for the second, finding them read the whole
table.

DESIGN.md section 5.20 says what the table is for.

Revision ID: 0149
Revises: 0148
Create Date: 2026-12-24

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0149"
down_revision: str | None = "0148"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENT_TYPES = (
    "'transaction.posted', 'transfer.bank_posted', 'transfer.converted',"
    " 'transfer.confirmed', 'transfer.auto_linked', 'transfer.absorbed'"
)

TABLE_DDL = """
CREATE SEQUENCE clearing_open_version;
CREATE TABLE clearing_open (
  transaction_id UUID NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
  account_id     UUID NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  version        BIGINT NOT NULL DEFAULT nextval('clearing_open_version'),
  PRIMARY KEY (transaction_id, account_id)
);
ALTER SEQUENCE clearing_open_version OWNED BY clearing_open.version;
CREATE INDEX clearing_open_account ON clearing_open (account_id);

INSERT INTO clearing_open (transaction_id, account_id)
SELECT DISTINCT t.id, p.account_id
FROM transactions t
JOIN postings p ON p.transaction_id = t.id
JOIN accounts a ON a.id = p.account_id
WHERE t.status <> 'void'
  AND NOT a.is_virtual AND a.connection_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = t.id);
"""

# One call locks its sides in key order, so two of them cannot wait for each
# other. A reversal's side opens like any row's while nothing reverses it:
# deleting an account can leave one at the head of its chain. plpgsql, not sql:
# it keeps the plan between calls.
#
# The shape leaves the planner nothing but lookups by key. An import runs this
# once per row in one transaction, and an autovacuum that analyzes a table
# meanwhile sees none of its rows: the plan is then made anew with every index
# looking free to read whole. OFFSET 0 keeps each lookup a subquery of its own,
# with no order or join an index could serve, and a NULL ``superseded_by`` is let
# through (it leads nowhere) because asking for the others would match the
# partial index on that column.
REOPEN_DDL = """
CREATE FUNCTION clearing_reopen(ids UUID[]) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  WITH RECURSIVE line(id) AS (
    SELECT DISTINCT i FROM unnest(ids) AS i
    UNION
    SELECT step.id FROM line CROSS JOIN LATERAL (
      SELECT t.superseded_by AS id FROM transactions t WHERE t.id = line.id
      UNION ALL
      SELECT r.id FROM transactions r WHERE r.reverses_id = line.id
    ) step
  )
  INSERT INTO clearing_open (transaction_id, account_id)
  SELECT DISTINCT line.id, leg.account_id
  FROM line
  CROSS JOIN LATERAL (
    SELECT FROM transactions t
    WHERE t.id = line.id AND t.status <> 'void'
      AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = line.id)
    OFFSET 0
  ) live
  CROSS JOIN LATERAL (
    SELECT p.account_id FROM postings p WHERE p.transaction_id = line.id OFFSET 0
  ) leg
  WHERE (SELECT NOT a.is_virtual AND a.connection_id IS NOT NULL
         FROM accounts a WHERE a.id = leg.account_id)
  ORDER BY 1, 2
  ON CONFLICT (transaction_id, account_id) DO UPDATE SET version = EXCLUDED.version;
END $$;
"""

TRIGGER_DDL = f"""
CREATE FUNCTION clearing_reopen_transactions() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    -- A new row's own sides open with its postings, inserted after it.
    PERFORM clearing_reopen(array_agg(superseded_by)) FROM new_rows
    WHERE superseded_by IS NOT NULL HAVING count(*) > 0;
  ELSIF TG_OP = 'DELETE' THEN
    PERFORM clearing_reopen(array_agg(superseded_by) || array_agg(reverses_id)) FROM old_rows;
  ELSE
    PERFORM clearing_reopen(
      array_agg(n.id) || array_agg(o.superseded_by) || array_agg(o.reverses_id))
    FROM new_rows n JOIN old_rows o ON o.id = n.id
    WHERE (n.status, n.origin, n.source_fetch_id, n.content_hash, n.split_account_id,
           n.superseded_by, n.reverses_id)
      IS DISTINCT FROM
          (o.status, o.origin, o.source_fetch_id, o.content_hash, o.split_account_id,
           o.superseded_by, o.reverses_id)
    HAVING count(*) > 0;
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER clearing_reopen_insert AFTER INSERT ON transactions
  REFERENCING NEW TABLE AS new_rows
  FOR EACH STATEMENT EXECUTE FUNCTION clearing_reopen_transactions();
CREATE TRIGGER clearing_reopen_update AFTER UPDATE ON transactions
  REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
  FOR EACH STATEMENT EXECUTE FUNCTION clearing_reopen_transactions();
CREATE TRIGGER clearing_reopen_delete AFTER DELETE ON transactions
  REFERENCING OLD TABLE AS old_rows
  FOR EACH STATEMENT EXECUTE FUNCTION clearing_reopen_transactions();

CREATE FUNCTION clearing_reopen_postings() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    PERFORM clearing_reopen(array_agg(transaction_id)) FROM new_rows;
  ELSIF TG_OP = 'DELETE' THEN
    PERFORM clearing_reopen(array_agg(transaction_id)) FROM old_rows;
  ELSE
    PERFORM clearing_reopen(array_agg(n.transaction_id) || array_agg(o.transaction_id))
    FROM new_rows n JOIN old_rows o ON o.id = n.id
    WHERE (n.transaction_id, n.account_id) IS DISTINCT FROM (o.transaction_id, o.account_id)
    HAVING count(*) > 0;
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER clearing_reopen_insert AFTER INSERT ON postings
  REFERENCING NEW TABLE AS new_rows
  FOR EACH STATEMENT EXECUTE FUNCTION clearing_reopen_postings();
CREATE TRIGGER clearing_reopen_update AFTER UPDATE ON postings
  REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
  FOR EACH STATEMENT EXECUTE FUNCTION clearing_reopen_postings();
CREATE TRIGGER clearing_reopen_delete AFTER DELETE ON postings
  REFERENCING OLD TABLE AS old_rows
  FOR EACH STATEMENT EXECUTE FUNCTION clearing_reopen_postings();

CREATE FUNCTION clearing_reopen_events() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM clearing_reopen(array_agg(entity_id)) FROM changed
  WHERE type IN ({EVENT_TYPES})
  HAVING count(*) > 0;
  RETURN NULL;
END $$;
CREATE TRIGGER clearing_reopen_insert AFTER INSERT ON events
  REFERENCING NEW TABLE AS changed
  FOR EACH STATEMENT EXECUTE FUNCTION clearing_reopen_events();
CREATE TRIGGER clearing_reopen_delete AFTER DELETE ON events
  REFERENCING OLD TABLE AS changed
  FOR EACH STATEMENT EXECUTE FUNCTION clearing_reopen_events();

CREATE FUNCTION clearing_reopen_match() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP <> 'INSERT' THEN
    PERFORM clearing_reopen(ARRAY[OLD.expected_id, OLD.posted_id]);
  END IF;
  IF TG_OP <> 'DELETE' THEN
    PERFORM clearing_reopen(ARRAY[NEW.expected_id, NEW.posted_id]);
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER clearing_reopen
  AFTER INSERT OR DELETE OR UPDATE OF expected_id, posted_id ON matches
  FOR EACH ROW EXECUTE FUNCTION clearing_reopen_match();

CREATE FUNCTION clearing_reopen_mark() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM clearing_reopen(array_agg(id)) FROM transactions WHERE stable_id = OLD.stable_id;
  RETURN NULL;
END $$;
CREATE TRIGGER clearing_reopen AFTER DELETE ON cleared_marks
  FOR EACH ROW EXECUTE FUNCTION clearing_reopen_mark();

CREATE FUNCTION clearing_reopen_audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM clearing_reopen(ARRAY[OLD.entity_id]);
  RETURN NULL;
END $$;
CREATE TRIGGER clearing_reopen AFTER DELETE ON audit_log
  FOR EACH ROW WHEN (OLD.action = 'transfer.convert')
  EXECUTE FUNCTION clearing_reopen_audit();

CREATE FUNCTION clearing_reopen_account() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM clearing_reopen(array_agg(DISTINCT transaction_id))
  FROM postings WHERE account_id = NEW.id;
  RETURN NULL;
END $$;
CREATE TRIGGER clearing_reopen AFTER UPDATE OF connection_id, is_virtual ON accounts
  FOR EACH ROW
  WHEN ((NEW.connection_id, NEW.is_virtual) IS DISTINCT FROM (OLD.connection_id, OLD.is_virtual))
  EXECUTE FUNCTION clearing_reopen_account();
"""

DOWNGRADE_DDL = """
DROP TRIGGER clearing_reopen ON accounts;
DROP TRIGGER clearing_reopen ON audit_log;
DROP TRIGGER clearing_reopen ON cleared_marks;
DROP TRIGGER clearing_reopen ON matches;
DROP TRIGGER clearing_reopen_delete ON events;
DROP TRIGGER clearing_reopen_insert ON events;
DROP TRIGGER clearing_reopen_delete ON postings;
DROP TRIGGER clearing_reopen_update ON postings;
DROP TRIGGER clearing_reopen_insert ON postings;
DROP TRIGGER clearing_reopen_delete ON transactions;
DROP TRIGGER clearing_reopen_update ON transactions;
DROP TRIGGER clearing_reopen_insert ON transactions;
DROP FUNCTION clearing_reopen_account();
DROP FUNCTION clearing_reopen_audit();
DROP FUNCTION clearing_reopen_mark();
DROP FUNCTION clearing_reopen_match();
DROP FUNCTION clearing_reopen_events();
DROP FUNCTION clearing_reopen_postings();
DROP FUNCTION clearing_reopen_transactions();
DROP FUNCTION clearing_reopen(UUID[]);
DROP TABLE clearing_open;
"""


def upgrade() -> None:
    op.execute(
        "CREATE INDEX transactions_entry_terms ON transactions (id)"
        " WHERE entry_terms_enc IS NOT NULL"
    )
    op.execute(TABLE_DDL)
    op.execute(REOPEN_DDL)
    op.execute(TRIGGER_DDL)


def downgrade() -> None:
    op.execute("DROP INDEX transactions_entry_terms")
    op.execute(DOWNGRADE_DDL)
