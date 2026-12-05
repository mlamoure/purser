"""Loans become ledgers (#815, decision 190), as hand-valued assets did in 0054.

- Every loan's stored valuations become entries, so its register balance on
  each valuation date is exactly what that valuation said: walking its
  valuation dates in order (the newest-recorded row per date), one posted
  entry for the difference between the valuation and the register balance on
  that date (rows already converted included), against
  ``equity.revaluation``. Rows dated after a loan's latest valuation now
  count; a loan with none keeps today's balance. A closed loan's valuations
  from its close date on were never read and are skipped, and one more entry
  on the close date takes the entries back out, so it still reads 0 from its
  close date on.
- A feed-mapped loan then follows the lender at every sync, as property
  does: the first sync after the upgrade posts one "Balance the lender
  reported" row when the register (rows dated after the latest valuation now
  counting) differs from the lender's figure.
- ``valuations`` is dropped: nothing reads it any more. Property valuations
  (converted by 0054 and unread since) and rows on any other type go with it.

The entries carry no payee or description (those columns are encrypted and a
migration holds no key) and reference ``migration-0093:<valuation id>`` (or
``migration-0093:close:<account id>``), which is how the downgrade finds them.
Running balances and net worth are re-derived from the earliest converted
loan's first valuation date.

The downgrade takes the entries out, restores ``valuations`` with one row per
entry (its date, and the register balance on that date before the entry is
removed, which is the valuation's value unless rows were backdated since). It
cannot restore, and does not try to: a valuation equal to
the register on its date (no entry was needed), property's and other types'
valuation rows, each row's ``source`` and ``created_at``, and rows posted after
the upgrade by the feed or by hand, which stay as entries.
"""

from datetime import date
from decimal import Decimal

import sqlalchemy as sa
from alembic import op
from sqlalchemy.orm import Session

revision = "0093"
down_revision = "0092"
branch_labels = None
depends_on = None

REFERENCE_PREFIX = "migration-0093:"

_ZONE = """COALESCE(
    (SELECT s.value #>> '{}' FROM app_settings s
      WHERE s.key = 'timezone' AND jsonb_typeof(s.value) = 'string'),
    (SELECT c.env_timezone FROM ledger_clock c),
    'UTC')"""

# A loan's live rows (chain heads), pending and posted, summed per date:
# reconciliation.ledger_balances' pending-inclusive basis.
_ROWS = sa.text(
    """
SELECT t.date, SUM(p.amount)
FROM postings p
JOIN transactions t ON t.id = p.transaction_id
WHERE p.account_id = :a
  AND t.status IN ('pending', 'posted')
  AND NOT EXISTS (SELECT 1 FROM transactions x WHERE x.reverses_id = t.id)
GROUP BY t.date
ORDER BY t.date
"""
)


def conversion(
    rows: list[tuple[date, Decimal]],
    valuations: list[tuple[str, date, Decimal]],
    closed_on: date | None = None,
) -> list[tuple[date, Decimal, str]]:
    """The entries that make a register say what its valuations said.

    ``rows`` are the register's per-date sums, ``valuations`` are
    ``(key, as_of, value)`` in ascending date order, one per date. Returns
    ``(date, amount, key)`` entries: for each valuation, its value less the
    register balance on its date counting the entries before it (none when
    zero); valuations on or after ``closed_on`` are skipped and one entry on
    ``closed_on`` (key ``close``) takes the total back out. Pure, so the
    property tests run it on synthetic data."""
    out: list[tuple[date, Decimal, str]] = []
    put_in = Decimal(0)
    for key, as_of, value in valuations:
        if closed_on is not None and as_of >= closed_on:
            break
        held = sum((amount for on, amount in rows if on <= as_of), Decimal(0)) + put_in
        difference = value - held
        if difference == 0:
            continue
        out.append((as_of, difference, key))
        put_in += difference
    if closed_on is not None and put_in != 0:
        out.append((closed_on, -put_in, "close"))
    return out


def _entry(
    conn: sa.Connection,
    *,
    account: object,
    reval: object,
    currency: str,
    on: date,
    amount: Decimal,
    reference: str,
) -> None:
    tx = conn.execute(
        sa.text(
            "INSERT INTO transactions (date, status, origin) "
            "VALUES (:d, 'posted', 'system') RETURNING id"
        ),
        {"d": on},
    ).scalar_one()
    conn.execute(
        sa.text(
            "INSERT INTO postings (transaction_id, account_id, amount, currency) "
            "VALUES (:t, :a, :x, :c), (:t, :r, :y, :c)"
        ),
        {"t": tx, "a": account, "r": reval, "x": amount, "y": -amount, "c": currency},
    )
    conn.execute(
        sa.text(
            "INSERT INTO asset_value_changes (transaction_id, account_id, reference) "
            "VALUES (:t, :a, :ref)"
        ),
        {"t": tx, "a": account, "ref": reference},
    )


