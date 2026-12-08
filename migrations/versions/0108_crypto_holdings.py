"""Crypto holdings: a crypto type on the symbol, quantities and prices to 10
decimal places, Coinbase as a price source (issue #1211, DESIGN decision 239).

1. ``security_settings.kind``: ``security`` (the default) or ``crypto``
   (CHECK). A crypto symbol is priced only by the crypto provider, a
   security never by it. A row of a crypto symbol is not at defaults.
2. Every share quantity and per-share price goes from NUMERIC(20,6) to
   NUMERIC(24,10): the same integer range (|x| < 10^14), ten places instead
   of six (a coin is held to eight). Money stays NUMERIC(20,4). Existing
   values read back equal (1.500000 = 1.5000000000). The columns:
   position_events (quantity, price, gross_quantity, withheld_quantity),
   holdings_snapshots (quantity, price), security_prices.close, lots
   (quantity, basis_per_share), lot_dispositions.quantity, awards
   (granted_quantity, cancelled_quantity, reported_vested_quantity),
   award_vests (quantity, vested_gross, vested_withheld, vested_net,
   vested_fmv), share_movements (quantity, price).
   A wider scale rewrites each table under an ACCESS EXCLUSIVE lock (one
   rewrite per table: one ALTER TABLE per table). The CHECKs on these
   columns are re-validated by the rewrite; no index covers them.
   ``readmodel.v1_holdings_latest`` reads holdings_snapshots.quantity, and a
   column a view reads cannot change type, so the view is dropped and
   created again with 0045's definition: same columns, ``quantity`` now
   NUMERIC(24,10), same grant.
3. ``security_prices.source`` and ``price_answered.source`` take
   ``coinbase``.

The downgrade restores six places and the narrower CHECKs, and refuses
while anything would be lost: a value with more than six places, a crypto
symbol, or a Coinbase close or answered range (restore a pre-upgrade backup
instead).

Revision ID: 0108
Revises: 0107
Create Date: 2026-12-07

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0108"
down_revision: str | None = "0107"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Every share quantity and per-share price column, per table.
COLUMNS: dict[str, tuple[str, ...]] = {
    "position_events": ("quantity", "price", "gross_quantity", "withheld_quantity"),
    "holdings_snapshots": ("quantity", "price"),
    "security_prices": ("close",),
    "lots": ("quantity", "basis_per_share"),
    "lot_dispositions": ("quantity",),
    "awards": ("granted_quantity", "cancelled_quantity", "reported_vested_quantity"),
    "award_vests": ("quantity", "vested_gross", "vested_withheld", "vested_net", "vested_fmv"),
    "share_movements": ("quantity", "price"),
}

VIEW = """
CREATE VIEW readmodel.v1_holdings_latest AS
SELECT
  l.account_path,
  l.symbol,
  l.as_of,
  l.quantity,
  l.cost_basis,
  (CASE
     WHEN l.source = 'feed' AND l.quantity > 0
          AND (l.market_value IS NULL OR l.market_value = 0)
       THEN CASE WHEN o.value < 1e16 THEN o.value END
     ELSE l.market_value
   END)::numeric(20,4) AS market_value
FROM (
  SELECT DISTINCT ON (h.account_id, h.symbol)
    h.account_id,
    a.path::text AS account_path,
    h.symbol,
    h.as_of,
    h.quantity,
    h.cost_basis,
    h.market_value,
    h.source
  FROM holdings_snapshots h
  JOIN accounts a ON a.id = h.account_id
  -- A set dated after the ledger day (a sale's cash landing later, #498
  -- review) is not in effect yet.
  WHERE h.as_of <= readmodel.ledger_today()
  ORDER BY h.account_id, h.symbol, h.as_of DESC
) l
LEFT JOIN LATERAL (
  -- quantity * close rounded to 4 places, half to even (s is that product
  -- times 10^4; exact numeric arithmetic).
  SELECT (trunc(best.s) + CASE
            WHEN best.s - trunc(best.s) > 0.5 THEN 1
            WHEN best.s - trunc(best.s) < 0.5 THEN 0
            WHEN mod(trunc(best.s), 2) = 0 THEN 0
            ELSE 1
          END) / 10000 AS value
  FROM (
    SELECT l.quantity * p.close * 10000 AS s
    FROM security_prices p
    WHERE l.source = 'feed' AND l.quantity > 0
      AND (l.market_value IS NULL OR l.market_value = 0)
      AND p.symbol = upper(btrim(l.symbol))
      AND p.price_date <= l.as_of
      AND p.close > 0 AND p.close < 1e14
    ORDER BY p.price_date DESC, (p.source <> 'manual'), p.source, p.close
    LIMIT 1
  ) best
) o ON true
ORDER BY l.account_id, l.symbol;
GRANT SELECT ON readmodel.v1_holdings_latest TO purser_read;
"""


def _sources(sources: str) -> str:
    return f"""
ALTER TABLE security_prices DROP CONSTRAINT security_prices_source_values;
ALTER TABLE security_prices ADD CONSTRAINT security_prices_source_values
  CHECK (source IN ('manual', {sources}));
ALTER TABLE price_answered DROP CONSTRAINT price_answered_source_values;
ALTER TABLE price_answered ADD CONSTRAINT price_answered_source_values
  CHECK (source IN ({sources}));
"""


def _retype(numeric: str) -> str:
    return "".join(
        f"ALTER TABLE {table} "
        + ", ".join(f"ALTER COLUMN {c} TYPE {numeric}" for c in columns)
        + ";\n"
        for table, columns in COLUMNS.items()
    )


def _finer_than_six() -> str:
    """A condition true when any column holds a value six places cannot."""
    checks = [
        f"EXISTS (SELECT 1 FROM {table} WHERE "
        + " OR ".join(f"{c} <> round({c}, 6)" for c in columns)
        + ")"
        for table, columns in COLUMNS.items()
    ]
    return " OR ".join(checks)


def upgrade() -> None:
    op.execute(
        """
ALTER TABLE security_settings
  ADD COLUMN kind text NOT NULL DEFAULT 'security',
  ADD CONSTRAINT security_settings_kind_values CHECK (kind IN ('security', 'crypto'));
"""
    )
    op.execute(_sources("'tiingo', 'eodhd', 'coinbase'"))
    op.execute("DROP VIEW readmodel.v1_holdings_latest")
    op.execute(_retype("numeric(24,10)"))
    op.execute(VIEW)


def downgrade() -> None:
    op.execute(
        f"""DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM security_settings WHERE kind = 'crypto')
     OR EXISTS (SELECT 1 FROM security_prices WHERE source = 'coinbase')
     OR EXISTS (SELECT 1 FROM price_answered WHERE source = 'coinbase')
     OR {_finer_than_six()} THEN
    RAISE EXCEPTION 'crypto symbols, Coinbase closes or values finer than six places exist; '
      'restore a pre-upgrade backup to downgrade';
  END IF;
END $$"""
    )
    op.execute(_sources("'tiingo', 'eodhd'"))
    op.execute("DROP VIEW readmodel.v1_holdings_latest")
    op.execute(_retype("numeric(20,6)"))
    op.execute(VIEW)
    op.execute(
        "ALTER TABLE security_settings DROP CONSTRAINT security_settings_kind_values, "
        "DROP COLUMN kind"
    )