def upgrade() -> None:
    conn = op.get_bind()
    reval = conn.execute(
        sa.text("SELECT id FROM accounts WHERE path = CAST('equity.revaluation' AS ltree)")
    ).scalar_one()
    loans = conn.execute(
        sa.text(
            f"SELECT id, currency, closed_at, (closed_at AT TIME ZONE {_ZONE})::date "
            "FROM accounts WHERE type = 'loan' AND NOT is_virtual ORDER BY id"
        )
    ).all()
    earliest: date | None = None
    for account, currency, closed_at, closed_on in loans:
        valuations = [
            (str(key), as_of, Decimal(value))
            for key, as_of, value in conn.execute(
                sa.text(
                    "SELECT DISTINCT ON (as_of) id, as_of, value FROM valuations "
                    "WHERE account_id = :a ORDER BY as_of, created_at DESC, id DESC"
                ),
                {"a": account},
            )
        ]
        if not valuations:
            continue
        # Its reading changes from its first valuation on even where no entry
        # posts (rows between or after valuations now count), so net worth is
        # re-derived from there.
        first = valuations[0][1]
        earliest = first if earliest is None else min(earliest, first)
        rows = [(on, Decimal(total)) for on, total in conn.execute(_ROWS, {"a": account})]
        entries = conversion(rows, valuations, closed_on)
        # A closed account takes no new posting (0015's guard). These entries
        # are its history before the close, so the stamp is lifted while they
        # are written and put back, unchanged, right after.
        if entries and closed_at is not None:
            conn.execute(
                sa.text("UPDATE accounts SET closed_at = NULL WHERE id = :a"), {"a": account}
            )
        for on, amount, key in entries:
            _entry(
                conn,
                account=account,
                reval=reval,
                currency=currency.strip(),
                on=on,
                amount=amount,
                reference=REFERENCE_PREFIX + (f"close:{account}" if key == "close" else key),
            )
            earliest = on if earliest is None else min(earliest, on)
        if entries and closed_at is not None:
            conn.execute(
                sa.text("UPDATE accounts SET closed_at = :c WHERE id = :a"),
                {"c": closed_at, "a": account},
            )

    op.execute("DROP TABLE valuations;")
    if earliest is not None:
        _rederive(conn, earliest)


def _rederive(conn: sa.Connection, since: date) -> None:
    """Mark the watermark from ``since`` and re-derive running balances with
    the canonical recompute (0017's way); net worth heals on its next consume."""
    from purser import balances

    conn.execute(
        sa.text(
            "UPDATE balance_watermark SET"
            " running_dirty_from = LEAST(COALESCE(running_dirty_from, :d), :d),"
            " networth_dirty_from = LEAST(COALESCE(networth_dirty_from, :d), :d),"
            " updated_at = now()"
        ),
        {"d": since},
    )
    session = Session(bind=conn)
    balances.recompute_running(session)
    session.flush()


def downgrade() -> None:
    conn = op.get_bind()
    op.execute("""
        CREATE TABLE valuations (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id UUID NOT NULL REFERENCES accounts(id),
            as_of DATE NOT NULL,
            value NUMERIC(20,4) NOT NULL,
            source TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX valuations_account ON valuations (account_id, as_of);
    """)
    params = {
        "p": REFERENCE_PREFIX + "%",
        "c": REFERENCE_PREFIX + "close:%",
        "n": len(REFERENCE_PREFIX) + 1,
    }
    # One valuation per converted entry: its date, valued at the register on
    # that date while the entries are still there.
    conn.execute(
        sa.text(
            """
            INSERT INTO valuations (id, account_id, as_of, value, source)
            SELECT CAST(substr(v.reference, :n) AS UUID), v.account_id, t.date,
                   (SELECT COALESCE(SUM(p.amount), 0)
                      FROM postings p JOIN transactions t2 ON t2.id = p.transaction_id
                     WHERE p.account_id = v.account_id AND t2.date <= t.date
                       AND t2.status IN ('pending', 'posted')
                       AND NOT EXISTS (SELECT 1 FROM transactions x
                                        WHERE x.reverses_id = t2.id)),
                   'api'
            FROM asset_value_changes v JOIN transactions t ON t.id = v.transaction_id
            WHERE v.reference LIKE :p AND v.reference NOT LIKE :c
            """
        ),
        params,
    )
    earliest = conn.execute(
        sa.text(
            "SELECT min(t.date) FROM asset_value_changes v "
            "JOIN transactions t ON t.id = v.transaction_id WHERE v.reference LIKE :p"
        ),
        params,
    ).scalar_one()
    # Posted rows are undeletable by trigger; the guards are lifted inside
    # this transaction only, as 0054's downgrade does (deferred constraint
    # events are flushed first: Postgres refuses ALTER TABLE while any are
    # pending).
    guards = (
        ("transactions", "transactions_posted_immutable"),
        ("transactions", "transactions_posted_undeletable"),
        ("postings", "postings_posted_immutable"),
    )
    doomed = "SELECT transaction_id FROM asset_value_changes WHERE reference LIKE :p"
    conn.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    for table, trigger in guards:
        conn.execute(sa.text(f"ALTER TABLE {table} DISABLE TRIGGER {trigger}"))
    conn.execute(
        sa.text(f"UPDATE transactions SET reverses_id = NULL WHERE reverses_id IN ({doomed})"),
        params,
    )
    conn.execute(sa.text(f"DELETE FROM postings WHERE transaction_id IN ({doomed})"), params)
    conn.execute(sa.text(f"DELETE FROM transactions WHERE id IN ({doomed})"), params)
    for table, trigger in guards:
        conn.execute(sa.text(f"ALTER TABLE {table} ENABLE TRIGGER {trigger}"))
    conn.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
    if earliest is not None:
        _rederive(conn, earliest)
