# Purser — Design Document

**The privately hosted finance back-end, designed for use by your personal AI Agent.**

Purser is mostly headless: your personal AI agent handles day-to-day work
through MCP or REST, and a web UI provides administrative controls. Purser
stores financial records, performs calculations and exposes tools and context.
It is an AI enablement engine, not an AI. The core requires no AI subscription;
the optional model integration for categorization is off by default.
Users choose their agent's access scopes and disclosure defaults.

This document is ground truth for v1.0. Implementation tracking: issue #14.

---

## 1. Design principles

1. **Agent-first interfaces.** MCP + REST are the primary interfaces; the web UI
   is administrative only. Tool ergonomics are the product: every aggregate
   question should be answerable in one tool call, in a compact response.
   **Financial computation server-side, interpretation normally client-side.**
   Optional server-side AI categorization follows its configured controls
   (a confidence floor among them); the core works with AI disabled. An agent must
   never need to sum rows in-context to answer an aggregate question.
2. **Balanced postings and correction history.** Double-entry core behind a flat API.
   Postings per transaction sum to zero per currency — enforced in the app
   layer with a database trigger as backstop. Posted transactions are
   immutable; corrections are linked reversals.
3. **Retain source records.** Every SimpleFIN payload is archived append-only,
   verbatim, before ledger processing. Imported rows link to their source
   records; manual entries and later corrections have their own audit history.
4. **The agent is the user's own.** It acts with the user's authority, and
   Purser makes every write attributable and reversible and every disclosure
   the agent's explicit choice. A user should be able to hand an agent their
   finances with scoped access, a full read and mutation audit, and immutable
   posted rows corrected by linked reversals. Proposing is a choice the agent
   makes per call when it acts on its own
   initiative (#436, decision 90). Being asked before a consequential write
   is a choice the person makes in settings, off by default, never a
   ceiling on a token (#722, decision 151).
5. **Match expected and imported transactions.** Expected transactions (manual entries
   and schedule instances) reconcile against imported reality. The posted
   amount always wins; the variance is recorded and useful.
6. **Optional AI, BYO provider.** The core is fully functional with AI disabled.
   Model output carries provenance and is attributed and reversible like any
   agent write; what is the user's to decide (activating a rule, a memory, a
   detected schedule) stays a draft or a suggestion.
7. **Share the reporting data.** The SPA includes a forecast chart and MCP
   clients can render widgets. A stable read schema and shipped Grafana
   templates support broader reporting outside the app.

## 2. System architecture

- **Language/framework:** Python. FastAPI + SQLAlchemy 2.x + Pydantic v2.
- **One image, multiple roles:** `purser serve` (API + MCP + static frontend +
  in-process APScheduler), `purser worker` (sync/matching/forecast jobs only),
  `purser migrate`. Default deployment runs `serve` alone; the worker split is
  optional and uses the same image, with `PURSER_DISABLE_SCHEDULER` on the API
  so exactly one scheduler runs (the Helm chart sets it when its worker is
  enabled, issue #160).
- **Datastore:** PostgreSQL only. Relational ledger + append-only JSONB raw
  feed in the same database. Alembic migrations, run on startup by every role
  under a session-level Postgres advisory lock held on the upgrade's own
  connection, so roles starting together upgrade once (issue #215). Extensions:
  `ltree` (category paths), `pgcrypto` (uuid). Amounts are `NUMERIC(20,4)` —
  never floats.
- **Topology (default):** two containers — `purser` + `postgres` — via
  `docker compose up`. Release images are built natively for linux/amd64 and
  linux/arm64 (#426); the published arm64 image is verified on Apple Silicon
  (an Apple M1 with Colima and Docker, 2026-10-28). Native macOS installation is
  not supported. The retained Helm chart is experimental.
- **Releases:** calendar versions `YYYY.M.PATCH` with no zero padding (also
  valid semver and PEP 440), starting at 2026.10.0, which follows 0.18.0. One
  version is carried by `pyproject.toml`, `purser.__version__`, the chart's
  `appVersion` and the compose files' image; the tag is `v<version>` and so is
  the image tag (`ghcr.io/mlamoure/purser:v<version>`, linux/amd64 +
  linux/arm64). Setup downloads `docker-compose.yml` from the release tag and
  pulls the image it names; nothing is built on the host (2026.10.1, #427). The
  file keeps a `build:` section, so a source clone can still build locally.
- **MCP:** standalone FastMCP 4 (on the official SDK v2), streamable HTTP, served
  from the same process, authenticated with the same scoped tokens as REST
  (decision 58).
- **Frontend:** Vite + React + TypeScript static SPA (shadcn/ui + Tailwind,
  TanStack Query, OpenAPI-generated TS client), built at image build time and
  served by FastAPI. No Node in the production image. The SPA consumes the
  same public REST API agents use — no private admin endpoints.
- **Feed paths:** two, chosen per account — Connect (aggregator → SimpleFIN
  Bridge, background sync) and manual QIF import (the user downloads files
  from their bank). Both terminate at the same raw-first pipeline (§7).
- **Currency:** ISO 4217 code on every amount and account from day one.
  v1 behavior is USD-only (no FX, no conversion); reporting tools take a
  `currency` param defaulting to USD. A transaction is single-currency: a
  category leg carries its real leg's currency, so a category of another
  currency is refused (`ledger.check_category_currency`) at create and on
  every recategorize path — an in-place edit, a posted correction, a
  transfer converted back to a category, and the categorize pass — and the
  automated passes (categorize, rule apply-history) skip such a target
  rather than fail on it (#361).
- **Time: instants are UTC, the ledger day follows the household time zone**
  (issue #471, decision 105). Timestamps — audit `at`, `fetched_at`,
  `created_at`, token and session expiry — are `TIMESTAMPTZ` written as UTC.
  Every calendar-day decision ("today" for schedules and their default anchor,
  overdue and next-due, matching's aging and `bill.late`, suggestions and
  snoozes, recurrence detection, the digest's week of bills, net worth and
  balance defaults, reconciliation's "not in the
  future", holdings and price staleness, feed staleness, the day an account
  closed) reads one helper, `purser.clock.ledger_today()` (an instant becomes a
  day through `clock.ledger_date()`): the calendar date in the `timezone`
  setting, an IANA name, env `PURSER_TIMEZONE` + runtime override, default
  `UTC` so an existing install keeps its day. Nothing derives a day from the
  host's local zone. The scheduler's job times stay in UTC, except the daily
  SimpleFIN sync time, a household clock time (decision 111). Two things keep the
  UTC frame on purpose: dates of imported rows (a SimpleFIN epoch's UTC date,
  and a fetch's UTC day for its snapshots; existing rows are never re-dated),
  and the SimpleFIN fetch window, whose bounds are epoch seconds at UTC
  midnight and whose 90-day reach counts back from now. The readmodel computes
  the same day in SQL (`readmodel.ledger_today()`, §3.1).

## 3. Data model

Groups: identity (`users`, `api_tokens`) · feed (`connections`, `raw_fetches`) ·
ledger (`accounts`, `payees`, `transactions`, `postings`, `schedules`,
`matches`) · snapshots (`holdings_snapshots`, `valuations`; manually tracked
holdings: `positions`, `position_events`, `security_prices`; their lots and
awards: `lots`, `lot_dispositions`, `holdings_captures`, `awards`,
`award_vests`) · budgets (`budgets`, `budget_lines`, §3.8) · platform
(`events`, `webhook_subscriptions`, `event_subscriptions`, `audit_log`,
`audit_receipts`).

### 3.1 DDL sketch (authoritative shapes; Alembic owns the real thing)

```sql
CREATE TABLE users (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  email         TEXT NOT NULL,                         -- stored as entered
  display_name  TEXT,
  role          TEXT NOT NULL DEFAULT 'member',        -- member | admin
  oidc_issuer   TEXT,          -- 0041: the SSO link is (issuer, subject); issuer kept
                               --   without a trailing slash; NULL = unlinked, or a
                               --   legacy link the next sign-in attributes (§9)
  oidc_subject  TEXT,                                  -- NULL for local auth
  password_hash TEXT,                                  -- NULL for OIDC-only
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT users_oidc_issuer_needs_subject
    CHECK (oidc_issuer IS NULL OR oidc_subject IS NOT NULL)
);
-- 0041 (#429): emails are unique regardless of case; every lookup is lower() = lower().
CREATE UNIQUE INDEX users_email_lower_key ON users (lower(email));
CREATE UNIQUE INDEX users_oidc_identity_key ON users (oidc_issuer, oidc_subject)
  WHERE oidc_issuer IS NOT NULL;
CREATE UNIQUE INDEX users_oidc_legacy_subject_key ON users (oidc_subject)
  WHERE oidc_issuer IS NULL AND oidc_subject IS NOT NULL;

CREATE TABLE api_tokens (
  id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id      UUID NOT NULL REFERENCES users(id),
  name         TEXT NOT NULL,
  kind         TEXT NOT NULL DEFAULT 'api'
               CHECK (kind IN ('session', 'api')),  -- server-controlled; only login paths mint 'session'
  token_hash   TEXT NOT NULL,
  scopes       TEXT[] NOT NULL,   -- read | write | admin (0037: propose/commit -> write;
                                  --   0038: read:redacted -> read)
  expires_at   TIMESTAMPTZ,
  last_used_at TIMESTAMPTZ,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  integration_id UUID,       -- 0049: stable across explicitly linked credential replacements
  authorization_enc BYTEA   -- encrypted original grant: actor, time, scopes, replaced token
);

CREATE TABLE app_settings (        -- admin-editable runtime config (issue #102)
  key        TEXT PRIMARY KEY,     -- curated registry: purser/appsettings.py
  value      JSONB,                -- non-secret values (JSON null = explicit null override)
  value_enc  BYTEA,                -- Fernet over the JSON encoding (secret keys)
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_by UUID REFERENCES api_tokens(id),
  CONSTRAINT app_settings_value_shape CHECK ((value IS NULL) <> (value_enc IS NULL))
);

CREATE TABLE ledger_clock (        -- the env time zone, for SQL (0044, #471, decision 105)
  singleton     BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
  env_timezone  TEXT NOT NULL DEFAULT 'UTC',  -- PURSER_TIMEZONE of the running
                                    --   instance; every serve/worker/migrate rewrites it
                                    --   after the upgrade (not audited: deployment
                                    --   config, nothing a user wrote)
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- readmodel.ledger_today() (SECURITY DEFINER, STABLE): now() in the
-- app_settings 'timezone' override, else ledger_clock.env_timezone, else UTC,
-- as a date. purser_read may EXECUTE it; it needs no grant on app_settings.

CREATE TABLE connections (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  provider       TEXT NOT NULL DEFAULT 'simplefin',
  -- Encrypted at rest. Nullable since 0006/0008 for the retired
  -- provider='direct' rows; 0010 purged those rows (decision 25), but the
  -- column stays nullable to avoid schema churn.
  access_url_enc BYTEA,
  status         TEXT NOT NULL DEFAULT 'active',
  last_fetch_at  TIMESTAMPTZ,
  -- Historical backfill (issue #126, migration 0014). raw_fetches archives the
  -- payload but NOT the request params, so "how far back have we asked" is
  -- unrecoverable from the archive — these two carry it. backfill_cursor is the
  -- oldest start-date fetched so far (NULL until the first backfill run derives
  -- it from the first sync's window); backfill_complete latches once history is
  -- exhausted. last_fetch_at is deliberately NOT reused (it drives the forward
  -- incremental-sync window; backfill must never move it).
  backfill_cursor   DATE,
  backfill_complete BOOLEAN NOT NULL DEFAULT false,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Feed accounts an admin chose not to track (issue #560, migration 0052,
-- decision 112): the same account delivered through a second bank login, or
-- one that does not belong in the ledger. Reporting only; mapping the
-- account removes its row.
CREATE TABLE ignored_feed_accounts (
  connection_id UUID NOT NULL REFERENCES connections(id) ON DELETE CASCADE,
  external_id   TEXT NOT NULL,
  ignored_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (connection_id, external_id)
);

CREATE TABLE raw_fetches (          -- APPEND-ONLY. Never UPDATE, never DELETE.
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  connection_id UUID REFERENCES connections(id),  -- NULL for manual uploads
  fetched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  content_hash  TEXT NOT NULL,    -- SHA-256 over the canonical PLAINTEXT
  payload_enc   BYTEA NOT NULL,   -- Fernet over that same plaintext (§9):
                                  -- sort_keys JSON for feed fetches, the
                                  -- verbatim file for QIF/CSV uploads
  -- Manual imports are raw-first too (issue #127, migration 0023, decision 53)
  source        TEXT NOT NULL DEFAULT 'simplefin'
                CHECK (source IN ('simplefin', 'qif', 'csv', 'capture')),
                -- 'capture' (0046, decision 107): a bulk lot or award capture,
                -- archived verbatim (canonical JSON) before it is applied
  CONSTRAINT raw_fetches_source_connection
    CHECK ((source = 'simplefin') = (connection_id IS NOT NULL))
);

CREATE TABLE encryption_canary (  -- single row: binds PURSER_ENCRYPTION_KEY
  id                  BOOLEAN PRIMARY KEY DEFAULT true CHECK (id),
  sentinel_enc        BYTEA NOT NULL,        -- decrypted at every startup
  key_fingerprint     TEXT NOT NULL,         -- for mismatch error messages
  key_acknowledged_at TIMESTAMPTZ,           -- wizard "I recorded my key"
  created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE encryption_keys (    -- wrapped DEKs for the narrative layer (#137)
  purpose    TEXT PRIMARY KEY,    -- 'blind_index' | 'content_hash' | 'payee_ref' (0038, #437)
  key_enc    BYTEA NOT NULL,      -- random 32-byte HMAC key, Fernet-wrapped
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Loaded lazily + cached (purser.crypto). Rotation re-wraps these rows in
-- place, so their unwrapped plaintext — and every name_bidx / content_hash /
-- payee reference derived from them — stays byte-identical (decision 36).
-- payee_ref keys the references agents receive in place of payee names
-- (`py_` + lowercase base32 of HMAC(payee_ref, payee id), first 10 chars;
-- decision 91), so an agent's memory of a reference survives rotate-key.

CREATE TABLE accounts (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  parent_id     UUID REFERENCES accounts(id),
  name          TEXT NOT NULL,
  type          TEXT NOT NULL,
    -- checking | savings | cash | credit_card | brokerage | property | loan
    -- | category_expense | category_income
    -- | equity (a system virtual account, never a category: 0043, decision 103)
    -- CHECK accounts_type_check names them all; accounts_equity_virtual keeps
    -- equity virtual
  is_virtual    BOOLEAN NOT NULL DEFAULT false,   -- true for categories and system accounts
  path          LTREE NOT NULL,                   -- e.g. expenses.dining.coffee
  description   TEXT,                             -- categories: classifier-oriented (0012)
  currency      CHAR(3) NOT NULL DEFAULT 'USD',
  external_id   TEXT,                             -- SimpleFIN account id
  connection_id UUID REFERENCES connections(id),
  min_balance   NUMERIC(20,4),                    -- shortfall threshold
  statement_close_day SMALLINT CHECK (statement_close_day BETWEEN 1 AND 31),
                                                  -- credit cards only (CHECK): the day the
                                                  -- statement closes; a day past the
                                                  -- month's end = its last day (#674,
                                                  -- decision 136, migration 0063)
  feed_start    DATE,                             -- feed sync-from: importer skips feed
                                                  -- rows dated before it (§7.1, decision 40)
  feed_invert   BOOLEAN NOT NULL DEFAULT false,   -- importer negates feed amounts, post-
                                                  -- hash (§7.1, decision 43)
  drift_basis_override TEXT,                      -- drift-basis pin: 'posted_only' |
                                                  -- 'pending_inclusive'; NULL = learned
                                                  -- (§7.3, decision 83)
  holdings_source TEXT NOT NULL DEFAULT 'feed',   -- 'feed' | 'manual': where a brokerage
                                                  -- account's holdings come from (§8,
                                                  -- decision 88); admin-set
  holdings_source_changed_at TIMESTAMPTZ,         -- when holdings_source last changed;
                                                  -- NULL until it first does (§7.1, §8)
  manual_period_open BOOLEAN NOT NULL DEFAULT false, -- a manual period waits to be
                                                  -- ended by the importer (§7.1, §8)
  feed_balance_is_cash BOOLEAN NOT NULL DEFAULT false,
                                                  -- the feed balance of a manual brokerage
                                                  -- account is its CASH: the drift check
                                                  -- compares it (§7.3, decision 103); admin-set
  balance_true_up BOOLEAN NOT NULL DEFAULT false, -- 0058: after each sync, put a feed-holdings
                                                  -- brokerage account's cash in step with the
                                                  -- broker's balance less its holdings (§7.4,
                                                  -- decision 119); on for every such account
                                                  -- (create_account, 0058's backfill), write scope
  hidden_at     TIMESTAMPTZ,                      -- display-only hide (0.6.0, §3.4)
  closed_at     TIMESTAMPTZ,                      -- read-only close (0.6.0, §3.4)
  reconciled_through DATE,                        -- latest reconciled date (§3.7, decision 61);
                                                  -- never served without its live check
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- Lifecycle timestamps are real-accounts-only; categories never hide/close.
  CONSTRAINT accounts_virtual_lifecycle_null
    CHECK (NOT is_virtual OR (hidden_at IS NULL AND closed_at IS NULL)),
  -- Feed sync-from is real-accounts-only too; categories have no feed (0018).
  CONSTRAINT accounts_virtual_feed_start_null
    CHECK (NOT is_virtual OR feed_start IS NULL),
  -- Feed sign inversion likewise (0019).
  CONSTRAINT accounts_virtual_feed_invert_false
    CHECK (NOT is_virtual OR NOT feed_invert),
  -- The drift-basis pin speaks the drift check's vocabulary, real accounts
  -- only (0033); the service also refuses it off the drift-checked types.
  CONSTRAINT accounts_drift_basis_override_values
    CHECK (drift_basis_override IN ('posted_only', 'pending_inclusive')),
  CONSTRAINT accounts_virtual_drift_basis_override_null
    CHECK (NOT is_virtual OR drift_basis_override IS NULL),
  -- Categories never reconcile (0028).
  CONSTRAINT accounts_virtual_reconciled_null
    CHECK (NOT is_virtual OR reconciled_through IS NULL),
  -- Holdings source (0036): brokerage only, so categories are covered too.
  CONSTRAINT accounts_holdings_source_values
    CHECK (holdings_source IN ('feed', 'manual')),
  CONSTRAINT accounts_holdings_source_brokerage
    CHECK (holdings_source = 'feed' OR type = 'brokerage'),
  -- The cash opt-in exists only with manual holdings (0043).
  CONSTRAINT accounts_feed_balance_is_cash_manual
    CHECK (NOT feed_balance_is_cash OR (type = 'brokerage' AND holdings_source = 'manual')),
  -- The balance true-up exists only with feed holdings (0058): a switch to
  -- manual clears it, a switch back to the feed turns it on again.
  CONSTRAINT accounts_balance_true_up_feed_brokerage
    CHECK (NOT balance_true_up OR (type = 'brokerage' AND holdings_source = 'feed'))
);
-- Seeded by 0043: equity.securities (type equity, virtual), the other side of
-- every securities trade's cash; the service recreates it if it is missing.
-- Seeded by 0054: equity.revaluation (type equity, virtual), the other side of
-- every change in a hand-valued asset's value (decision 113); likewise.
-- Seeded by 0055: equity.capital, the other side of money put into an asset
-- that no tracked account paid (decision 114); likewise.
-- accounts.secured_by_id UUID REFERENCES accounts(id) (0055, decision 114): on
-- a loan, the property account that secures it (service-checked: loan ->
-- property); the delete-account CLI clears links to a deleted asset.
CREATE INDEX accounts_path_gist ON accounts USING GIST (path);
-- One ledger account per (connection, external id) — feed idempotency backstop.
CREATE UNIQUE INDEX accounts_connection_external_uniq
  ON accounts (connection_id, external_id) WHERE external_id IS NOT NULL;
-- Backstop for the read-only chokepoint: no INSERT of a posting may land on a
-- closed account (BEFORE INSERT trigger postings_closed_account_guard, §3.4).

CREATE TABLE payees (             -- name encrypted (#137)
  id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name_enc   BYTEA NOT NULL,       -- Fernet over the payee name (ORM attr: name)
  name_bidx  TEXT NOT NULL,        -- blind index: HMAC(bidx_key, normalize_payee(name))
  -- Payee ALIASING (0.14.0, #174): a retroactive `rename` rule re-points the
  -- payee ENTITY, never transactions.payee_id — migration 0005's allow-list
  -- makes that column immutable on posted rows, which is exactly the history
  -- a rename wants to consolidate. Reads resolve through the chain (bounded
  -- depth, cycles rejected) and payee_memory aggregates over the resolved id,
  -- so consolidation strengthens memory retroactively. Reversible: clear it.
  merged_into_id UUID REFERENCES payees(id)
);
-- name_bidx REPLACES the old plaintext normalized_name (leaving it plaintext
-- would leak what name_enc hides). resolve_payee, the register payee filter,
-- and schedule detection resolve payee identity by equality on this index.
CREATE INDEX payees_name_bidx ON payees (name_bidx);

CREATE TABLE transactions (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  date            DATE NOT NULL,
  payee_id        UUID REFERENCES payees(id),
  description_enc BYTEA,         -- Fernet over the description (ORM attr: description; #137)
  status          TEXT NOT NULL DEFAULT 'pending',
    -- expected | pending | posted | void
  origin          TEXT NOT NULL,
    -- import | agent | human | rule | system
  content_hash    TEXT,          -- dedup key; keyed HMAC (#137); UNIQUE per source account (partial idx)
  schedule_id     UUID REFERENCES schedules(id),   -- set for expected instances
  occurrence_date DATE,          -- the rule slot an instance fills (#231, decision 55):
                                 --   materialization is idempotent on (schedule_id,
                                 --   occurrence_date) across every status; a user skip
                                 --   keeps it, a resync void releases it (NULL)
  schedule_pinned_at TIMESTAMPTZ,-- set by a token-bearing edit of an instance: the
                                 --   rule never refreshes/voids a pinned instance
  source_fetch_id UUID REFERENCES raw_fetches(id), -- set for imports
  superseded_by   UUID REFERENCES transactions(id),-- match-wins / merge voids
  reverses_id     UUID REFERENCES transactions(id),-- correction chains
  created_by      UUID REFERENCES api_tokens(id),
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  split_account_id UUID REFERENCES accounts(id)
    -- the split marker (0057, decision 118): set on every split transaction
    --   (and on a split's reversal), naming its OWN account — the real leg
    --   that keeps the bank's amount. Every classifier reads it first: a
    --   split is never a transfer, whatever its postings. 0057 backfilled
    --   decision 87's QIF splits (one real leg, two or more category legs).
);
CREATE INDEX transactions_split_account ON transactions (split_account_id)
  WHERE split_account_id IS NOT NULL;
-- The search text cache's watermark (0062, #141, §9): the rows created since
-- its last look, read before each search.
CREATE INDEX transactions_created_at ON transactions (created_at);
-- A posted row is corrected at most once: only one reversal may point at it
-- (the correction chain continues from the replacement, so legitimate chains
-- always target distinct ids).
CREATE UNIQUE INDEX transactions_reverses_id_uniq
  ON transactions (reverses_id) WHERE reverses_id IS NOT NULL;

-- The lineage walk behind "needs review" (0065, decision 141, §4) steps from
-- a row to the void row it carries on (a pending's posted successor, an
-- unlinked original's clone) by superseded_by.
CREATE INDEX transactions_superseded_by ON transactions (superseded_by)
  WHERE superseded_by IS NOT NULL;
-- (0021's transaction_reviews and its review-scope index were dropped by
-- 0065: whether a row needs review is read from the row, decision 141.)

-- Card statement balances (0.18, #351, §6, decision 80): one per card-payment
-- instance, recorded by a user or an agent (SimpleFIN carries no statement).
-- A side table: it annotates the instance, whose amount moves through the
-- ordinary transfer edit. Goes with its transaction
-- (CASCADE) and with reset_instance; release_settlement copies it onto a clone.
CREATE TABLE instance_statements (
  transaction_id    UUID PRIMARY KEY REFERENCES transactions(id) ON DELETE CASCADE,
  statement_balance NUMERIC(20,4) NOT NULL CHECK (statement_balance > 0),
    -- as printed: the amount owed
  statement_date    DATE,         -- the closing date, when known
  minimum_due       NUMERIC(20,4) CHECK (minimum_due >= 0 AND minimum_due <= statement_balance),
    -- the statement's minimum payment, when recorded (#674, migration 0063)
  source            TEXT NOT NULL CHECK (source IN ('human','agent')),
    -- the recording token's kind (session = human); 'feed' joins only
    -- when a provider supplies statements
  recorded_by       UUID REFERENCES api_tokens(id),
  recorded_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Occurrence certainty (#512, migration 0047; amounts stay on postings).
CREATE TABLE instance_certainty (
  transaction_id UUID PRIMARY KEY REFERENCES transactions(id) ON DELETE CASCADE,
  schedule_id UUID NOT NULL REFERENCES schedules(id),
  occurrence_date DATE NOT NULL,  -- retained even when a transaction releases its slot
  original_amount NUMERIC(20,4) NOT NULL,
  original_date DATE NOT NULL,
  original_amount_basis TEXT NOT NULL,
  original_date_basis TEXT NOT NULL, -- fixed | estimated
  original_window JSONB,           -- method's observation count/date window and as-of
  original_backfilled BOOLEAN NOT NULL DEFAULT false,
  original_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  history_enc BYTEA,               -- encrypted superseded evidence and actor/time
  amount_overridden BOOLEAN,      -- NULL = pre-518 legacy; false = certainty-only evidence
  amount_state TEXT,              -- NULL (rule-derived) | estimated | confirmed
  amount_value NUMERIC(20,4),
  amount_source TEXT, amount_as_of DATE, amount_note_enc BYTEA,
  amount_set_by UUID REFERENCES api_tokens(id), amount_set_at TIMESTAMPTZ,
  date_state TEXT, date_value DATE,
  date_source TEXT, date_as_of DATE, date_note_enc BYTEA,
  date_set_by UUID REFERENCES api_tokens(id), date_set_at TIMESTAMPTZ
);
-- original_* cannot change (trigger); source/state/value have CHECK constraints.
-- (schedule_id, occurrence_date) is indexed, not unique: unmatch clones keep history.


-- Projected certainty (#518, migration 0048). Metadata only: never a forecast value source.
CREATE TABLE slot_certainty (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(), -- existing ciphertext rotation keyset
  schedule_id UUID NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
  occurrence_date DATE NOT NULL,
  original JSONB NOT NULL,         -- immutable first-retained projection: amount/date/basis/window/as_of
  history_enc BYTEA,               -- encrypted superseded evidence, actors and lifecycle transitions
  materialized_into UUID REFERENCES transactions(id) ON DELETE SET NULL, -- NULL = live slot evidence
  materialized_at TIMESTAMPTZ,      -- last adoption; released with its instance
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  amount_state TEXT, amount_value NUMERIC(20,4),
  amount_source TEXT, amount_as_of DATE, amount_note_enc BYTEA,
  amount_set_by UUID REFERENCES api_tokens(id), amount_set_at TIMESTAMPTZ,
  date_state TEXT, date_value DATE,
  date_source TEXT, date_as_of DATE, date_note_enc BYTEA,
  date_set_by UUID REFERENCES api_tokens(id), date_set_at TIMESTAMPTZ,
  UNIQUE (schedule_id, occurrence_date)
);
-- original is trigger-immutable; dimension state/value/source must be whole;
-- sources/states are constrained, confirmed history is refused, date_value must be its slot.


CREATE TABLE postings (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  transaction_id UUID NOT NULL REFERENCES transactions(id),
  account_id     UUID NOT NULL REFERENCES accounts(id),
  amount         NUMERIC(20,4) NOT NULL,
  currency       CHAR(3) NOT NULL DEFAULT 'USD',
  memo_enc       BYTEA          -- Fernet over the memo (ORM attr: memo; #137)
);
-- Invariants (app layer + trigger backstop):
--   SUM(amount) per (transaction_id, currency) = 0 for status IN (pending, posted)
--   postings of a posted transaction are immutable — INSERT, UPDATE, DELETE,
--   and re-pointing a posting into/out of one are all rejected; the postings
--   created together with the transaction row (same DB transaction,
--   created_at = transaction_timestamp()) are the carve-out that lets a
--   transaction be born posted

CREATE TABLE rules (              -- 0.14.0, #174, migration 0020, decision 46
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  type           TEXT NOT NULL CHECK (type IN ('categorize','rename','transfer_link')),
  state          TEXT NOT NULL DEFAULT 'draft'
                 CHECK (state IN ('draft','active','disabled','archived')),
                 -- created 'draft' unless activate, and a draft NEVER executes:
                 -- load_active() is the only loader and filters state='active'.
                 -- DELETE maps to 'archived' so audit rows stay resolvable.
  priority       INTEGER NOT NULL DEFAULT 100,   -- lower runs first
  -- PREDICATE. Every field optional; the AND of whatever is set; NULL is
  -- unconstrained. STRUCTURED, never regex: it runs at the import chokepoint
  -- (no backtracking DoS), it has to be explainable in an audit row and to
  -- the person reading it, and a regex invites patterns written against raw
  -- bank bytes that normalize_payee / feed_invert / decision 44 move
  -- underneath. Text matching normalizes both sides and is token-boundary
  -- aware, so "chase" cannot match inside "purchase return".
  account_ids    UUID[],                          -- real leg's account must be in this set
  match_field    TEXT CHECK (match_field IN ('payee','description','payee_or_description')),
  match_mode     TEXT CHECK (match_mode IN ('equals','prefix','contains')),
  match_text_enc BYTEA,                           -- Fernet (ORM attr: match_text)
  match_text_bidx TEXT,                           -- blind index over normalize_payee(pattern);
                                                  -- duplicate detection + the equals fast path
  amount_exact   NUMERIC(20,4),
  amount_min     NUMERIC(20,4),
  amount_max     NUMERIC(20,4),
  direction      TEXT CHECK (direction IN ('debit','credit')),
                 -- sign of the real leg AFTER feed_invert (decision 43), so a
                 -- rule is written in the user's sign world, not the bank's
  effective_from DATE,                            -- rows dated strictly before are out of scope
  -- ACTION: exactly one shape per type (rules_action_shape below).
  category_id    UUID REFERENCES accounts(id),
                 -- categorize. MAY reference a virtual account (an ordinary
                 -- category) OR a REAL one — categories are accounts (§3.2),
                 -- so a real target is the deterministic twin of decision 49
                 -- and routes through the same [account] transfer sugar, not
                 -- the leg-swap path. It is the graduation target when the
                 -- classifier keeps identifying the same one-sided transfer.
                 -- Never a system account, except equity.securities
                 -- ("Securities trade", decision 119) on a rule whose
                 -- account_ids is non-empty and names only brokerage accounts
                 -- with feed holdings (service-checked on create and update).
  payee_name_enc BYTEA,                           -- rename: the friendly payee (ORM attr: payee_name)
  pair_account_a UUID REFERENCES accounts(id),    -- transfer_link
  pair_account_b UUID REFERENCES accounts(id),
  window_days    INTEGER,                         -- transfer_link (migration 0029, #210,
                 -- decision 66): the most days apart the pair's two legs may
                 -- post and still link. NULL = the global ±3-day window
                 -- (core.matching.TRANSFER_WINDOW_DAYS); 0 = same-day only;
                 -- capped at 14 (TRANSFER_WINDOW_MAX_DAYS). It widens or
                 -- narrows THIS pair only — every undeclared pair keeps ±3.
  payee_scope_id UUID REFERENCES payees(id),      -- transfer_link (migration 0030, #271,
                 -- decision 67): the pair links only rows where EITHER leg's
                 -- payee is in this payee's ALIAS GROUP, resolved when the rule
                 -- loads (rules.alias_group) — so a rename whose apply-history
                 -- aliases the payee keeps it in scope. NULL = the whole pair.
                 -- Set by accepting a transfer_link suggestion (§6).
  note_enc       BYTEA,                           -- why this rule exists (ORM attr: note)
  memory_id      UUID REFERENCES memories(id),    -- added by migration 0022 (#176); rationale
  applied_count  INTEGER NOT NULL DEFAULT 0,       -- times the rule FIRED (rules.mark_applied):
                 -- +1 per row a categorize/rename rule shaped at import or in a
                 -- categorize pass, +1 per apply-history run, +1 per link (merge
                 -- or absorb) a transfer_link rule made (#314). Previews and the
                 -- activation projection never count; an unlink does not
                 -- decrement. Shown as `applied` (MCP list_rules) / `applied_count`
                 -- (REST); last_applied_at is stamped alongside, not exposed.
  last_applied_at TIMESTAMPTZ,
  created_by     UUID REFERENCES api_tokens(id),  -- user-vs-AI derives from token kind (decision 24)
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT rules_match_shape CHECK (
    (match_field IS NULL) = (match_mode IS NULL)
    AND (match_mode IS NULL) = (match_text_enc IS NULL)),
  CONSTRAINT rules_action_shape CHECK (
    (type='categorize'    AND category_id IS NOT NULL AND payee_name_enc IS NULL
                          AND pair_account_a IS NULL) OR
    (type='rename'        AND payee_name_enc IS NOT NULL AND category_id IS NULL
                          AND pair_account_a IS NULL) OR
    -- A transfer_link rule carries NO text predicate: its account pair IS its
    -- scope. Only amount_exact (compared on abs(), a pair being inherently ±),
    -- effective_from and payee_scope_id (an alias group, never text) may
    -- narrow it, and window_days set its date window.
    (type='transfer_link' AND pair_account_a IS NOT NULL AND pair_account_b IS NOT NULL
                          AND pair_account_a <> pair_account_b
                          AND category_id IS NULL AND payee_name_enc IS NULL
                          AND match_field IS NULL AND account_ids IS NULL
                          AND direction IS NULL AND amount_min IS NULL AND amount_max IS NULL)),
  CONSTRAINT rules_amount_shape CHECK (
    amount_exact IS NULL OR (amount_min IS NULL AND amount_max IS NULL)),
  CONSTRAINT rules_window_shape CHECK (       -- migration 0029; the service and the
    window_days IS NULL                       -- REST/MCP boundaries refuse first (422)
    OR (type = 'transfer_link' AND window_days BETWEEN 0 AND 14)),
  CONSTRAINT rules_payee_scope_shape CHECK (  -- migration 0030; the service refuses first
    payee_scope_id IS NULL OR type = 'transfer_link')
);
-- Evaluation order within a type: (priority, created_at, id), FIRST MATCH WINS.
-- Priority, not most-specific-wins: specificity is a hidden second ranking
-- function whose meaning shifts when an unrelated predicate field is edited,
-- and "why did this rule win" must be answerable by pointing at one row.
-- transfer_link rules are unordered (no conflicting action — set union).
CREATE INDEX rules_eval_order ON rules (state, type, priority, created_at, id);

CREATE TABLE memories (           -- 0.14.x, #176, migration 0022, §3.6
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  text_enc    BYTEA NOT NULL,     -- Fernet (ORM attr: text); ≤500 plaintext chars.
                                  -- No blind index: nothing looks a memory up by
                                  -- text equality — scoping is by FK.
  state       TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('draft','active')),
  pinned      BOOLEAN NOT NULL DEFAULT false,   -- rides along in describe()
  archived_at TIMESTAMPTZ,                      -- soft archive; never served
  created_by  UUID REFERENCES api_tokens(id),   -- NULL = a Purser-authored pass (§11.3)
  updated_by  UUID REFERENCES api_tokens(id),
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT memories_draft_not_pinned   CHECK (state = 'active' OR NOT pinned),
  CONSTRAINT memories_draft_not_archived CHECK (state = 'active' OR archived_at IS NULL)
);
CREATE INDEX memories_serving ON memories (pinned DESC, updated_at DESC)
  WHERE state = 'active' AND archived_at IS NULL;

CREATE TABLE memory_links (
  id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  memory_id  UUID NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
  -- Exactly one target. accounts covers BOTH real accounts and categories
  -- (categories are virtual accounts, §3.2) — no third column needed.
  account_id UUID REFERENCES accounts(id),
  payee_id   UUID REFERENCES payees(id),
  CONSTRAINT memory_links_one_target CHECK ((account_id IS NULL) <> (payee_id IS NULL))
);
CREATE UNIQUE INDEX memory_links_uniq_account ON memory_links (memory_id, account_id)
  WHERE account_id IS NOT NULL;
CREATE UNIQUE INDEX memory_links_uniq_payee   ON memory_links (memory_id, payee_id)
  WHERE payee_id IS NOT NULL;
CREATE INDEX memory_links_account ON memory_links (account_id) WHERE account_id IS NOT NULL;
CREATE INDEX memory_links_payee   ON memory_links (payee_id)   WHERE payee_id IS NOT NULL;

CREATE TABLE schedules (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name_enc        BYTEA NOT NULL,       -- Fernet over the schedule's LABEL (ORM attr: name; #137),
                                         --   derived since #534: memo, else payee, else the
                                         --   transfer counterparty account's name (decision 110)
  memo_enc        BYTEA,                 -- Fernet over the free-text memo (#534, migration 0050)
  account_id      UUID NOT NULL REFERENCES accounts(id),
  payee_id        UUID REFERENCES payees(id), -- who is paid or pays; a flat schedule has one
                                         --   unless it carries a memo (#534)
  category_path   LTREE,                 -- posting template (flat schedules)
  counterparty_account_id UUID REFERENCES accounts(id),
                                         -- the other REAL account of a recurring transfer
                                         --   (#232): instances are two-leg expected transfers;
                                         --   CHECK: never both category_path and counterparty
  rrule           TEXT NOT NULL,         -- RFC 5545; FREQ >= DAILY (sub-daily is 422)
  dtstart         DATE NOT NULL,         -- the RRULE anchor (#231): every expansion counts
                                         --   from it; anchor-sensitive rules never drift
  date_type       TEXT NOT NULL DEFAULT 'fixed', -- fixed | estimated
  amount_type     TEXT NOT NULL,         -- fixed | estimated
  amount          NUMERIC(20,4),
  estimate_basis  TEXT,                  -- last | rolling_avg_3 | rolling_avg_12
                                         --   | counterparty_balance (transfer schedules, #232)
  payment_amount  TEXT,                  -- statement_balance | minimum_due | fixed
                                         --   | current_balance: a card payment sized from
                                         --   its statement cycle (#674, decision 136, 0063)
  later_estimate  TEXT,                  -- statement_average | same_cycle_last_year | fixed
  later_window    SMALLINT,              -- 1..24 statements averaged; NULL = 6
                                         --   CHECK: payment_amount and later_estimate are
                                         --   both set or both NULL, and only on a transfer
  currency        CHAR(3) NOT NULL DEFAULT 'USD',
  next_due        DATE,                  -- cache: earliest live instance (overdue counts),
                                         --   else next rrule occurrence; NULL when paused/ended
  autopost_policy TEXT NOT NULL DEFAULT 'wait_for_match',
    -- auto_post | wait_for_match | reminder_only — stored, not enacted (§11)
  auto_confirm    TEXT NOT NULL DEFAULT 'ask', -- ask | within | any (#705, decision 142):
                                         --   what the matcher does with a bank row for an
                                         --   estimated occurrence (§5)
  auto_confirm_amount  NUMERIC(20,4),    -- within: largest difference, in money (>= 0)
  auto_confirm_percent NUMERIC(5,2),     -- within: largest difference, % of the scheduled
                                         --   amount (0 < x <= 100)
  auto_confirm_days    SMALLINT NOT NULL DEFAULT 3, -- 0..5 (the matcher's date window)
                                         --   CHECK: within <=> a tolerance is set
  on_price_change TEXT NOT NULL DEFAULT 'alert', -- alert | ask | ignore (#715, decision
                                         --   146): a fixed amount posting at a new price (§5)
  source          TEXT NOT NULL,         -- manual | detected | agent — provenance only,
                                         --   never a status (#347): an accepted suggestion
                                         --   is stored 'detected' and is fully active
  status          TEXT NOT NULL DEFAULT 'active',
    -- active | paused | ended (terminal) — CHECK-enforced since 0027;
    -- "proposed" is a SUGGESTION now (#233), never a schedule row
  ended_at        TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE suggestions (            -- the inbox (#233, decision 57)
  id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  kind                    TEXT NOT NULL,       -- schedule | transfer_link (CHECK; 0030,
                                               --   decision 67) | match (0034, decision 86:
                                               --   the mirror of an open match proposal)
                                               --   | transfer_pair (0042, decision 102: a
                                               --   transfer candidate) | split (0057,
                                               --   decision 118: split like last time?)
                                               --   | trade_rule (0058, decision 119: a rule
                                               --   proposed by marking a row a securities
                                               --   trade) | price_change (0069, decision
                                               --   146: a fixed amount's new price)
  status                  TEXT NOT NULL DEFAULT 'open',  -- open | accepted | rejected
                                               --   | withdrawn (0034: closed by the system —
                                               --   its match proposal was rescinded, carried,
                                               --   purged or auto-confirmed; its transfer pair
                                               --   stopped being a candidate or was auto-linked;
                                               --   kept, not deleted)
  fingerprint             TEXT NOT NULL UNIQUE,-- one row per fingerprint, EVER:
                                               --   re-detection upserts the open row,
                                               --   a rejected row is durable suppression;
                                               --   match: plain text, match:slot:<schedule>:
                                               --   <occurrence>:<bank row> or match:tx:<expected>:
                                               --   <bank row> (a re-proposal re-opens it);
                                               --   transfer_pair: plain text, transfer_pair:
                                               --   <low id>:<high id>, the candidate's pair key
                                               --   over the first rows of its correction
                                               --   chains (a correction keeps the card);
                                               --   split: plain text, split:<first row of
                                               --   the bank row's correction chain>;
                                               --   trade_rule: sha256 of the account, the
                                               --   text's blind index and the direction
  source                  TEXT NOT NULL,       -- detected | agent | account_added |
                                               --   confirm (a manual transfer confirm, 0030)
                                               --   | mark (a securities-trade mark, 0058)
  detector                TEXT,
  detector_version        INTEGER,
  confidence              NUMERIC(4,3),        -- deterministic evidence score, 0..1;
                                               --   NULL for transfer_link (a human acted),
                                               --   transfer_pair (nothing scores a candidate)
                                               --   and an agent proposal (unscored);
                                               --   match: the match score
  subject_account_id      UUID REFERENCES accounts(id),  -- transfer_link: the pair, as
  subject_payee_id        UUID REFERENCES payees(id),    --   first confirmed, and the
  counterparty_account_id UUID REFERENCES accounts(id),  --   alias-resolved scope payee;
                                                         --   transfer_pair: the accounts
                                                         --   the money left and reached
  draft_enc               BYTEA NOT NULL,      -- Fernet over the kind's typed draft:
                                               --   ScheduleDraft | TransferLinkDraft | MatchDraft
                                               --   | TransferPairDraft | SplitDraft
                                               --   | TradeRuleDraft
  evidence_enc            BYTEA,               -- Fernet over {occurrences, cadence, ...};
                                               --   transfer_link: the confirmed pairs;
                                               --   transfer_pair: the pair;
                                               --   trade_rule: the marked rows;
                                               --   agent: {note} when it left one
  snooze_until            DATE,                -- hidden from the inbox until then; never auto-accepts
  seen_count              INTEGER NOT NULL DEFAULT 1,
  last_seen_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
  decided_at              TIMESTAMPTZ,
  decided_by              UUID REFERENCES api_tokens(id),
  decision_note_enc       BYTEA,
  reject_scope            TEXT,                -- exact | counterparty (never again for this pair)
  result_entity_type      TEXT,                -- what accept produced: schedule | rule | match
                                               --   | transaction (transfer_pair: the merge)
  result_entity_id        UUID,
  created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE matches (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  expected_id UUID NOT NULL REFERENCES transactions(id),
  posted_id   UUID NOT NULL REFERENCES transactions(id),
  score       REAL NOT NULL,
  variance    NUMERIC(20,4),   -- posted - expected
  state       TEXT NOT NULL,   -- proposed | confirmed | rejected
  decided_by  UUID REFERENCES api_tokens(id),
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  decided_at  TIMESTAMPTZ,     -- confirmed or rejected at (#705); NULL while proposed
  auto_rule   TEXT,            -- within | any: the schedule rule that confirmed it
                               --   (decision 142); NULL otherwise
  review_reason TEXT           -- why it was proposed, not confirmed: estimate | ambiguous
                               --   | payee | difference | price_changed (decision 146), or
                               --   returned (a person sent it back)
);
-- "Confirmed automatically" reads recent rule confirmations.
CREATE INDEX matches_auto_rule_decided ON matches (decided_at) WHERE auto_rule IS NOT NULL;
-- At most one live (proposed/confirmed) match per side; confirming a match
-- rescinds (rejects) competing proposals on either side first.
CREATE UNIQUE INDEX matches_posted_live_uniq
  ON matches (posted_id) WHERE state IN ('proposed', 'confirmed');
CREATE UNIQUE INDEX matches_expected_live_uniq
  ON matches (expected_id) WHERE state IN ('proposed', 'confirmed');

CREATE TABLE holdings_snapshots (
  id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id   UUID NOT NULL REFERENCES accounts(id),
  as_of        DATE NOT NULL,
  symbol       TEXT NOT NULL,
  quantity     NUMERIC(20,6),
  cost_basis   NUMERIC(20,4),
  market_value NUMERIC(20,4),   -- NULL on a manual row = no price (adds nothing)
  lot_id       UUID,            -- v2 hedge; always NULL in v1
  raw_fetch_id UUID REFERENCES raw_fetches(id),
  -- Manually tracked holdings (0036, decision 88): 'feed' rows come from
  -- SimpleFIN; 'manual' rows are the projection of a position's events and
  -- prices, one per (account, as_of, position), carrying the close used, plus
  -- the zero rows (tombstones) that end a manual period (§8). At most one row
  -- per (account, as_of, symbol).
  source       TEXT NOT NULL DEFAULT 'feed' CHECK (source IN ('feed', 'manual')),
  position_id  UUID REFERENCES positions(id),
  price        NUMERIC(20,6),   -- manual rows: the close the value uses
  price_as_of  DATE,            -- manual rows: that close's date (staleness on read)
  in_transit   NUMERIC(20,4),   -- 0043, decision 104: manual rows only (CHECK
                                -- holdings_in_transit_manual): a trade's cash not
                                -- yet on the account that day, inside market_value
  CONSTRAINT holdings_manual_has_position
    CHECK ((source = 'manual') = (position_id IS NOT NULL))
);
CREATE UNIQUE INDEX holdings_manual_uniq
  ON holdings_snapshots (account_id, as_of, position_id) WHERE source = 'manual';
-- + INDEX holdings_feed_symbol (symbol, as_of) WHERE source = 'feed': feed-implied prices

-- One symbol held in one manually tracked brokerage account (0036, decision 88).
CREATE TABLE positions (
  id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id UUID NOT NULL REFERENCES accounts(id),
  symbol     TEXT NOT NULL,     -- upper-case ticker, plaintext like holdings_snapshots.symbol
  name       TEXT,
  opened_on  DATE NOT NULL,     -- the earliest event date (reversals never move it later)
  closed_at  TIMESTAMPTZ,       -- set only while it holds nothing; then read-only
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT positions_symbol_format CHECK (symbol ~ '^[A-Z0-9][A-Z0-9.-]{0,14}$')
);
CREATE UNIQUE INDEX positions_open_symbol_uniq
  ON positions (account_id, symbol) WHERE closed_at IS NULL;

-- APPEND-ONLY (BEFORE UPDATE trigger position_events_immutable, the shape of
-- transactions_posted_guard): a correction is a reversal row, never an edit.
-- Rows go only with their account, through the delete-account CLI.
CREATE TABLE position_events (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  position_id     UUID NOT NULL REFERENCES positions(id),
  occurred_on     DATE NOT NULL,            -- today or earlier (the service refuses a future date)
  kind            TEXT NOT NULL CHECK (kind IN ('set_quantity', 'buy', 'sell',
                                            'vest', 'transfer_out', 'split')),
                                            -- vest / transfer_out: 0046, decision 107;
                                            -- split: 0061, decision 127
  quantity        NUMERIC(20,6) NOT NULL,   -- set_quantity: absolute; buy/sell: the delta (> 0);
                                            -- split: 0
  price           NUMERIC(20,6),            -- per share; buy/sell only
  fees            NUMERIC(20,4),            -- buy/sell only
  cost_basis      NUMERIC(20,4),            -- set_quantity only: the total basis after it
  reverses_id     UUID REFERENCES position_events(id),
  replaces_id     UUID REFERENCES position_events(id),
                                            -- 0040, decision 93: a correction of a reversed
                                            -- event of the same position and date; it takes
                                            -- that event's slot in the day's order. NULL on
                                            -- a reversal (CHECK)
  origin          TEXT NOT NULL CHECK (origin IN ('manual', 'agent', 'import')),
                                            -- session token = manual, any other = agent
  note_enc        BYTEA,                    -- Fernet (ORM attr: note)
  source_note_enc BYTEA,                    -- Fernet (ORM attr: source_note): where it came from
  actor_token_id  UUID REFERENCES api_tokens(id),  -- an attribution anchor (§9 session hygiene)
  created_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                                            -- not now(): events recorded in one transaction
                                            -- keep their order (occurred_on, slot, created_at,
                                            -- id); slot = created_at, or the replaced event's
                                            -- slot (0040, decision 93)
  -- A trade's cash (0043, decision 103):
  proceeds_to     TEXT,                     -- sells: 'cash' | 'none'
  funded_from     TEXT,                     -- buys: 'cash' | 'none'
  settle_on       DATE,                     -- when the cash posts (>= occurred_on;
                                            -- the trade date unless given)
  transaction_id  UUID REFERENCES transactions(id),
                                            -- the cash row (posted by Purser against
                                            -- equity.securities, or a linked row); on a
                                            -- reversal row, the row that undid it
  -- A vest (0046, decision 107): quantity is the NET shares delivered,
  -- price the fair market value per share; CHECK position_events_vest_shape
  -- keeps both columns on vests only, gross = quantity + withheld, no fees.
  gross_quantity    NUMERIC(20,6),
  withheld_quantity NUMERIC(20,6),
  -- transfer_out carries no price and no fees (position_events_transfer_out_shape);
  -- neither new kind moves cash (0043's shape CHECKs keep cash on buys/sells)
  -- A split (0061, decision 127): every share becomes numerator/denominator
  -- shares at the start of occurred_on. CHECK position_events_split_shape: both
  -- terms on splits only, 1..1,000,000, never equal; quantity 0, no price, fees,
  -- basis or cash.
  split_numerator   INTEGER,
  split_denominator INTEGER,
  in_lieu_of        UUID REFERENCES position_events(id)
                                            -- a sell that is a split's cash in lieu of a
                                            -- fractional share (sells only, CHECK
                                            -- position_events_in_lieu_shape); recorded and
                                            -- reversed with the split
  -- + shape CHECKs: quantity >= 0 and > 0 off set_quantity and split; price > 0; fees,
  --   cost_basis >= 0; set_quantity carries no price/fees; buy/sell no cost_basis;
  --   proceeds_to on sells only, funded_from on buys only, settle_on and
  --   transaction_id on buys/sells only
);
CREATE UNIQUE INDEX position_events_reversed_once
  ON position_events (reverses_id) WHERE reverses_id IS NOT NULL;
CREATE UNIQUE INDEX position_events_replaced_once
  ON position_events (replaces_id) WHERE replaces_id IS NOT NULL;
-- One cash-in-lieu sale per split (0061):
CREATE UNIQUE INDEX position_events_in_lieu_once
  ON position_events (in_lieu_of) WHERE in_lieu_of IS NOT NULL;
-- A cash row is the cash of one trade (0043):
CREATE UNIQUE INDEX position_events_transaction_once
  ON position_events (transaction_id) WHERE transaction_id IS NOT NULL AND reverses_id IS NULL;
-- Every event naming a cash row, reversals included (0043): the foreign key's
-- check when a transaction is deleted, and the lookup of a row's trade.
CREATE INDEX position_events_transaction
  ON position_events (transaction_id) WHERE transaction_id IS NOT NULL;

-- Daily closes (0036, decision 89). Feed-implied prices are computed on read
-- from feed snapshots and never stored, so there is no 'feed' source.
CREATE TABLE security_prices (
  symbol     TEXT NOT NULL,     -- same format CHECK as positions.symbol
  price_date DATE NOT NULL,
  close      NUMERIC(20,6) NOT NULL CHECK (close > 0),
  source     TEXT NOT NULL CHECK (source IN ('manual', 'tiingo', 'eodhd')),
                                -- widened when another provider lands (0064)
  fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (symbol, price_date, source)
);

-- The date ranges a provider has answered for good for one symbol (§8,
-- decision 89): closes, or a definitive "nothing" (an empty answer or a
-- not-found for dates at least 3 days old), so such a range is asked for
-- once, and a gap between two answered ranges still is.
CREATE TABLE price_answered (
  symbol     TEXT NOT NULL,          -- same format CHECK as positions.symbol
  source     TEXT NOT NULL CHECK (source IN ('tiingo', 'eodhd')),  -- widen with
                                     -- security_prices.source for a new provider
  answered   DATEMULTIRANGE NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (symbol, source)
);

-- Per-symbol price settings (0064, decision 139): the symbol's ticker as each
-- provider spells it, and whether the providers are skipped for it (never
-- sent to a provider; its closes are entered by hand; the API calls this
-- `skip_providers`, decision 140). Changing a provider's alias deletes that (symbol, provider)'s
-- price_answered row, so the corrected ticker is asked again.
CREATE TABLE security_settings (
  symbol        TEXT PRIMARY KEY,   -- same format CHECK as positions.symbol
  price_by_hand BOOLEAN NOT NULL DEFAULT false,
  aliases       JSONB NOT NULL DEFAULT '{}'
                CHECK (jsonb_typeof(aliases) = 'object'),  -- provider -> ticker
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Lots, captures and awards (0046, decision 107; §8 "Lots, captures and
-- awards"). A sub-ledger of hand-tracked positions: the share count stays the
-- history of position_events; nothing here is read by net worth except the
-- lots' basis, which the projection reports as a lot-tracked position's
-- cost_basis.

-- One applied bulk observation of a broker's lots or awards. APPEND-ONLY
-- (trigger holdings_captures_immutable, UPDATE and DELETE).
CREATE TABLE holdings_captures (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id      UUID NOT NULL REFERENCES accounts(id),
  kind            TEXT NOT NULL CHECK (kind IN ('lots', 'awards')),
  as_of           DATE NOT NULL,          -- the broker's figures are as of this day
  captured_at     TIMESTAMPTZ NOT NULL,   -- when they were read (capture freshness)
  completeness    TEXT NOT NULL CHECK (completeness IN ('complete', 'partial')),
  symbols         TEXT[] NOT NULL,        -- lots: the symbols applied (conflicted ones skipped)
  request_hash    TEXT NOT NULL,          -- keyed hash of the exact request: a retry is a no-op
  content_hash    TEXT NOT NULL,          -- keyed hash of the economic content (no as_of,
                                          -- captured_at, note or row order)
  plan_hash       TEXT NOT NULL,          -- the preview hash it was committed under
  repeat_of       UUID REFERENCES holdings_captures(id),  -- same content as the previous one
  raw_fetch_id    UUID NOT NULL REFERENCES raw_fetches(id), -- the verbatim request (raw-first)
  source_note_enc BYTEA,                  -- Fernet: where it was read
  result_enc      BYTEA NOT NULL,         -- Fernet JSON: counts, skipped symbols, lot ids
  origin          TEXT NOT NULL CHECK (origin IN ('manual', 'agent')),
  actor_token_id  UUID REFERENCES api_tokens(id),
  created_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX holdings_captures_request_once
  ON holdings_captures (account_id, kind, request_hash);

-- A tax lot of one position: opened by exactly one event (a buy with a lot,
-- a vest) or adopted from exactly one capture (lots_one_origin). Never
-- deleted (trigger lots_guard): identity columns are immutable, the
-- reference may be set once, a void is final; basis changes only through
-- the audited service while no live disposition draws on the lot.
CREATE TABLE lots (
  id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  position_id        UUID NOT NULL REFERENCES positions(id),
  acquired_on        DATE NOT NULL,       -- for the term; <= effective_on
  effective_on       DATE NOT NULL,       -- counts from this day (adopted: from its END)
  quantity           NUMERIC(20,6) NOT NULL CHECK (quantity > 0),  -- when it began counting
  basis_per_share    NUMERIC(20,6),       -- both or neither (lots_basis_both_or_neither):
  cost_basis         NUMERIC(20,4),       --   NULL = unknown, never 0 by default
  basis_source       TEXT,                -- per_share | total | both | event
  acquisition        TEXT NOT NULL,       -- buy | rsu_vest | plan_purchase | espp_purchase
                                          -- | transfer_in | drip | gift | unknown
  plan_enc           BYTEA,               -- Fernet plan / source label (narrative)
  plan_bidx          TEXT,                -- HMAC(blind_index DEK, 'lot_plan' + normalized)
  external_ref_enc   BYTEA,               -- Fernet broker lot reference (an account identifier)
  external_ref_bidx  TEXT,                -- HMAC(blind_index DEK, 'lot_ref' + ref)
  ordinal            INTEGER NOT NULL CHECK (ordinal >= 1),
  opened_by_event_id UUID REFERENCES position_events(id),
  capture_id         UUID REFERENCES holdings_captures(id),
  origin             TEXT NOT NULL CHECK (origin IN ('manual', 'agent')),
  actor_token_id     UUID REFERENCES api_tokens(id),
  note_enc           BYTEA,
  voided_at          TIMESTAMPTZ,         -- a voided lot counts for nothing, read-only
  void_note_enc      BYTEA,
  voided_by_token_id UUID REFERENCES api_tokens(id),
  created_at         TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX lots_ref_uniq ON lots (position_id, external_ref_bidx)
  WHERE external_ref_bidx IS NOT NULL AND voided_at IS NULL;
CREATE UNIQUE INDEX lots_natural_uniq
  ON lots (position_id, acquired_on, COALESCE(plan_bidx, ''), ordinal) WHERE voided_at IS NULL;
CREATE UNIQUE INDEX lots_opened_by_once ON lots (opened_by_event_id)
  WHERE opened_by_event_id IS NOT NULL;

-- Shares of one lot (or of the unallocated remainder: lot_id NULL) leaving
-- with one sell / transfer_out event. APPEND-ONLY (trigger
-- lot_dispositions_immutable): a reversed event's rows stay, inert.
CREATE TABLE lot_dispositions (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id      UUID NOT NULL REFERENCES position_events(id),
  position_id   UUID NOT NULL REFERENCES positions(id),
  lot_id        UUID REFERENCES lots(id),
  disposed_on   DATE NOT NULL,
  quantity      NUMERIC(20,6) NOT NULL CHECK (quantity > 0),
  cost_basis    NUMERIC(20,4),            -- NULL: unknown (always for unallocated)
  proceeds      NUMERIC(20,4),            -- NULL: no price (transfer_out, unpriced sale)
  realized_gain NUMERIC(20,4),            -- only with both basis and proceeds
  term          TEXT,                     -- short | long; NULL for unallocated
  method        TEXT NOT NULL,            -- specific | fifo | lifo | hifo
  created_at    TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
-- + UNIQUE (event_id, lot_id) for lots, UNIQUE (event_id) for the unallocated row

-- An equity grant; never read by net worth, balances or the projection.
CREATE TABLE awards (
  id                       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id               UUID NOT NULL REFERENCES accounts(id),
  symbol                   TEXT NOT NULL,   -- same format CHECK as positions.symbol
  grant_ref_enc            BYTEA NOT NULL,  -- Fernet broker grant id (an account identifier)
  grant_ref_bidx           TEXT NOT NULL,   -- HMAC(blind_index DEK, 'award_grant' + ref)
  granted_on               DATE NOT NULL,
  plan_enc                 BYTEA,
  granted_quantity         NUMERIC(20,6) NOT NULL CHECK (granted_quantity > 0),
  cancelled_quantity       NUMERIC(20,6) NOT NULL DEFAULT 0,  -- 0..granted
  reported_vested_quantity NUMERIC(20,6),   -- as the broker last reported it
  reported_as_of           DATE,
  origin TEXT NOT NULL, actor_token_id UUID, note_enc BYTEA, created_at, updated_at
);
CREATE UNIQUE INDEX awards_grant_uniq ON awards (account_id, grant_ref_bidx);

CREATE TABLE award_vests (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  award_id        UUID NOT NULL REFERENCES awards(id),
  vest_date       DATE NOT NULL,
  ordinal         INTEGER NOT NULL DEFAULT 1,
  quantity        NUMERIC(20,6) NOT NULL CHECK (quantity > 0),  -- scheduled units
  status          TEXT NOT NULL,     -- scheduled | vested | forfeited
  vest_event_id   UUID REFERENCES position_events(id),  -- when Purser recorded the vest
  lot_id          UUID REFERENCES lots(id),             -- vested: the lot of its net shares
  vested_gross, vested_withheld, vested_net, vested_fmv NUMERIC(20,6),
  created_at, updated_at
  -- CHECK award_vests_vested_shape: vested <=> gross/withheld/net set, gross =
  -- net + withheld; a lot exactly when vested with net > 0 (a vest whose every
  -- unit was withheld delivered no shares and has no lot)
);
-- + UNIQUE (award_id, vest_date, ordinal); UNIQUE (lot_id); UNIQUE (vest_event_id)

CREATE TABLE valuations (
  id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id UUID NOT NULL REFERENCES accounts(id),
  as_of      DATE NOT NULL,
  value      NUMERIC(20,4) NOT NULL,  -- ledger sign: a liability is negative while owed (decision 71)
  source     TEXT NOT NULL,     -- manual | statement | api
  created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
    -- when recorded (0053, #565): of two rows on one date the later recorded
    -- wins; every reader orders (as_of, created_at, id) newest first
    -- (networth.VALUATION_NEWEST_FIRST). clock_timestamp(), not now(), so rows
    -- written in one transaction keep their order. Backfilled from the
    -- valuation.create audit row, else midnight UTC of as_of (feed rows were
    -- never audited).
);

CREATE TABLE events (              -- durable; subscribers can replay
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  type        TEXT NOT NULL,
    -- transaction.posted | match.proposed | transfer.candidate | bill.late
    -- | variance.threshold | forecast.shortfall | sync.failed
    -- | recurring.price_changed (confirmed-match variance shifted an
    --   estimated schedule's instance amount; payload carries old/new
    --   estimate + delta — 0.2.0, #74)
    -- | balance.drift (post-sync reported-vs-ledger drift, §7.3;
    --   dedup_key = "{account_id}:{delta}" — 0.9.0, #149)
    -- | suggestion.created (dedup_key = fingerprint) | suggestion.decided
    --   (0.16.0, #233; replaces schedule.detected)
    -- | account.reconciled (a statement-balance claim was recorded, §3.7;
    --   payload carries basis, target, ledger balance, adjustment — #268)
    -- | account.balance_adjusted (a brokerage balance true-up, §7.4,
    --   decision 119) | ...
  entity_type TEXT,
  entity_id   UUID,
  payload_enc BYTEA NOT NULL,   -- Fernet over the JSON payload (ORM attr: payload; #137)
  dedup_key   TEXT              -- plaintext structural id lifted out of payload (#137):
);                              --   the once-only emit guards (transfer pair_key,
                                --   forecast shortfall key) filter on it, since a JSONB
                                --   path over ciphertext can't. NULL when there is none.
CREATE INDEX events_dedup_key ON events (dedup_key);

CREATE TABLE webhook_subscriptions (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  url         TEXT NOT NULL,
  event_types TEXT[] NOT NULL,
  secret_enc  BYTEA,
  active      BOOLEAN NOT NULL DEFAULT true,
  -- Fan-out watermark over events.at (issue #219, migration 0024, decision
  -- 54): scans start here; a new subscription (DEFAULT now()) receives no
  -- historical backlog — GET /events replay covers history.
  cursor_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE event_subscriptions (  -- MCP Events webhook subscriptions (#721, migration 0070, decision 150)
  id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  handle                TEXT NOT NULL UNIQUE,   -- the protocol's subscription id: "sub_" + 32 hex of
                                                --   sha256(token, url, event name, canonical arguments)
  token_id              UUID NOT NULL REFERENCES api_tokens(id),  -- the principal that owns it
  event_name            TEXT NOT NULL,          -- a purser/event_catalog.py name
  arguments_enc         BYTEA NOT NULL,         -- Fernet over the arguments (filters, withhold)
  url_enc               BYTEA NOT NULL,         -- Fernet over the callback URL (its path may be a capability)
  origin                TEXT NOT NULL,          -- scheme://host[:port] of the URL: the allowlist check, shown to admins
  callback_key          TEXT NOT NULL,          -- sha256(token, url): the verification cache key
  secret_enc            BYTEA NOT NULL,         -- the client's whsec_ secret
  previous_secret_enc   BYTEA,                  -- the replaced secret, still signing until
  previous_secret_until TIMESTAMPTZ,            --   this instant (15 minutes after a rotation)
  cursor_at             TIMESTAMPTZ NOT NULL,   -- fan-out position on the events (at, id) keyset
  cursor_id             UUID NOT NULL,
  verified_at           TIMESTAMPTZ,            -- callback handshake passed
  expires_at            TIMESTAMPTZ NOT NULL,   -- the lease (refreshBefore); never unlimited
  status                TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'ended')),
  ended_at              TIMESTAMPTZ,
  end_reason            TEXT CHECK (end_reason IN ('unsubscribed', 'expired', 'revoked', 'removed',
                                                   'destination_not_allowed', 'retired', 'faulted')),
                                                -- retired: its event type left the catalog or its
                                                --   arguments no longer fit; faulted: unreadable row
  last_delivery_at      TIMESTAMPTZ,
  last_error            TEXT,                   -- a category: timeout, http_4xx, ... (never a response body)
  failed_since          TIMESTAMPTZ,
  created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
  refreshed_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK ((status = 'active') = (ended_at IS NULL AND end_reason IS NULL))
);
CREATE INDEX event_subscriptions_live ON event_subscriptions (status, expires_at);
CREATE INDEX event_subscriptions_callback ON event_subscriptions (callback_key);

CREATE TABLE webhook_deliveries (   -- per-subscription delivery log + retry state
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  subscription_id UUID REFERENCES webhook_subscriptions(id),   -- an admin webhook's delivery, or
  event_subscription_id UUID REFERENCES event_subscriptions(id),  -- an MCP subscription's (0070);
                                    -- CHECK num_nonnulls(subscription_id, event_subscription_id) = 1
  event_id        UUID NOT NULL REFERENCES events(id),
  status          TEXT NOT NULL DEFAULT 'pending',  -- pending | delivered | failed
  attempts        INT NOT NULL DEFAULT 0,
  next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_attempt_at TIMESTAMPTZ,
  response_status INT,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (subscription_id, event_id)
);
CREATE UNIQUE INDEX webhook_deliveries_event_subscription_event
  ON webhook_deliveries (event_subscription_id, event_id) WHERE event_subscription_id IS NOT NULL;

CREATE TABLE net_worth_daily (      -- materialization of §8's formula (watermark-driven, §3.5)
  as_of       DATE NOT NULL,
  currency    CHAR(3) NOT NULL DEFAULT 'USD',
  assets      NUMERIC(20,4) NOT NULL,
  liabilities NUMERIC(20,4) NOT NULL,
  net_worth   NUMERIC(20,4) NOT NULL,
  computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (as_of, currency)
);

CREATE TABLE account_running_balances (  -- derived (§3.5, decision 37); rebuildable
  account_id     UUID NOT NULL REFERENCES accounts(id),
  transaction_id UUID NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
  date           DATE NOT NULL,           -- ordering-key copies (join-free lookups)
  created_at     TIMESTAMPTZ NOT NULL,
  currency       CHAR(3) NOT NULL DEFAULT 'USD',
  delta          NUMERIC(20,4) NOT NULL,  -- the account's posting sum in the tx
  balance        NUMERIC(20,4) NOT NULL,  -- running balance after this row
  PRIMARY KEY (account_id, transaction_id)
);
-- + INDEX account_running_balances_order_idx (account_id, date, created_at, transaction_id)

CREATE TABLE balance_watermark (    -- singleton dirty-watermark (§3.5, decision 38)
  id                  BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
  running_dirty_from  DATE,        -- consumed at commit (before_commit hook)
  networth_dirty_from DATE,        -- consumed async (networth.consume_watermark)
  updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE asset_details (  -- what a hand-valued asset is (§8, decision 114)
  account_id      UUID PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  kind            TEXT NOT NULL DEFAULT 'other'
                  CHECK (kind IN ('house', 'land', 'car', 'boat', 'rv', 'jewelry', 'art',
                                  'equipment', 'other')),  -- label + icon, no behaviour
  acquired_on     DATE,
  description_enc BYTEA,         -- narrative (an address, a VIN): EncryptedText
  revalue_after_days INT CHECK (revalue_after_days BETWEEN 1 AND 3650),
                                 -- 0056, decision 115: stale after this; NULL = never
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- One row per property account: ledger.create_account adds it; 0055 backfilled
-- existing ones as 'other'.

CREATE TABLE asset_value_changes (  -- retry references of value changes (§8, decision 113)
  transaction_id UUID PRIMARY KEY REFERENCES transactions(id) ON DELETE CASCADE,
  account_id     UUID NOT NULL REFERENCES accounts(id),   -- the property account
  reference      TEXT,          -- caller's retry key: [A-Za-z0-9][A-Za-z0-9._:-]{0,99},
                                -- plaintext by shape (words go in the encrypted note)
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (account_id, reference)  -- a repeated reference posts nothing
);
-- The change itself is the transaction (asset vs equity.revaluation, origin =
-- the actor's, note = its encrypted description); this row exists for every
-- change recorded through the value-change path. Migration 0054's converted
-- valuations reference migration-0054:<valuation id>.

CREATE TABLE brokerage_true_ups (  -- balance true-ups (§7.4, decision 119), 0058
  transaction_id UUID PRIMARY KEY REFERENCES transactions(id) ON DELETE CASCADE,
                                -- the adjustment: account vs equity.securities, posted,
                                -- origin system, dated balance_date
  account_id     UUID NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  raw_fetch_id   UUID NOT NULL REFERENCES raw_fetches(id),  -- the fetch it came from
  balance_date   DATE NOT NULL,
  reported       NUMERIC(20,4) NOT NULL,  -- the broker's balance in that fetch
  holdings_value NUMERIC(20,4) NOT NULL,  -- that fetch's holdings, as the readers value them
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT brokerage_true_ups_once_per_fetch UNIQUE (account_id, raw_fetch_id)
);
-- The register labels a row of this table "Balance adjustment (invested
-- cash)" (TransactionOut.balance_adjustment).

CREATE TABLE account_starting_balances (  -- a starting balance from the bank (§7.5,
                                          -- decision 123), 0059; one per account
  account_id     UUID PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  transaction_id UUID REFERENCES transactions(id) ON DELETE SET NULL,
                                -- the entry as it stands (the head of its correction
                                -- chain): account vs equity.opening_balances, posted,
                                -- origin system; NULL while amount is 0 and none was posted
  raw_fetch_id   UUID NOT NULL REFERENCES raw_fetches(id),  -- the fetch it was derived from
  balance_date   DATE,                    -- the bank's date for that balance, when it gave one
  reported       NUMERIC(20,4) NOT NULL,  -- the bank's balance in that fetch (the feed's sign)
  posted_before  NUMERIC(20,4) NOT NULL,  -- the account's ledger sums over all recorded
  pending_before NUMERIC(20,4) NOT NULL,  -- dates when it was set: posted, and with pendings
  basis          TEXT NOT NULL
                 CHECK (basis IN ('posted_only', 'pending_inclusive')),  -- §7.3's two bases
  horizon        DATE NOT NULL,           -- the earliest row the account then held: rows
                                          -- dated before it are older history
  amount         NUMERIC(20,4) NOT NULL,  -- reported - before(basis) - older history, now
  created_by     UUID REFERENCES api_tokens(id),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- The register labels the entry "Starting balance"
-- (TransactionOut.starting_balance, from its equity.opening_balances leg).

CREATE TABLE account_reconciliations (  -- statement-balance claims (§3.7, decision 61)
  id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id       UUID NOT NULL REFERENCES accounts(id),
  as_of            DATE NOT NULL,          -- the statement date (end of day); never future
  basis            TEXT NOT NULL DEFAULT 'posted'
                   CHECK (basis IN ('posted', 'pending_inclusive')),  -- §7.3's two bases
  target_balance   NUMERIC(20,4) NOT NULL, -- the statement figure in LEDGER sign
  adjustment       NUMERIC(20,4) NOT NULL, -- what was posted to reach it; 0 = already matched
  adjustment_tx_id UUID UNIQUE REFERENCES transactions(id),  -- NULL iff adjustment = 0
  -- A person's or an agent's acceptance of the adjustment (0065, decision
  -- 141): until then, while the adjustment's live row still books to
  -- expenses.reconciliation_adjustments, it needs review (§4). 0065 carried
  -- a review mark on the adjustment's chain into these.
  adjustment_accepted_at TIMESTAMPTZ,
  adjustment_accepted_by UUID REFERENCES api_tokens(id),
  created_by       UUID REFERENCES api_tokens(id),
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- One claim per account and date, whatever the basis: a second basis's
  -- adjustment would move the first's balance too.
  CONSTRAINT account_reconciliations_one_per_date UNIQUE (account_id, as_of),
  CONSTRAINT account_reconciliations_adjustment_shape
    CHECK ((adjustment = 0) = (adjustment_tx_id IS NULL))
);

CREATE TABLE budgets (            -- tracking budgets (§3.8, decision 143), 0067
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name           TEXT NOT NULL,                  -- plain text like accounts.name
  notes          TEXT,
  starts_on      DATE NOT NULL,                  -- monthly lines have no budget before it
  is_active      BOOLEAN NOT NULL DEFAULT false, -- at most one (budgets_one_active)
  archived_at    TIMESTAMPTZ,
  copied_from_id UUID REFERENCES budgets(id) ON DELETE SET NULL,
  created_by     UUID REFERENCES api_tokens(id),
  updated_by     UUID REFERENCES api_tokens(id),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT budgets_name_not_blank CHECK (btrim(name) <> ''),
  CONSTRAINT budgets_starts_on_month CHECK (EXTRACT(DAY FROM starts_on) = 1),
  -- An archived budget is never active.
  CONSTRAINT budgets_archived_inactive CHECK (archived_at IS NULL OR NOT is_active)
);
CREATE UNIQUE INDEX budgets_one_active ON budgets ((true)) WHERE is_active;
-- Unique among unarchived budgets, regardless of case.
CREATE UNIQUE INDEX budgets_name_lower_key ON budgets (lower(name)) WHERE archived_at IS NULL;
-- No currency column: amounts are in the ledger's currency, as
-- spending_summary's are (multi-currency FX stays a non-goal, §13).

CREATE TABLE budget_lines (       -- effective-dated targets: an edit never rewrites a past period
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  budget_id      UUID NOT NULL REFERENCES budgets(id) ON DELETE CASCADE,
  account_id     UUID NOT NULL REFERENCES accounts(id),
                 -- a category (service-checked: category types only, never a
                 -- system account); referencing accounts.id lets real accounts
                 -- be allowed later without a schema change
  effective_from DATE NOT NULL,   -- first of a month; January 1 for a yearly version
  period         TEXT NOT NULL,   -- monthly | yearly
  amount         NUMERIC(20,4),   -- never negative; NULL = the line ends from effective_from
  month_amounts  NUMERIC(20,4)[], -- monthly versions only: 12 per-calendar-month
                                  -- amounts, January first; a NULL element falls
                                  -- back to amount
  created_by     UUID REFERENCES api_tokens(id),
  updated_by     UUID REFERENCES api_tokens(id),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- A write with an existing effective_from updates that version; any other
  -- date adds one.
  CONSTRAINT budget_lines_version_uniq UNIQUE (budget_id, account_id, effective_from),
  CONSTRAINT budget_lines_period_values CHECK (period IN ('monthly', 'yearly')),
  CONSTRAINT budget_lines_effective_month CHECK (EXTRACT(DAY FROM effective_from) = 1),
  CONSTRAINT budget_lines_yearly_january
    CHECK (period = 'monthly' OR EXTRACT(MONTH FROM effective_from) = 1),
  CONSTRAINT budget_lines_amount_nonnegative CHECK (amount IS NULL OR amount >= 0),
  CONSTRAINT budget_lines_month_amounts_shape CHECK (
    month_amounts IS NULL
    OR (period = 'monthly' AND amount IS NOT NULL
        AND array_ndims(month_amounts) = 1 AND array_lower(month_amounts, 1) = 1
        AND cardinality(month_amounts) = 12)),
  CONSTRAINT budget_lines_month_amounts_nonnegative
    CHECK (month_amounts IS NULL OR 0 <= ALL (month_amounts))
);
CREATE INDEX budget_lines_account ON budget_lines (account_id);  -- the category "in use" check

CREATE TABLE audit_log (
  id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  at               TIMESTAMPTZ NOT NULL DEFAULT now(),
  actor_token_id   UUID REFERENCES api_tokens(id),
  action           TEXT NOT NULL,
  entity_type      TEXT NOT NULL,
  entity_id        UUID,
  before_after_enc BYTEA,   -- Fernet over the before/after JSON (ORM attr: before_after; #137)
  -- issue #122: call rows vs change rows (decision 31).
  -- read|write = one row per authenticated HTTP request / MCP tool call,
  -- carrying `detail` (method/tool, path, status, args summary, ms, rows).
  -- change = the per-entity before/after rows record() has always written,
  -- stamped with the surrounding call's request_id.
  kind             TEXT NOT NULL DEFAULT 'change'
                   CHECK (kind IN ('read', 'write', 'change')),
  request_id       UUID,
  detail_enc       BYTEA,   -- Fernet over the call detail JSON (ORM attr: detail; #137)
  disclosed        TEXT[],  -- MCP include fields (external_ids) observed in the final result (0049).
                            --   Legacy rows (channel NULL) record requests only.
                            --   Names only, so plaintext.
  replacement_id   UUID,    -- register category-provenance lookup (#137)
  channel          TEXT,    -- 0049: rest | mcp | resource | system; legacy NULL
  actor_kind       TEXT,    -- authenticated snapshot: api | session | system
  integration_id   UUID,    -- stable integration identity, not a bearer secret
  outcome          TEXT,    -- shared | empty | denied | failed | changed; legacy NULL
  data_types       TEXT[],  -- fixed, value-free field categories; GIN indexed
  account_ids      UUID[],  -- resolved account IDs only; GIN indexed
  -- 0060 (#613): integration call rows only, NULL otherwise. Names only, so
  -- plaintext, and filterable (the detail is encrypted).
  privacy_requested TEXT[], -- fields the call asked to withhold (payee|description|amount)
  identifiable     TEXT[]   -- payee/description/amount fields returned with real values
);
CREATE TABLE audit_receipts (
  event_id UUID PRIMARY KEY REFERENCES audit_log(id) ON DELETE CASCADE,
  at TIMESTAMPTZ NOT NULL DEFAULT now(),
  state TEXT NOT NULL CHECK (state IN ('returned', 'interrupted'))
);
-- Completion receipts append separately; no call evidence is rewritten.
-- audit_log_integration_at (integration_id, at, id) supports integration history.
-- detail_enc holds the identity/authorization snapshot and versioned response
-- inventory: observed field paths/types, count + unit, account references,
-- requested coverage separately from returned dates, omissions, partial/more flags.
-- No response values or credential material are copied into that inventory.
-- Existing rows are NOT backfilled with guessed response or authorization data.
-- audit_log_at_id (at, id): keyset pagination + retention prune.
-- audit_log_actor_at (actor_token_id, at): virtual-session grouping.
-- audit_log_request (request_id) WHERE request_id IS NOT NULL: drill-ins.
-- audit_log_replacement_id (replacement_id) WHERE replacement_id IS NOT NULL.
```

-- readmodel schema (issue #13): versioned read views, a PUBLIC CONTRACT for
-- Grafana / direct-SQL consumers, readable by the NOLOGIN role purser_read
-- (operators enable login at deploy time). Columns are pinned by tests and
-- survive internal refactors:
--   readmodel.v2_transactions_flat          (flat view, chain heads only)
--   readmodel.v1_spending_by_category_month
--   readmodel.v1_net_worth_daily
--   readmodel.v1_forecast_daily             (60-day deterministic projection)
--   readmodel.v1_holdings_latest
--   readmodel.v1_budget_month             (budget in effect per budget,
--                                           category and month; 0068, §3.8)
--
-- Budgets (#706, migration 0068, decision 145): v1_budget_month has one row
-- per budget, budgeted category and month (budget_id, budget_name,
-- is_active, month 'YYYY-MM', category_path, kind expense|income, period
-- monthly|yearly, amount NUMERIC(20,4)) with the amount core/budgets.py
-- gives that month: a monthly version's amount (its month_amounts element
-- when set; none before starts_on), a yearly version's amount times the
-- month's days over the year's days, rounded half to even to 4 places (exact
-- integer arithmetic; ties exist only in leap years). No row where no
-- amount is in effect (no version yet, or an ended line). In the one month a
-- line can have both (a yearly line ended mid-year, a monthly one begun later
-- that year) the amount is their sum and period reads monthly. Months run
-- from January of starts_on's year through December of the year after
-- readmodel.ledger_today() (or of starts_on's year when later); archived
-- budgets are listed too. Joins v1_spending_by_category_month on month and
-- category_path::ltree <@ the budget's path. A parity test pins it to the
-- Python maths.
--
-- Ledger day (#471, migration 0044): v1_forecast_daily starts its 60 days
-- at readmodel.ledger_today() instead of CURRENT_DATE (the reading session's
-- zone), so Grafana's "today" is the app's. Same columns, same contract.
--
-- Split rows (#274, migration 0035): v2_transactions_flat reports
-- category_path NULL for a row with more than one category leg (it used to
-- pick one with an unordered LIMIT 1); same columns, same contract.
--
-- Feed funds valued at 0 (#392, migration 0039): v1_holdings_latest values a
-- feed row with quantity > 0 and market_value 0 or NULL as quantity x the
-- stored close in effect on its as_of, matched on upper(btrim(symbol))
-- (manual first on a same-date tie, rounded half to even), NULL without one,
-- as the app's readers do (§8, decision 92); the price lookup runs on the
-- rows DISTINCT ON keeps, not on history. Same columns, same types, same
-- contract.
--
-- Ledger-day bound (#498 review, migration 0045): v1_holdings_latest takes
-- the newest row at or before readmodel.ledger_today(), so a hand-tracked
-- set written ahead for cash landing later (decision 104) is not "latest"
-- before its day. Same columns, same types, same contract.
--
-- CONTRACT CHANGE (#137, migration 0016): v1_transactions_flat is dropped and
-- replaced by **v2_transactions_flat** = the same view MINUS the `payee` and
-- `description` columns, which moved under encryption and can't be served by an
-- app-side-Fernet SQL view. The other four v1_* views hold no narrative column,
-- so they keep their names and contracts. Grafana's cash-flow and upcoming-bills
-- dashboards were repointed to v2 / the plaintext skeleton in the same PR.

The Direct-to-Bank feed extension (migration 0006: `learned_maps`,
`skill_cache`, connection skill binding, per-connection token binding) was
**removed by migration 0008** (product pivot, issue #97). 0008 retired the
historical `provider='direct'` rows as `status='disabled'` provenance;
migration **0010** later purged them and their captures outright (owner
decision, issue #101 — decision 25). The `raw_fetches` append-only invariant
was not weakened: 0010 is a documented one-off, not a delete path.

### 3.2 Categories are virtual accounts — curated, finite, described (0.5.0)

There is no categories table. A category is an `accounts` row with
`is_virtual = true`, `type = category_expense | category_income`, hierarchy via
`parent_id` and an `ltree` `path`. Spending rollups are single indexed subtree
queries (`path <@ 'expenses.dining'`). The flat API exposes categories by path;
the posting graph treats them as accounts.

**Path input (issue #214).** Every caller-supplied path — an explicit create
`path`, the path form of a "path or id" reference (bracket inner refs
included), a subtree filter — passes `core.ledger.validate_path` before SQL
casts it: one or more labels joined by single dots, each label 1–1000
characters drawn from letters, digits, `_` and `-` (PostgreSQL 16's ltree
grammar), at most 65 535 labels, never the empty path. A violation is a 422
naming the offending segment.
Beyond ASCII, ltree defers to the database locale; text the validator admits
but the locale refuses (any non-ASCII label under a C-locale database, a bare
combining accent) meets a narrow ltree-refusal handler — 422 over REST, a
clean tool error over MCP — which is a backstop, never the primary check.

The set is **curated and finite** (issue #110): Purser ships a default
hierarchy (`purser/core/categories.py`, 102 nodes whose structure is adapted
from the Plaid Personal Finance Categories taxonomy — with transfer and
tracked-loan-payment groups deliberately excluded, since those are structural
transfers here). Migration 0012 seeds it once, skipping existing paths, so
installs merge additively and user deletions stick; a node added to the
shipped set later is seeded by its own migration through
`categoryseed.seed_categories`, those paths alone, once, and only under an
existing parent (0058: `income.gifts`, `income.employer_contributions`), so a
default a person deleted never comes back. Every category carries a
one-line `description` in Purser's own words (issue #429; Plaid's wording is
not reused) written for the AI classifier (§11) and shown in the Config →
Categories tab, which is the curation surface: rename/re-describe/add freely;
delete only while unused (no children, postings, or schedule templates);
re-parenting/path renames are deliberately unsupported in v1 (schedule
templates store category paths) — a real account moves (§3.4, decision 72),
a category never does. The classifier
is constrained to the tree, agents have no category-creation tool, and
`POST /categories` is a write-scoped REST route with no MCP tool — finiteness
is structural.

**System virtual accounts are not categories (decision 103).** A virtual
account of a SYSTEM type — today only `equity`, seeded once as
`equity.securities`, the other side of a securities trade's cash (§8) — is
virtual like a category: a balancing leg outside net worth, the running
balances and the transfer shapes. It is not one: the category types stay
`category_expense` and `category_income`, so the category listing, the Config
→ Categories tab, MCP `list_categories` and `describe` leave it out, it cannot
be renamed or deleted as a category (nor edited or moved as an account,
`PATCH /accounts`), and every path that lets someone CHOOSE a category refuses
it (`ledger.refuse_system_account`): the flat form, split lines, a split
payment's remainder, an edit or bracket conversion back to a category, a close
adjustment, rules, schedules, the classifier and payee memory. The holdings
service books to it (`create_flat_transaction`'s `system_leg`), and since
decision 119 so do three explicit paths, never a category picker: a person
or an agent marking a row on a feed-holdings brokerage account as a
securities trade (`securities_trade=true`, never the path as a `category`),
a categorize rule scoped to such accounts, and the post-sync balance true-up
(§7.4). The
whole `equity` subtree is the system's (`ledger.refuse_system_path`): no
category or account is created at `equity` or under it (`create_account`,
so `POST /categories` and `POST /accounts`, by path or `parent_id`;
`ensure_category_path`; a close adjustment), and no real account moves
there; the reports that select by path (`category_rollup`, and
`spending_summary` / `spending_baseline` given a `category_subtree`) read
category types only, so trade cash never counts as spending or income
whatever subtree a caller names. The register shows such a row as
"Securities trade" (`TransactionOut.securities_trade`): read-only when a
recorded trade holds it (`securities_trade_locked`, decision 103), a picker
choice it can be changed back from when a person, an agent or a rule marked
it (decision 119), and "Balance adjustment (invested cash)" for a true-up
(`balance_adjustment`).

### 3.3 Hybrid ledger: flat outside, double-entry inside

API/MCP clients submit the flat form:

```json
{ "account": "citicard", "date": "2026-07-01", "amount": -14.00,
  "payee": "Chipotle", "category": "expenses.dining" }
```

The server expands it to a balanced posting pair (`citicard −14.00`,
`expenses.dining +14.00`). Transfers are one transaction with two real-account
postings (a split loan payment adds exactly one category posting — below).
Reads return the flat view by default; a `postings` detail is available on
request.

**Bracket transfers (0.5.0).** In the flat view a transfer's "category" is the
other real account in Quicken-style brackets (`[assets.savings]`, surfaced as
`transfer_account_path`). Writes accept the same sugar: setting `category` to
`[<account path or id>]` on `update_transaction`/PATCH converts the row into a
transfer to that account — absorbing into an existing transfer with a matching
unbacked side, else merging with a live one-sided counterpart in the target
account, else converting in place (pending re-points the category leg; posted
becomes a reversal + transfer-shaped replacement). A plain category on a
transfer-shaped row converts it back; the `account` field names the side that
keeps the row. Conversions are their own operation — no other field may change
in the same call. Transfers carrying linked bank rows must be unlinked first.

**Transfer amount edits (decision 78).** An expected or pending plain transfer
takes an amount edit in place (`update_transaction`/PATCH, and MCP
`override_instance` for a schedule instance): `amount` is the leg of the side
`account` names — a schedule instance defaults to its schedule's account, any
other transfer must name one — that leg takes it and the other leg its
negation, so the row stays zero-sum by construction. The direction is fixed:
a sign that would reverse the transfer is refused, quoting the leg. Refused
outright: a transfer carrying linked bank rows and a split loan payment (the
bank rows *are* the amounts; unlink first), and any edit of a posted transfer
(unlink it, or convert one without bank rows back to a category).

**Split loan payments (decision 62, issue #269).** A loan payment's two bank
legs do not cancel: checking shows the whole cash outflow, the loan account
shows only the principal it was paid down by, and the difference is interest
or fees. The shape is fixed:

- **one transaction** with exactly three postings;
- **the exact cash leg** — the paying account's bank amount, unchanged;
- **the exact principal leg** — the loan account's bank amount, unchanged;
- **one balancing posting** to `remainder_category`, an expense category
  (`category_expense`, never the `uncategorized` placeholders), for
  `−(cash + principal)` — zero-sum **by construction**, because the
  remainder *is* the negated sum of the two bank legs
  (`core.expand_split_transfer`);
- **no synthetic full-payment liability leg.** Posting the whole payment
  (+cash) to the loan and then an offsetting interest posting would put a
  number on the loan that its bank never reported; the loan register would
  stop mirroring the loan's bank rows line for line. Each bank leg is
  recorded exactly as its bank reports it.

Bounds are strict: `0 < principal < |cash|`. Equal legs are an ordinary
transfer (supplying `remainder_category` is refused), and a principal leg at
or above the cash that paid it is not a loan payment — booking the difference
would invent negative "interest" (−50.00 cash against +650.12 would book
−600.12). Every violation is a 422 naming the bound.

The split is **explicit-only**: `POST /matching/confirm-transfer` / MCP
`confirm_transfer` with `remainder_category`, write scope (a token-less caller
is refused structurally). The auto-linker, absorb, bracket conversion and the
AI classifier never produce one. It is audited (`transfer.confirm`, carrying
`incoming_amount`, `remainder`, `remainder_category`) and evented
(`transfer.confirmed` with `remainder` / `remainder_category` — keys present
only on a split). Like any merge it voids both originals with lineage, so
unlink (§4) restores both bank rows exactly and the account purge (§3.4,
decision 33) unlinks it before deleting. It cannot be recategorized or
re-pointed in place — unlink it and confirm again.

**Transfer classification.** A row is a transfer **exactly when it carries
no split marker and its postings are a shape Purser creates**
(`core.transfer_shape`): PLAIN — two real legs on different accounts that
cancel — or SPLIT — the three postings above. Leg counts are not the test: a
multi-posting row that merely touches two real accounts is not a transfer.
Shape alone is not the test either: a split transaction (below) with one
category line and one `[Account]` line has exactly the SPLIT shape, so the
split marker (`transactions.split_account_id`, decision 118) is read first
and a split is never a transfer. One classifier serves the flat view (`is_transfer`,
`transfer_account_path`), the MCP rows (`counterparty`), unlink, conversions
and the purge. In the flat view a split carries `transfer_account_path` (the
other bank account), `category_path` (the remainder category) and
`remainder_amount` (that posting, positive = expense); MCP
`search_transactions` rows add `remainder`. The matcher keeps seeing it as a
two-real-leg transfer (§5, decision 56): a loan-payment schedule's instance
settles against it through the cash leg.

**Split transactions (decisions 87 and 118, issues #274 and #590).** One
bank amount spread over several categories and accounts, Quicken style — a
paycheck's gross, taxes and benefits, its 401(k) contributions and the part
of the deposit that lands in a second bank — is the row being split plus two
or more **lines**. Each line is a category (any non-system category, the
uncategorized placeholders included) or another open real account
(`[Account]`, never the split's own); the lines sum exactly to the row's
amount in the flat form's sign. The row's own real leg keeps the bank's
exact amount, and each line books its negation — to its category, or as a
leg on that account — so the postings are zero-sum by construction
(`core.expand_split`, which refuses fewer than two lines, a zero line, a
line on the split's own account, or lines that do not sum to the amount).
One request is bounded on every surface (REST, MCP, a split suggestion's
edited lines; #648): at most 50 lines, memos of at most 500 characters and
50 backing rows across the lines (`splits.check_limits`, before the row is
read or locked), since each line costs account lookups and each backing row
a row lock.

- **The split marker.** Every split carries `split_account_id` = its own
  account (decision 118). It is what makes the row a split, and it names the
  own leg without guessing (an `[Account]` leg can be larger than the bank
  amount). `transfer_shape`, `is_transfer`, unlink, conversions, the purge,
  the transfer pool and the matcher read it first: a split is never a
  transfer, and the matcher sees it only through its own leg (a net-pay
  schedule settles against it there; an expected on a line's account never
  does, and a split is in the bill pool only through a bank lineage, never
  as a "two-real-leg row"). A split's reversal carries the marker too.
  QIF-imported splits (category lines only) got it in migration 0057.
- **`[Account]` lines and backing.** An account line is a leg on that
  account. It may be **backed** by that account's own bank rows — live
  one-sided rows that carry a bank line (an import row, or one whose lineage
  starts at one), neither a transfer, a split nor trade cash, held by no live
  match — whose amounts sum exactly to the line's leg. Backing rows are merged
  into the split exactly as a confirmed transfer merges its originals (void,
  `superseded_by` → the split, the posted guard's void-with-lineage), so the
  money is counted once; several rows may back one line (a 401(k) feed that
  sends one row per fund). An unbacked leg is Purser's own, like a manual
  transfer leg. Backing is explicit — named by id on the split write; the
  backing candidates (`GET /transactions/{id}/split/candidates`) are the
  eligible rows on the account within `BACKING_WINDOW_DAYS` = 7 of the row
  (the reconciler's `PENDING_MATCH_WINDOW_DAYS`), nearest amount first.
  Nothing backs a line automatically: a row that arrives after the split is
  backed by editing the split (or a "split like last time?" card names it).
- **Pending backing rows.** A bank pending may back a line (one 401(k) feed
  sends pending-forever rows, one per fund). Merged, it is void, so the
  pending lifecycle never sees it. If the bank posts it under the same
  identity the importer skips the posted row (the identity is held); if it
  posts under a new identity, `splits.carry_posted_backers` — run beside
  `reconcile_vanished_pendings` on every sync — takes the posted row the
  reconciler would pick (`find_posted_replacement`) for each merged pending
  the fetch no longer lists as pending, voids it into the split in the
  pending's place and points the pending at it (a pending's posted
  successor). The money is counted once either way; un-split then restores
  the posted row.
- **Writes.** `splits.split_transaction` creates or replaces a split and
  `splits.unsplit_transaction` removes one: explicit, write scope (never
  token-less), audited (`transaction.split` / `transaction.unsplit`, on the
  correction pair for a posted row) and evented (`transaction.split`,
  `transaction.unsplit`, `transaction.split_backing_posted`; the split event
  records each line's backing rows and their prior statuses, which un-split
  restores). A posted row is split, re-split and un-split through reversal +
  replacement (`reverse_and_replace_with_specs`): the content hash stays on
  the corrected original, so re-importing adds nothing. A manual pending row
  changes in place. A bank pending is refused until it posts (its posted row
  replaces it, and a split on the pending would be voided with it); expected
  rows, transfers, trade cash, value changes and closed accounts are refused.
  A re-split keeps the backing rows it names (re-pointed at the new row) and
  restores the rest; un-split returns the row to one category — the one
  given, else the uncategorized placeholder for its sign — and resurrects
  every backing row as a clone carrying its prior status and content hash
  (`transfers.resurrect_original`, unlink's own step). A split carrying
  backing rows is never voided by hand, and the account purge and the feed
  purge remove a split before deleting what it touches. A flat edit of a
  split (`_flat_legs`) is refused, naming the split path.
- **Unchanged guards.** The categorize pass, the AI classifier, a
  categorize rule's apply-history (`skipped_splits`) and the transfer pool
  (absorb and auto-link, §5) still leave splits alone. Spending reports sum
  category legs, so each category line counts under its own category and an
  `[Account]` line is money moved, never spending.
- **Presentation.** `TransactionOut.category_path` is null, `split_lines` is
  the line count (category and account lines) and `split_account_path` the
  own account; seen from a line's account the row shows that leg. The detail
  adds `split.lines` (target, kind, amount, memo, `backing_ids`); MCP
  `search_transactions` rows carry `split: n` instead of `category`, and
  `get_transaction` the lines in the shape `split_transaction` takes;
  `readmodel.v2_transactions_flat` reports a split's own leg, `category_path`
  NULL and `is_transfer` false (migration 0057). REST `PUT|DELETE
  /transactions/{id}/split`, MCP `split_transaction` / `unsplit_transaction`
  (both with `dry_run`), and the register's split editor.
- **QIF splits.** The QIF importer still carves `S[X]` lines out as
  transfers (§7.2, decision 87); its splits carry the marker and are edited
  through the same path.

### 3.4 Account lifecycle (0.6.0)

Real accounts (never categories — the `accounts_virtual_lifecycle_null` CHECK
enforces it) carry two nullable timestamps, `hidden_at` and `closed_at`, and
five operations, plus one setting, the **floor**. Only **Move** changes a
path, and never a category's (§3.2).

- **Rename** — `PATCH /accounts/{id}` edits `name` / `description`; MCP
  `update_account` (write scope, issue #353) edits `name` / `description` /
  `hidden`, the floor (`min_balance`, below) and a credit card's
  `statement_close_day` (§6, decision 136) and nothing else. It takes **no `path`**: outside integrations
  (the card tracker among them) map accounts by path, so a move stays a
  deliberate REST/UI act, never a side effect of an agent rename; categories
  are refused there (they rename in the app, §3.2). The name is display
  text, but it is also live matching input — transfer auto-link looks for
  the counterparty account's name in bank text (§5, decision 28), as does
  the new-liability scan (§6) — so a rename changes which bank descriptions
  signal a transfer to the account. Audited `account.update`.
- **Floor** (issue #466, decision 96) — `accounts.min_balance`, the
  threshold the nightly shortfall scan checks (§6), is set at creation or
  later: `PATCH /accounts/{id}` `min_balance` (explicit null clears, absent
  leaves it unchanged), MCP `update_account(min_balance=…)` (`""` clears), and
  the register header. Write scope, like rename: it governs warnings only.
  One validator (`ledger.check_min_balance`) serves create and update: a
  finite decimal fitting NUMERIC(20,4), any sign (ledger sign — a card's floor
  is negative), and only on `checking` / `savings` / `cash` / `credit_card`
  (422 elsewhere; clearing is always allowed). Audited `account.update` with
  `min_balance` in before/after; undone, like every account edit, by a PATCH
  back to the audited `before`. The next scan reads the new value; a cleared
  floor leaves the scan.
- **Move** (issue #284, decision 72) — `PATCH /accounts/{id}` with `path`
  re-roots the account and its whole subtree: every descendant keeps its path
  relative to it, and the account's `parent_id` becomes the account at the
  new parent path, if one exists (descendants keep theirs). The path passes
  `validate_path` (422, §3.2). Refused: an **occupied destination** — any
  account outside the moved subtree at the new path or beneath it (409, so a
  move never silently adopts existing accounts as children); a move under
  itself; a subtree holding a category; and a destination under a
  **category root** — the first label of any category's path (`expenses`,
  `income`) — because the `<@` subtree reads there (category rollups, the
  register's category filter) would count the account's own postings as
  category totals (422). Real-account roots carry no semantics — net worth
  classifies each account by the sign of its value, behaviour keys off
  `type` — so `assets` ↔ `liabilities` or a new root is a pure relabel.
  Everything the ledger stores refers to accounts by id (postings,
  schedules, rules, memories, reconciliations, valuations, holdings), so
  history and balances follow untouched: a move marks no balances (§3.5).
  The one place a real account's path is stored as live input — an **open
  suggestion's typed draft** (decision 57) — is re-pointed in the same
  transaction (`suggestion.repoint` audit rows), so accepting it can neither
  miss the account nor land on whatever later takes the old path; decided
  suggestions, events and audit rows keep the path they were written with.
  The paths move in two statements through a staging root, because
  `accounts_path_uniq` is checked row by row (`a.b → a` with `a.b.b` present
  would collide mid-statement). Write scope, like rename; audited
  `account.move` (every moved account's from/to), evented `account.moved`.
- **Hide** (`hidden_at`) — display-only. The account drops out of the **default
  `GET /accounts` listing** and *only* that surface; it still syncs, still
  categorizes, still counts in net worth, still appears in `GET /accounts/{id}`
  and as a transfer target. `?include_hidden=true` shows it. This is the one
  filtered surface — a decluttering affordance, not a semantic change.
- **Close** (`closed_at`) — makes the account **read-only**: no new posting may
  land on it. Closing is a guided sequence: (1) refuse if any *active* schedule
  targets it or any *live pending* transaction touches it; (2) auto-void its
  `expected` instances (a legal `expected → void` transition); (3) if the live
  (pending+posted) balance is nonzero, post ONE **ordinary balancing
  transaction** for `-balance` to a caller-chosen adjustment category (default
  path `expenses.adjustments`, auto-created along its ltree path) — an ordinary
  posted row, not a special ledger event — **before** stamping `closed_at`;
  (4) re-check the balance is *exactly* zero; (5) if SimpleFIN-mapped, unmap
  (clear `connection_id`/`external_id`, §7.1). Read-only is enforced at the
  single posting chokepoint (`_persist_transaction`, which also covers in-place
  edits, reversal corrections, transfers, imports, and status transitions) and
  backstopped by the `postings_closed_account_guard` INSERT trigger. System
  pools (transfer pairing/absorb, schedule materialization, shortfall scans,
  auto-categorization) skip closed accounts so no job crashes on the chokepoint.
  **Corrections to a closed account's history require reopening it first.**
- **Reopen** — clears `closed_at`; the account accepts writes (and corrections)
  again, and can be remapped through the normal feed map path.

**Net worth:** for a closed account, from its close date onward the valuation
and brokerage-holdings branches are skipped — the closing adjustment already
zeroed its postings, so its natural contribution is 0, and stale
valuations/holdings dated after the close must not resurrect it. Net worth
*before* the close date is untouched — history stays intact.

**Duplicate-account deletion** is deliberately NOT a lifecycle state and NOT an
API endpoint: it is a guarded admin CLI (`purser admin delete-account`, decision
33) because hard delete FREES content hashes for re-import, which voiding never
could.

### 3.5 Derived balance tables (0.8.0, decisions 37/38)

Two derived tables — never authoritative, rebuildable from postings at any
time. They are separate tables PRECISELY because the posted-immutability
guards (§4) forbid updating a balance column on `transactions`/`postings`
once posted.

**`account_running_balances`** stores, for every (real account, chain-head
transaction with status pending|posted having a posting on the account), the
account's `delta` in that transaction and the running `balance` after it,
accumulated in the total order `(date ASC, created_at ASC, transaction_id
ASC)` — the id tiebreak is load-bearing: `created_at` is
transaction_timestamp, identical across one import batch. The register
orders by exactly the reverse (the order is written once, in `balances`:
`REGISTER_ORDER_ASC_SQL`/`REGISTER_ORDER_DESC_SQL` for the store's SQL and
`transaction_order_desc` for the register's ORM query), so on screen
`balance[i] = balance[i-1] + amount[i]` holds over the default view and the
newest row equals `account_balances()` (pending included). Point-in-time
balance at D = the last stored row dated <= D (0 before first activity) —
recorded, never recomputed per request (`GET /accounts/{id}/balance?as_of`, MCP
`account_balance`, register Balance column). Registered divergence
(decision 37): a posted correction that EDITS the date leaves the original
posted at its old date (demoted from chain head, never voided), so inside
[old, new) a sum-over-all-rows figure (`net_worth_at`) still counts the
original while the heads-only register does not — deliberate: the
correction asserts what was always true. Virtual accounts are excluded (a
category cumsum is meaningless).

**`balance_watermark`** is a singleton with two independent dirty cursors,
LEAST-updated transactionally by every balance-affecting writer
(`balances.mark_dirty`, colocated with the writer's audit record):

- `running_dirty_from` — consumed SYNCHRONOUSLY by a sessionmaker-level
  `before_commit` hook: no-op unless the session marked; else one set-based
  delete + window-function re-insert from the cursor, anchored per account
  on the last surviving row. A register read can never observe staleness,
  and a bulk import pays ONE recompute, not per-row work.
- `networth_dirty_from` — consumed ASYNCHRONOUSLY by
  `networth.consume_watermark` (§8): claim-and-clear in a short
  transaction, then re-materialize cursor→today in chunks of up to 92 days,
  each one set-based `net_worth_on` pass, one upsert and one commit
  (re-marked from the failed chunk on failure; #610). Kicked post-commit by QIF/CSV import, feed
  sync/backfill, valuation create, and close/reopen (FastAPI
  BackgroundTasks — the API process may run no scheduler in the split
  topology), inline by the scheduled sync and the delete CLI, and nightly
  by `materialize_job`. `series()`/`series_sampled()` treat stored rows at
  or after the cursor as absent (computed live instead), so reads are never
  stale even before a consumer runs.

The watermark row's UPDATE lock is the recompute mutex. Writers needing NO
mark (documented so nobody "fixes" them later): expected↔void transitions
(matching confirm/unmatch, close's expected-voids — expected rows are
outside the balance set), hide/rename (display-only, pinned by test),
account moves (paths are labels — postings key on account ids; pinned by
test), category CRUD; categorization identity moves are covered by the
reversal-pair funnel. The nightly job also heals a leftover running cursor
and runs a parity probe (newest stored balance vs `account_balances()` per
account; mismatch → log + full rebuild + networth re-mark). Deferred:
unifying `net_worth_daily` onto a per-account daily rollup of this table
(valuations/holdings/close-cutoffs make that a larger refactor for no
owner-visible gain).

The table also serves **series** reads (decision 51, issue #198) with no new
storage and no second watermark: `balances.balance_series` resolves a list of
dates with one `unnest` + `LATERAL` last-row-≤-d seek per date against the
existing `(account_id, date, created_at, transaction_id)` index — sparse
store, dense answer, the `balance_asof` rule batched. `change_points` range-
scans the same index for the full per-change resolution, `window_extremes`
takes the min/max over the END-OF-DAY balance of EVERY day with activity in
the window — each date's last row in the total order, the value
`balance_series` reports for it (decision 63) — and `largest_moves` reads
`delta` for attribution. Every day, not the sampled ones, so downsampling is
safe to publish — the extremes survive it. End-of-day, not per-row, so
intra-day ordering never creates an extreme: one day's rows are ordered by
when they were recorded, not when the bank processed them, so a gross pay
leg posted before its same-day deductions is not a high and a duplicate
charge posted before its same-day reversal is not a low. The per-change
resolution keeps those intra-day steps; only the extremes rank days. Density
is chosen by `core.sampling.sample_dates`, shared with
`networth.series_sampled`. The per-change series (`GET
/accounts/{id}/balance/series`, `purser://balance-history/…`) is this store
end to end for every account type (decision 129): `balances.change_series`
pairs `change_points` with the opening `balance_asof(start − 1)`, so
`opening` + every `delta` = the last point and `method` is always
`postings`. A holdings or valuation overlay has no per-change grain; the
reported balance over time is `networth.account_balance_series`, and its
extremes are `networth.account_window_extremes`: `window_extremes` for a
postings account, and for a brokerage or loan account the same end-of-day
rule over every day its reported balance can move (a running-balance row,
a holdings snapshot or a valuation, and the close date), each valued by
`account_balance_series`. Virtual accounts stay excluded from history for
the same reason they are excluded from the table. The series inherits
decision 37's register semantics, **including** the documented heads-only
divergence from `net_worth_at` inside a date-edited correction's
`[old_date, new_date)` window.

### 3.6 Memories (0.14.x, issue #176, decision 48)

Short, user-owned notes of financial nuance — *"the monthly $750 to Fidelity
the child is a 529 contribution"* — that Purser serves to connected agents as
context. **Rules act, memories inform.** A memory that would
change what lands in the ledger is a rule in the wrong table.

**Non-executable by construction.** No code path parses memory text. There is
no evaluator, no import hook, no scheduler entry that reads one. If a nuance
should *act*, it graduates into a rule (§5 / decision 46) via
`rules.memory_id`, and the memory stays as the rationale. Graduation changes
nothing about the memory: archiving it does not disable its rules, because
rules are the executable layer and must not change behavior because a note was
tidied.

**Shape.** `memories.text` (encrypted, §9) plus zero or more `memory_links`
rows to an account or a payee. Categories *are* accounts (§3.2), so one
nullable pair covers all three link kinds the feature needs; the API labels a
link `category` when the target is virtual. Unlinked memories are global. A
link table rather than nullable FKs because the motivating example — "Amex
Platinum is paid from example checking" — is about *two* accounts, so a single
`account_id` column would be wrong on the first real memory.

**Caps** (service-layer, test-pinned): 500 chars per memory, 100 active, 8
pinned, 25 outstanding drafts. The draft cap is the anti-flood valve: an agent
proposing drafts cannot fill the table, and neither can an optional authoring
pass (§11.3).

**Lifecycle.** A memory is created as a `draft` unless the caller passes
`activate` (#436): `propose_memory` defaults to a draft, and its guidance
tells the agent to activate only when the user explicitly asked it to
remember something — an active memory is served as context to every future
session, and an agent activating memories from untrusted text (bank
descriptions are merchant-controlled) could persist an injection. A draft is visible in
the Config UI and via `list_memories(include_drafts=true)` but is **never**
served — not in `describe()`, not in the default listing, not in
`review_batch`, not to the classifier. That is what stops an agent (or Purser) writing its own
future context unasked. Every memory write needs `write`. Archive
(`archived_at`) is the normal removal path and is reversible; hard `DELETE`
requires `admin` and is recoverable only within `audit_retention_days`.

**Relevance is exact.** A memory is relevant to a transaction iff one of its
links is that transaction's real-account id, its category-leg account id, or
its `payee_id`. FK equality — no substring, no name similarity, no embeddings
(decisions 35/40). One consequence must be stated because it surprises people:
**category-linked memories cannot reach the classifier**, since at
categorization time the category is the unknown being decided. Account and
payee links (and pinned/global memories) do reach it.

**Serving is budgeted** (guardrail 6). 100 memories is roughly 12k tokens, so
`describe()` carries a count plus the pinned few (≤8 rows, ≤1,000 chars) and a
pointer to `list_memories`, which is itself capped (≤25 rows, ≤2,500 chars)
and reports exact truncation. All-100 is unreachable through any single call.
Ordering is deterministic — `pinned DESC, updated_at DESC, id` — so a
truncated payload is stable between calls.

**Staleness is a lint, never an action.** A link to a closed or hidden account
marks the memory `stale: true` on read (a computed join, no column). Purser
never edits or archives the user's prose on its own.

**Scope.** Reads need `read` and writes `write`, like every surface (§9; #437
retired the unredacted-read rule this surface used to carry).

**Naming.** Unrelated to `categorize.payee_memory`, the deterministic
payee→category history lookup. Neither is renamed; the collision is noted once
here.

**Authorship.** User- or agent-initiated by default; Purser detects
deterministic triggers (e.g. "you have recategorized WHOLEFDS → Groceries four
times") and offers them as *hints* with templated text, computed on demand
from existing `audit_log` rows — no model, no new tables. When a provider is
configured and the operator opts in, Purser may also author drafts itself
(§11.3); the draft gate above is what makes that safe, and the connected-agent
path remains primary because it has the conversation and is the better author.

### Home potential-value scenario (#517)

`GET /networth/potential` (read scope) values the current captured unvested
award quantities using recorded prices as of the ledger day. It returns owned
assets/net worth plus separate potential totals that add gross unvested value,
before tax withholding and conditional on vesting. Home shows potential values
inside the existing Net worth and Assets cards only when unvested awards exist
(or their valuation is incomplete); no separate or empty future-value card. This is
not a forecast of prices, a historical award reconstruction, or an input to
owned balances, forecasts, holdings or net-worth history.

Closed accounts are excluded and hidden accounts included, consistently with
owned net worth. Remaining units with no schedule still count when known;
unknown remaining units (even with zero scheduled units), unavailable prices
or unsupported non-USD award currency make full totals null. The explicitly
partial known priced amount remains available. Stale quotes retain their value
with a warning and date. Calculations use Decimal on the server; the UI only
formats returned values. No financial records are written by this read.

### 3.7 Account reconciliation (issue #268, decision 61)

"The statement balance of account A at the end of D was X" is an explicit,
audited ledger write — never an importer side effect, and never a marker
that can go stale silently.

- **Scope.** Open checking, savings, cash and credit-card accounts use
  `component=balance` (default). Manual brokerage requires explicit
  `component=cash`: the statement target is only cash, excluding owned
  securities and unvested awards (#514). Feed brokerage is refused. Holdings,
  awards, prices and feed flags never change. A hand-valued asset
  (`property`, decision 113) reconciles to its value on `as_of`: the
  difference posts against the system account `equity.revaluation`, not the
  adjustments category, payee "Asset value", the optional `note` as its
  description (`adjustment_path`); the claim, marker, retry, out-of-order and
  staleness rules are unchanged. Loan accounts use valuations instead;
  categories never reconcile (CHECK). Every reconcile takes an optional
  `note` (where the figure came from), kept on the adjustment and the audit
  and event facts.
  `component` is returned by write, history and account read surfaces and
  included in audit/event facts. It derives from immutable account type
  (brokerage=cash, others=balance); existing claim storage needs no migration.
  Price changes cannot invalidate a cash claim; backdated cash changes can.
  A source switch back to feed retains existing cash claims for reads, but
  requires returning to manual before another cash reconciliation write.
- **Statement convention in, ledger sign inside.** `statement_balance` is the
  figure as printed: positive = money held, and for a liability (credit card,
  loan) positive = the amount owed. Purser negates liability figures into
  ledger sign, where a card is negative when owed (§7.3); passed through
  unconverted, a card's positive figure would commit a ~2x plug. Responses
  echo `statement_balance`; every other amount is in ledger sign.
- **Basis.** Each claim names its basis — `posted` (default, the statement
  balance) or `pending_inclusive` (posted plus pending, a bank's "current
  balance") — §7.3's two bases. The ledger balance on D in a basis is the sum
  over chain heads (no row reverses them) dated on or before D with status
  `posted`, respectively `pending`/`posted`: the stored running balance's own
  definition (§3.5) restricted by status. It is computed live, in one batched
  statement (`reconciliation.ledger_balances`) shared by the write, its dry
  run, the retry check and every read, because the store is consumed only at
  commit and the write reads its own uncommitted adjustment back.
- **The write.** `POST /accounts/{id}/reconcile` and MCP `reconcile_account`
  (write scope) lock the account row (`FOR NO KEY UPDATE`: two reconciles
  exclude each other, while an import inserting postings — whose FK check
  takes `KEY SHARE` — never waits on it, so it cannot deadlock against the
  balance watermark), compute `adjustment = target − ledger(D, basis)` and,
  when nonzero, post ONE ordinary flat transaction dated D to the system
  category `expenses.reconciliation_adjustments` (auto-created along its path,
  like close's `expenses.adjustments`), payee "Balance reconciliation",
  `origin = system`. A posted row on D moves both bases, so the target is
  exact in either. The `account_reconciliations` row, the marker
  (`reconciled_through = D`), the `account.reconcile` audit row and the
  `account.reconciled` event commit atomically with it. A zero difference is
  recorded the same way with `adjustment = 0` and no transaction (the shape
  CHECK): the clean reconcile is the common case.
- **Review, not trust.** The adjustment needs review (§4, decision 141)
  while its live row still books to `expenses.reconciliation_adjustments` and
  the reconciliation's `adjustment_accepted_at` is NULL, so a person sees
  every plug whoever asked for it. It is explained by recategorizing or
  splitting it, or accepted as it is: `POST /transactions/{id}/accept-
  adjustment` and MCP `accept_reconciliation_adjustment` (write scope; `id`
  is any row of the adjustment's lineage — `lineage.ancestry` finds the
  reconciliation; idempotent; optional ≤200-character note on the audit row
  `reconciliation.adjustment_accepted`; 404 unknown row, 422 not an
  adjustment, an asset's value change included). Reads of a reconciliation
  carry `adjustment_accepted_at`/`_by`. An asset's change in value
  (`equity.revaluation`) never needs review. The matcher excludes
  adjustments explicitly (§5): the system origin would otherwise offer a
  plug to settle an expected bill of the same amount.
- **Dry run is the commit path.** `dry_run` runs the same computation,
  conflicts included, and stops before the first write.
- **Never stale silently.** A claim keeps its target, and every read that
  serves the marker — `GET /accounts`, `GET /accounts/{id}`,
  `GET /accounts/{id}/reconciliations` (history, newest first) and MCP
  `list_accounts` — re-checks the reconciliation live and reports
  `ledger_balance`, `difference` (ledger − target) and `in_balance`. A
  backdated import, edit or correction, a vanished pending or an archive
  replay that moves the balance on D therefore shows on the next read.
  Nothing is rewritten and no event fires: staleness is a computed fact, and
  resolving it stays a human decision.
- **Retries and conflicts.** One claim per account and date (UNIQUE
  `(account_id, as_of)`, whatever the basis). Repeating a recorded claim —
  same date, basis and target — returns `created: false` while the ledger
  still agrees, and 409 `reconciliation_moved` with the difference once it has
  moved: a moved ledger is never answered with a quiet 200. A different target
  or basis for a recorded date is 409 `reconciliation_conflict`; a date before
  the marker is 409 `reconciliation_out_of_order` (the marker only moves
  forward, so a new adjustment never lands before a recorded claim); a future
  date is 422.
- **Removal.** The guarded delete-account CLI (decision 33) deletes an
  account's reconciliations before its transactions (the adjustment FK), and
  every suggestion naming the account as subject or counterparty, open or
  decided, before the account row: their foreign keys carry no `ON DELETE`
  (#399).

### 3.8 Budgets (issue #706, decision 143, amended in the fix and polish rounds)

A budget is a set of **tracking** targets on existing categories, measured
against the ledger. It never assigns money, holds a balance or writes to the
ledger, and it creates no categories. Envelope budgeting stays out (§13).
The maths is `purser/core/budgets.py` (mypy strict, no I/O); the service
`purser/budgets.py` is shared by REST and, later, MCP.

- **Budgets and scenarios.** At most one budget is active (partial unique
  index); the others are scenarios that can be copied, compared and made
  active. Activating one deactivates the previous in the same transaction
  (serialized by an advisory lock, the index the backstop); archiving the
  active budget leaves none active; an archived budget is never active and
  is restored before it can be. Names are unique among unarchived budgets,
  case-insensitive (409), so an archived budget's name may be reused;
  restoring a budget whose name is taken is refused (409, naming the name)
  unless the same call renames it. A name that matches no budget is refused
  with up to five unarchived names (the MCP tools leave them out when the
  call withholds `description`). Deleting is REST only and refused while
  active. `starts_on` is the first of a month (default the current ledger
  month; a copy's default is its source's `starts_on`, so the two compare
  month for month); monthly lines have no budget before it, and it does not
  change after creation. A copy keeps, per line, the version in effect at the copy's start
  (re-dated to it, January 1 of its year for a yearly one) and every later
  dated version; `copied_from_id` is set null when the source is deleted.
- **Lines and versions.** A line targets one category at any level
  (category types only; a system virtual account is refused with
  `ledger.refuse_system_account`, a real account or a path that does not
  exist as not a category, naming `list_categories`) with a
  `monthly` or `yearly` target. Its versions are effective-dated: the version
  in effect for a month is the latest dated on or before that month's first
  day. **Yearly versions are dated January 1**, so the version for year Y is
  the latest on or before Y-01-01; a yearly line added mid-year is dated that
  year's January 1, and it is judged on the whole calendar year, including a
  year the budget starts partway through (years before its start have none).
  A change between monthly and yearly takes effect on a January 1 only
  (422): between two consecutive versions of different periods the later is
  dated January 1, unless the earlier one ends the line. The default
  `effective_from` of a write is the current ledger month for a monthly line
  (never before `starts_on`) and January 1 of the current ledger year for a
  yearly one (never before the start's year); a caller may pass an earlier
  date to restate history on purpose, never one before the budget starts.
  Two exceptions to that default: a line given **when the budget is created**
  (`POST /budgets` `lines`, `save_budget` without `budget`) takes effect from
  the budget's start (January 1 of the start's year for a yearly line), so a
  back-dated budget has its first months; and an undated edit to a line whose
  versions all lie ahead (an **upcoming** line) changes it where it starts,
  never pulling it into this month. A monthly version may carry twelve
  `month_amounts` (seasonality), a NULL element falling back to `amount`.
- **Current and upcoming lines.** A line's current version is the one in
  effect on the later of the ledger day and the budget's start. A line whose
  versions all lie ahead is not current (in a budget that itself starts in
  the future, lines are read at their first version): it is not counted in
  `line_count` or `monthly_equivalent`, and `GET /budgets/{id}` lists it in
  `upcoming_lines` with its first version (dated when it starts).
- **Line batches.** `PUT /budgets/{id}/lines` takes a batch of `{category,
  period, amount, month_amounts, effective_from, remove}`; only listed lines
  change, and the batch is atomic: one invalid line refuses the call (422)
  naming it (`line 2 (expenses.dining): ...`). `amount` is required unless
  `remove`. `month_amounts` left out keeps the seasonal amounts of the
  version in effect on `effective_from` (an amount-only edit never clears
  them); an explicit null clears them. `remove` ends the line from
  `effective_from` (an ending version, amount NULL): versions dated after it
  go, and a version already dated on it (an edit made earlier in the same
  period) becomes the ending one in place; a line removed on or before its
  first version is deleted outright. A yearly line ends on a January 1 only,
  so an undated `remove` of a yearly line ends it from January 1 of the
  current year (this year's target goes too); `effective_from` = next
  January 1 keeps this year's and ends it after. The write answers (`POST
  /budgets` with `lines`, `PUT /budgets/{id}/lines`, `save_budget`) echo
  `changes`: per batch line its category, period, the amount now set (null
  once it ends), `seasonal`, `effective_from` and `action` (`added`: no
  target was in effect on that date; `changed`; `ended`: an ending version;
  `removed`: deleted outright), so a dated edit is confirmed from the answer.
- **Budget for a date range.** A monthly version contributes, for each month
  the range touches, that month's amount times the share of the month's days
  inside the range; a yearly version its amount times the share of the
  year's days inside the range. Whole months and whole years are exact;
  proration is additive over adjacent ranges to Decimal precision. Rounded to
  cents only in the output.
- **Actual.** The sum of category-leg postings in the line's subtree
  (`path <@ line path`), category types only, `pending` and `posted`, dated
  in the window: `ledger.reporting.category_legs`, the conditions
  `spending_summary` and `category_rollup` read, so the reports cannot
  disagree. Expense lines read spending positive, income lines money received
  positive (the category-leg sign flipped). Refunds reduce their category;
  transfers are not category postings and never count.
- **Coverage rule.** A line's actual counts only on days it has a target in
  effect: a monthly line from its first version's month (never before the
  budget's start) until an ending version, a yearly line every day of each
  calendar year it has a target for (`core.coverage`, by month). Budget and
  actual are judged over the same coverage. Activity in the line's subtree
  outside its coverage is **unbudgeted** for those days and reported there.
  This holds in every view: the month view's year to date, the year view,
  ranges, history and the daily check. A row judged on less than its window
  names the span (`covered_from`, `covered_to`; the month view's `ytd`
  carries its own), so a report can say "since November".
- **Hierarchy and the carve-out rule.** A line on a parent covers its
  subtree. A line's nearest budgeted ancestor among the view's lines is its
  `parent` (a sub-allocation) when the two share a period and the ancestor
  covers every month the line does. Otherwise the line is **carved out**
  (`carved_from`; the ancestor lists it in `carved_out`): it is judged on its
  own and counts as top-most in totals, and on the days it covers its subtree
  leaves the ancestor's actual, `scheduled_remaining` and `everything_else`;
  the ancestor's budget stays exactly what the user set. (A same-period line
  older than an ancestor added later is carved out too: a sub-allocation's
  months must lie inside its parent's for the totals to add up.) So among the
  top-most lines exactly one counts each posting in a covered subtree, and
  covered plus unbudgeted is all category activity in the window
  (`core.Attribution`, property-tested). Totals count top-most lines only. A
  parent with sub-allocations reports `everything_else`: its budget less
  theirs against its actual less theirs. Sub-allocations of the same period
  adding up to more than their ancestor are a warning (`over_allocated`),
  never an error, and a carved-out line never counts toward it: on save (now:
  monthly lines on this month's amounts, yearly lines on this year's) and in
  status (in the view's window).
- **Unbudgeted.** Expense activity in the window no covering line counts:
  outside every line's subtree, or inside one on days it has no target. A
  total, its five largest categories, a count and `truncated`; the expense
  totals also carry `actual_with_unbudgeted`.
- **Views.** `GET /budgets/{id}/status` (`{id}` or `active`): a month
  (`YYYY-MM`, default the current ledger month) judges monthly lines on the
  month, each with a year-to-date budget, actual and variance (January 1 to
  the month's end, every amount prorated), and lists yearly lines separately
  (`yearly_lines`, with their own totals), judged on the year to date: the
  year's budget against the actual from January 1 to the month's end. A year
  (`YYYY`) judges every line over the year. A range (`start`, `end`, at most
  3660 days) prorates everything, is marked `prorated` and has no pacing.
  In month view one hierarchy spans both groups (a yearly line under a
  monthly one is carved out of it). `category` keeps the lines and the
  unbudgeted spending inside a subtree; a line inside it whose parent lies
  outside counts as top-most there. A line above the subtree that covers it
  (the deepest) is `covering_line`: its activity inside the subtree
  (`actual`) against its own `budget` (a target for the whole line, not the
  subtree), with the whole line's `line_actual`, `left` and `state`; that
  spending is covered, never unbudgeted, and totals leave it out. `variance`
  is budget less actual throughout.
- **Pacing**, only when the period holds the ledger day (`paced`):
  `expected_to_date` is the budget for the elapsed part of the period, today
  included (the budget times the elapsed share for a month or a yearly line;
  the prorated months for a monthly line over a year); `vs_expected` is the
  actual less it (positive means spent more than an even pace would have by
  today), for the agent to interpret. `scheduled_remaining` is the
  amount of this period's occurrences still to come of active schedules
  whose `category_path` is in the line's subtree, taken from the forecast's
  own enumeration (`schedules.forecast_items`, which `forecast_account`
  folds into the balance line): live expected rows dated in the period
  (overdue ones included, as the forecast lands them today) less those
  settled pending confirmation, plus projected slots from today to the
  period's end; skipped slots and transfer schedules never count. An
  occurrence counts toward the lines that would count it as an actual (the
  coverage and carve-out rules, by its month). `left` is budget less actual
  less `scheduled_remaining`; `per_day` is `left` over the days remaining,
  today included, for monthly lines with something left, in the month view
  only. Outside a paced period `left` is budget less actual.
- **State** is deterministic. An expense line is `over` (actual above
  budget), `projected_over` (actual plus `scheduled_remaining` above budget)
  or `on_track`; an income line is `above_plan` (more received than planned)
  or `on_track`, never `over` or `projected_over`. `above_plan` is
  informational: not counted in `counts.over` (it has its own
  `counts.above_plan`), not ranked as an overage, never the danger colour,
  and no event. The pace against `expected_to_date` never changes a state.
- **Rounding and totals.** Each row's figures are rounded to cents first and
  everything derived (variance, left, state, `per_day`) is computed from the
  rounded figures; totals are the sums of the rounded top-most rows,
  `everything_else` is the parent's rounded figure less its children's, and
  the unbudgeted total the sum of its rounded categories, so what is shown
  always adds up. Income and expenses separately, with net (income less
  expenses) for budget and actual. `GET /budgets/{id}` returns amounts to
  cents like the reports. The month headline reads the expense lines, e.g. `2026-11:
  3210.00 of 5400.00 spent, 640.00 in scheduled bills to come, 1550.00 left
  (86.11 a day for 18 days); 2 lines over.`
- **History.** `GET /budgets/{id}/history?months=N` (1..60, default 12):
  per month ending with the current one (`partial`), income, expense and net
  budget against actual over the lines that count as top-most that month (a
  yearly line prorated by days, a carved-out line beside its ancestor), and
  each line's monthly series; the coverage and carve-out rules apply month by
  month, and a point the line has no target in is not `covered` (actual
  0.00).
- **Suggestions from history.** `GET /budgets/suggest` (`lookback_months`
  3..36, default 12; `category`): one row per category, at any level, with
  activity in the lookback or an active schedule in its subtree; a row's
  figures cover its subtree (`rollup` says child rows are listed too). Over
  complete calendar months only: the current month is excluded, and history
  starts with the first month that begins on or after the ledger's first
  category activity (a partial first month is not complete; with none
  complete, `note` says so plainly). Months without activity count as zero:
  months with activity, total, mean, median, lowest and highest month over
  the lookback; `trailing_12_total`, the last twelve complete months
  whatever the lookback (`trailing_months` fewer when history is shorter);
  and the monthly equivalent of active category schedules in the subtree
  (`schedules.monthly_cost`, what `list_recurring` totals). `suggested`: a
  category active in **more than half** of the lookback's complete months is
  monthly at the median month; any other is yearly at the trailing twelve
  months' total, annualized (times 12 over the months, `basis`
  `annualized_from_N_months`) when fewer than twelve complete months exist.
  The scheduled monthly equivalent is a floor for both: a category whose
  yearly figure would fall below twelve scheduled months (a new subscription
  with little history) is monthly at the scheduled figure, and a monthly
  suggestion is never below it. A category with activity is never suggested
  at 0: a figure that rounds to nothing falls back to the other one (activity
  only older than the last twelve months is annualized over the lookback),
  and with none positive (refunds netting it out) there is no suggestion.
  `basis` names the figure used.
- **Category deletion.** A category with a budget line (any version, any
  budget) cannot be deleted; the refusal names the budget(s).
- **REST and audit.** `GET /budgets` (`include_archived`), `POST /budgets`
  (blank or `copy_from`, optional `lines`, `activate`), `GET /budgets/{id}`
  (current lines; `history=true` adds every version and ended lines),
  `PATCH /budgets/{id}` (`name`, `notes`, `active`, `archived`), `DELETE
  /budgets/{id}`, `PUT /budgets/{id}/lines`, `GET /budgets/{id}/status`,
  `GET /budgets/{id}/history`, `GET /budgets/suggest`. Reads are `read`
  scope and accept `active` for `{id}`; writes are `write` scope and take an
  id. Audit actions: `budget.create`, `budget.update`, `budget.lines` (one
  row per batch), `budget.activate`, `budget.deactivate`, `budget.archive`,
  `budget.delete`. The read routes declare what the MCP budget tools do
  (`purser.budgets.STATUS_EMITS` and its siblings, shared by both surfaces):
  a budget's name and notes are withheld with `description`; a line's own
  figures (its target and what derives from it, what its schedules still
  expect, a covering line's budget and left, a warning's amounts, a line
  version's amounts) and a suggestion's scheduled and suggested amounts with
  `amount`; actuals, history facts and totals are aggregates and stay. The
  MCP `budget_status` and `save_budget` answers list at most three warnings
  with `warning_count`; the complete list is behind `status_uri`.
- **The daily check and `budget.threshold`** (decision 145). The job
  `budgets.threshold_check` (07:25 UTC: after the sync, matching and
  materialization it reads, after the 07:20 asset check, before net-worth
  materialization) judges the **active budget only** through the month view
  of `budget_status` (monthly lines on the month, yearly lines on the year,
  both paced; the coverage and carve-out rules included, so a monthly line
  is never pushed over by a yearly line carved out of it, nor by spending
  before it began) and emits `budget.threshold` through `events.emit_once` for
  each **expense** line whose state is `projected_over` or `over`: once per
  line, period and level, keyed `{category account id}:{period}:{level}`
  (`budgets.threshold_key`; the period is the line's own, `YYYY-MM` or
  `YYYY`). A line projected over and later over fires once for each; a line
  already reported `over` for a period is not reported `projected_over` for
  it later. Income lines never fire (more received than planned is no
  alert); sub-allocations fire in their own right. In the first seven days
  of a month (`LATE_POSTING_DAYS`) the previous month's view is judged too,
  so a month that went over by rows posting a few days late still alerts
  (there `scheduled_remaining` is `0.00`: a closed period). No active budget:
  nothing. A status read never emits. Entity `budget`; payload `budget_id`,
  `category` (path), `period`, `level`, `budget`, `actual`,
  `scheduled_remaining` (decimal strings); no budget name.
- **`whats_new.budget`**: from the window's `budget.threshold` events, one
  line per category and period (`over` wins over an earlier
  `projected_over`), `count` of them, up to three `lines` largest
  `overage` first (`actual` less `budget`, plus `scheduled_remaining` for a
  projected one), `truncated` beyond; each line carries `category`,
  `period`, `level`, `budget`, `actual`, `scheduled_remaining`, `overage`
  and `budget_id`.
- **Read view.** `readmodel.v1_budget_month` (migration 0068, §3.1): the
  amount in effect per budget, category and month, for Grafana and direct
  SQL beside `v1_spending_by_category_month`.

## 4. Transaction lifecycle & immutability

`expected → pending → posted → void`

- **expected** — future entries: manual or materialized schedule instances,
  and the rows a QIF/CSV file marks **uncleared** (§7.2, decision 60 — the
  bank has not seen them yet; a later file that marks one cleared posts it). Amounts are estimates. Consumed by the matcher
  and the forecaster. A schedule instance is the user's to edit (§6): a
  token-bearing amount, date or category edit pins it (a description or
  payee edit is a label and does not — decision 79; `reset_instance` unpins
  it), a void keeps its slot filled ("skip this one"),
  and only the rule's own resync (edit/pause/end) voids-and-releases a slot.
  An amount edit of a transfer instance moves both legs (§3.3, decision 78).
- **pending** — imported-but-not-cleared (SimpleFIN `pending: true`), and
  manual or agent entries the bank has not posted. It no longer also means
  "awaiting the user's OK": a write principal's requested status is honoured
  (#436, decision 90). Agent-created rows keep their matching behaviour: a
  candidate to settle an expected bill must be `origin` import or system, or
  a two-real-leg transfer, so an agent's flat row — pending or posted —
  never settles a bill, and the pending lifecycle rule voids only
  import-origin pendings. Freely editable — a transfer's
  amount moves both legs, unless it carries linked bank rows (§3.3). A manual import's
  uncleared rows are *expected*, never pending: the pending lifecycle rule
  below voids any import-origin pending a sync no longer lists, whatever
  source the row came from.
- **posted** — immutable. Any change (including recategorization) is executed
  as an atomic reversal + replacement pair linked via `reverses_id`. A posted
  row is corrected at most once (`transactions_reverses_id_uniq`); further
  edits continue the chain from the replacement. The flat view collapses
  reversal chains; the ledger keeps the forensic history. A posted transfer
  is not corrected through an edit: it is unlinked, or converted back to a
  category when it carries no bank rows (§3.3, decision 78). The DB trigger
  allow-lists exactly one mutation of a posted row: `status -> 'void'` set
  together with `superseded_by` in the same UPDATE (match supersede, transfer
  merge). A bare void of a posted row — no lineage link — is an error, at the
  API (422) and at the database.
- **void** — dead rows kept for lineage: superseded expecteds, merged transfer
  halves, vanished pendings, reversal legs.

**Unlink (0.5.0).** Undoing a transfer merge/absorb resurrects each voided
original as a fresh clone carrying its prior status — and its `content_hash`
**moves** from the void row to the clone (the global unique index forbids
duplication, and the clone now *is* that bank line, so import idempotency and
the pending lifecycle stay exactly right; the void row remains as forensic
lineage) and points at its clone (`superseded_by`), as a posted pending
points at its successor: the clone carries the original's bank line on — its
lineage reaches the original's, so a clone of a replacement (no hash, the
replacement's origin) still pairs as a bank line — and the original is no
longer merged into the transfer, so it backs none of its legs (#386 review).
The absorb suppression names the clone's hash and its id. A merge-created
transfer is then voided with `superseded_by` → the resurrected outgoing
side; a conversion-created transfer survives with its side back to
unbacked. The `transfer.unlinked` event payload suppresses the
automatic relink paths only — explicit confirm/convert can always relink. A
split loan payment (§3.3, decision 62) unlinks the same way: both bank rows
come back exactly as they were, and its interest/fee posting is voided with it.
Removing a split transaction (§3.3, decision 118) resurrects the bank rows
that backed its `[Account]` lines by the same step
(`transfers.resurrect_original`), each with its prior status and hash.
An expected the transfer **settles** is not an original, though a match
supersedes it too (decision 65): it is never resurrected — that used to post
a phantom copy of the instance's legs — and when a merge-created transfer is
voided its settlement goes with it, released exactly as `unmatch` releases
one (the match rejected, the expected re-opened in its slot) while a
proposal naming it is rescinded. A void row settles nothing; the next
matching pass re-decides. `has_linked_originals` and the register's unlink
control apply the same test, so a matched bill payment offers no unlink.

**Pending lifecycle rule:** on each fetch, pendings from prior fetches that no
longer appear and have no matching posted transaction are auto-voided (with an
event). Banks drop pendings that never post; ledgers that keep them drift.
Every open pending on a postings-balance account is re-checked on every sync —
the fetch reaches back to the oldest one the bridge can still serve, while a
brokerage, loan or property account's pendings never widen it (decision 74) —
and the bank posting a pending under its own identity supersedes it like any
other posted successor (§7.1, decision 70).
A voided pending can be the bank row of a live match (§5 matches expecteds
against pending rows too); the settlement goes with it (decision 69) —
carried to the posted successor, or released so the bill is expected again.
Voiding a matched pending by hand (`POST /transactions/{id}/void`) settles it
the same way with no successor: a confirmed match is released with the pin
kept and a proposal is rescinded, the voiding token as actor (#343).

**Transactions that need review (decision 141, issue #694; replaces 0.14.0's
review marks).** A row needs review only for a **reason**, and the reason is
read from the row itself — nothing is stored about a row, so nothing is
marked, carried, inherited or copied when a row is corrected, posted, split,
unlinked or matched. Exactly two reasons exist:

- **`uncategorized`** — a **bank-sync row** whose category leg, or any line
  of a split, is `expenses.uncategorized` or `income.uncategorized`. Gated by
  the `review_uncategorized` setting (env `PURSER_REVIEW_UNCATEGORIZED`,
  runtime override, default on). It clears the moment anything categorizes
  the row — a rule, payee memory, the AI classifier (above its confidence
  floor, §11.1), a person or an agent: a row a user's own rule filed is not
  "unreviewed", because nothing is wrong with it.
- **`reconciliation_adjustment`** — the row a reconcile posted
  (`account_reconciliations.adjustment_tx_id`, §3.7) while its live row still
  books to `expenses.reconciliation_adjustments` (on any leg or split line)
  and the reconciliation's `adjustment_accepted_at` is NULL. Always on.
  Recategorizing or splitting it away clears it; otherwise the user accepts
  it (`reconciliation.accept_adjustment`, §3.7). An asset's change in value
  (`equity.revaluation`, decision 113) never books there, so it is never
  flagged. When both could apply (a split adjustment with an uncategorized
  line — it is no bank-sync row, so in practice never), the adjustment wins.

Never flagged: rows a person typed or an agent wrote, QIF/CSV imports,
starting balances, brokerage true-ups, trade cash, asset value changes,
merged transfers, `expected` rows (schedule instances), and every row that is
not a live chain head (a corrected original and its reversal, a void or
superseded row).

**Who is asked.** Only a live chain head: `pending`/`posted`, `superseded_by
IS NULL`, and no reversal points at it (`lineage.chain_head_clause`).

**What "bank-sync row" means.** Decision 45's feed-row definition —
`origin='import' AND source_fetch_id IS NOT NULL` — applied to the row's
**lineage**, not to the head alone. A person who edits a posted bank row's
description writes a correction whose replacement is `origin='human'` with no
fetch, and an unlinked replacement's clone carries neither, yet each is still
that bank line, with no category. So the predicate walks back from each
candidate head the way `lineage.ancestry` does — through a correction to the
row it replaced (replacement → its reversal → the corrected row), else from a
one-sided row to the void one-sided row it carries on (a pending's posted
successor, an unlinked original's clone; never a merge, an absorb or a
matched expected) — and asks whether **any row on the way is a feed row**. A
feed row's own ancestors are feed rows, so "any" is "the root". Rows a person
or an agent wrote, QIF/CSV rows (no fetch) and Purser's own entries
(`origin='system'`) have no feed row in their lineage. The same walk finds a
reconciliation adjustment's original row (the one `adjustment_tx_id` names)
behind a correction of it. The walk is one recursive CTE bounded by the
candidates (live heads with a posting on one of the three categories), so it
costs nothing for the categorized majority; `transactions_superseded_by`
(0065) indexes its sighting step.

**The predicate lives in one place**, `review.flagged_rows()` — `(id, reason)`
per row that needs review, self-contained SQL — and every surface evaluates
it rather than restating it (#248): `needs_review` and `review_reason` on
every `/transactions` row, list and detail (what the register badge renders);
`GET /transactions?needs_review=true|false` (exact complements); the search
term `is:needs-review` (§9); `GET /transactions/review-summary` (counts by
reason, globally and per real account, plus the unrelated `agent_pending`);
`review_batch` (REST `GET /transactions/review-batch` and MCP); `describe()`;
`whats_new` and the digest ("N transactions need review (X with no category,
Y reconciliation adjustments)", `review.headline`). No client derives the flag
from origin or category.

`review_batch` is lean: newest first, at most 25 rows, each with `id`,
`date`, `account`, `payee`, `description`, `amount`, `status`, `reason`,
`category` (null for a split) and the memories linked to its account or payee
(§3.6), plus `total` and `remaining`. A fixed row leaves the batch by itself;
there is no mark to write.

## 5. Matching engine

Expected transactions reconcile against imported posted/pending reality.

- **Candidates:** same account, date within window (default ±5 days),
  normalized-payee similarity, amount closeness. **Amount is weighted softly**
  — payee + date agreement with a differing amount is still a confident match,
  carrying a variance. The pool is bank reality — `origin='import'` rows and
  the `origin='system'` rows re-derived from them (unlink clones; a
  reconciliation adjustment is `system` too but is excluded as Purser's own
  balancing entry, §3.7) — **plus any live two-leg transfer regardless of
  origin** (#232, decision 56): the
  auto-linker's merges are `system`, a human confirm's carry the confirming
  actor, and both are what a card payment expected on checking must settle
  against. Only the current correction-chain head is eligible: complete
  original/reversal/replacement pairs preserve bank lineage regardless of the
  replacement actor. Originals and reversal halves never settle bills (#419).
  Rows are scored **through the perspective leg** — the leg on the
  account being matched — so a one-leg import and a two-leg merge are
  comparable; a two-leg expected is tried from each of its accounts and the
  best score wins. Two rows that share a counterparty account agree on "who"
  (payee term = 1.0), which is how an expected transfer pairs with a merged
  transfer that carries no payee at all.
- **Tiers:** score ≥ auto threshold → auto-match; mid → `matches.state =
  proposed`, mirrored by a `kind='match'` card in the suggestions inbox (§6,
  decision 86); low → unmatched. A bank row a person **rejected** for an
  expected's slot — or the row that superseded it (its posted successor, the
  transfer it merged into) — is never a candidate for that slot again, in
  either tier; an explicit `match` can still pair them. An open proposal whose bank row
  is live already counts that row in the balance, so its expected is
  **settled pending confirmation** (decision 76): the forecast and the
  digest's upcoming bills leave it out (`matching.proposed_settlements`, the
  `matches` row being the source of truth). A manual match of the very pair
  the matcher proposed confirms that proposal — the unmatched report names
  the pair's bank row (`proposed_posted_id`) so an agent can — while a bank
  row proposed for a different expected is refused, naming it.
- **A schedule's auto-confirm rule (decision 142, #705).** An occurrence whose
  amount or date is an estimate never reaches the auto tier (decision 108), so
  a variable bill, a paycheck or interest asked for review every time. A
  schedule's `auto_confirm` settles such a pair without review: `within` when
  the difference is at most `auto_confirm_amount` or `auto_confirm_percent` of
  the scheduled amount, `any` whatever the amount — always with the dates
  within `auto_confirm_days`, the payee term at least `RULE_PAYEE_MIN` (0.8;
  1.0 for a shared counterparty), and no other candidate or slot within the
  ambiguity margin. The match records `auto_rule` and `decided_at`, the audit
  and the `match.confirmed` event `rule`; `variance.threshold` still fires.
  Setting a rule settles the schedule's waiting proposals at once (the
  matcher re-scores each proposal's own bank row). A rule confirmation is
  listed for 7 days (`GET /matching/auto-confirmed`) and
  `POST /matching/{id}/review` sends it back: the settlement is released as by
  unmatch and the pair proposed again with `review_reason = returned`, which
  neither tier nor a rule settles. A slot in which a person undid a rule
  confirmation (`auto_rule` set, `rejected`, `decided_by` set) is never
  rule-confirmed again. Every proposal records why it was not confirmed
  (`review_reason`: `ambiguous`, `payee`, `estimate`, `difference`), which the
  review card shows when it changes what to check.
- **A fixed amount at a new price (decision 146, #715).** A fixed-amount
  schedule (no statement-cycle sizing) settles in the certain tier whatever the
  amount, and its estimate never moves, so `on_price_change` says what a
  different amount does. `alert` (default): after every matching pass (and a
  person's match) `price_changes.check` reads the schedule's charges — confirmed
  matches at their posted chain heads, from the schedule's account, newest first
  — and when the latest `price_change_confirm_after` (default 2) all differ from
  the schedule's amount and agree with each other, and an older charge exists
  (a first month is often prorated), and none was an occurrence a person already
  knew (pinned, or a statement recorded), it raises a `kind='price_change'`
  suggestion (fingerprint: schedule plus a blind index of the price) and emits
  `recurring.price_changed` (`fixed: true`). Accept sets the schedule's amount;
  reject dismisses that price; the card is withdrawn once it no longer applies.
  A difference counts when it reaches the smaller of `price_change_min_amount`
  (1.00) and `price_change_min_percent` (2) of the amount. `ask`: a certain-tier
  pair whose amount differs that much is proposed instead (`review_reason =
  price_changed`). `ignore`: nothing. A match accept on a fixed schedule whose
  bank amount differs returns `price_change_offer` (unless `ignore`). New
  schedules take `price_change_default`.
- **On match:** expected is voided with `superseded_by` → posted; posted is
  truth (**posted amount wins**); `matches` row records score and variance.
  Variance feeds schedule estimates and threshold events.
- **The bank row moves on, the settlement follows (decision 69).** A match
  may name a `pending` row, and the feed can later void it (§4); as with a
  merge (decision 65), a void row settles nothing. The reconciler captures
  the live match before the void. After it, a **confirmed** match moves to
  the pending's posted successor when no other confirmed match holds that
  row (`matches.posted_id` and the expected's `superseded_by`, audited
  `match.carry` with `reason` `pending_posted`; a proposal sitting on the
  successor yields, and its expected is matched again at once). A
  **proposal** is rescinded (`match.rescind`) and, when the pending posted,
  its expected is matched again at once. Otherwise the confirmed match is
  **released** through `release_settlement` (`match.unmatch` with `reason`
  `pending_vanished` or `successor_matched`): the instance comes back as a
  fresh `expected` clone in its slot (void is terminal) and keeps its pin,
  so the bill is due again and the next matching pass can settle it against
  what the bank really posted. A carry keeps the variance: the successor
  carries the pending's exact amount. The feed acts as the system actor. A
  **manual void** of a matched pending (`transition_status` pending → void,
  #343) runs the same settlement with no successor and `reason`
  `pending_voided`, the voiding token as actor: a proposal is rescinded and
  not re-decided at once, a confirmed match is released with its pin kept —
  the person decided about the bank row, not the instance.
- **What an estimate learns from (decision 69):** a confirmed match counts at
  the live **posted** chain head its bank row leads to — a superseded pending
  to its posted successor, a merged row to its transfer, a corrected row
  (`reverses_id`) to its replacement — read as one amount from the schedule
  account's side (decision 65); a head two matches reach counts once. A
  pending head is provisional and a void head settled nothing, so neither
  counts: a match to a pending row moves the estimate only once the posted
  row lands, and that is when `recurring.price_changed` fires — whether the
  feed posts it or a person does (`POST /transactions/{id}/post`:
  `transition_status` probes every estimated schedule with a confirmed match
  whose bank row leads to the row before the change and emits at most once
  per schedule after it, #330) or a transfer absorb does (`_absorb_row`
  probes the transfer and the absorbed row together: posting a pending
  transfer, or moving a matched pending under a posted one, moves the head
  the same way, #343).
- **Transfer detection (deterministic tiers, 0.5.0):** opposite-amount pairs
  across accounts, in one currency (#386: an equal number in two currencies
  is not the same money, and v1 has no FX), within a date window are the
  candidate pool. The pool is the live one-sided **head of each import
  lineage** (`matching.bank_line_head_clause`, the one filter on which heads
  pairing takes): an import row, or — once a correction replaced it — the
  replacement that carries the bank line on, when automation wrote it
  (origin `rule` or `system`: the categorize pass corrects most posted rows
  that land uncategorized) and its correction chain starts at an import row.
  Never the corrected original, which stays posted beside its replacement:
  merging or absorbing it would leave the replacement live beside the
  transfer and count the money twice; never a replacement in which a person
  or an agent set a category, which is their decision about the row (a
  description or payee edit leaves it uncategorized, and pairable); never a split row
  (decision 87) or a row on a closed account (§3.4) (#386). A match stays on
  the corrected original, the matcher's bank row, so a head is matched — or
  held, decision 65 — through its correction ancestors, and a merge carries
  those matches. Pairs whose
  text also carries a **name signal** — a transfer/payment-style keyword
  token (`transfer`, `xfer`, `tfr`, `payment`, `pmt`, `pymt`, `autopay`) or
  the counterparty account's normalized name — are **auto-linked** during
  import and the daily sweep: one merged transaction with two real-account
  postings (`origin = system`), the one-sided originals voided with links.
  Amount+date-only pairs stay confirm-first candidates (below). **Absorption:** an
  imported row matching an existing transfer's *unbacked* side with a name
  signal is voided into that transfer instead of duplicating it. A side is
  backed — a structural check, no marker column — by a voided child that is
  a bank line (it holds a content hash, or it is a replacement whose
  correction chain starts at an import row: the hash stays on the corrected
  original) or by the converted bank row itself: a bank row converted to
  `[account]` is that account's bank line, the row its reversal names for a
  posted conversion, the transfer itself for a pending one converted in
  place — its own side the account a `transfer.converted` event records
  (emitted by every conversion that makes a transfer of one row, so the
  record outlives the audit retention); for an older conversion the
  `transfer.convert` audit row while it lasts, else the one leg on an
  account of the feed row's connection.
  Reading those sides open voided the next real same-amount row into the
  transfer (#386 review). A manual row converted the same way backs
  nothing, so the bank's own row for it is still absorbed.
  The old "never silent" rule is now **never unlogged**: every auto-merge
  and absorb writes an audit row, emits an event
  (`transfer.auto_linked` / `transfer.absorbed`, payloads carrying the
  originals' prior statuses for exact undo), is visibly badged in the
  register, and is reversible via unlink. Pairs a human explicitly
  unlinked **or rejected** ("not a transfer", decision 102) are suppressed
  from the AUTO paths only — explicit confirm/convert can always link
  them. The auto paths act on **posted rows
  only**: consuming a bank-pending row in a merge would turn the known
  pending→posted rehash edge into a duplicated leg, so pending pairs stay
  confirm-first candidates until they post. Kill switch:
  `transfer_auto_link` (Config registry, default on). The name-signal test is
  `core.matching.has_transfer_signal`, token-boundary aware via space padding
  so `chase` never matches inside `purchase return`.
- **Confirm-first candidates (#386, decision 102).** The candidate list —
  `GET /matching/transfer-candidates`, the register's Link ⇄ flags — is the
  standard-window pairs of `matching.transfer_pool` (held legs with their
  expected's other side, decision 65), found in the plan's (date,
  created_at, id) order, never forming a pair a human unlinked or rejected
  (`transfers._suppressed_pairs`). Posted rows pair first, exactly as the
  plan pairs them; pending rows pair only from what is left, so a pending
  row arriving never takes a posted pair's counterpart (and withdraws its
  card). The suppression acts inside the greedy pairing, as the account
  checks do — the pair window rules the pair out — so a suppressed pair
  never consumes its rows and they still pair with their real
  counterparts. It is a **pure read**: it
  emits nothing and writes nothing, takes `lookback_days` (0 to 36500:
  pairs whose newer leg is at most that old; omitted = the whole history,
  which the register uses) and names each pair's open card, `suggestion_id`. After every
  `auto_link_pass` — the importer, the QIF/CSV import, the daily job —
  `transfers.sync_candidate_suggestions` gives a candidate whose rows are
  both **posted** and whose newer leg is within `TRANSFER_PAIR_LOOKBACK_DAYS`
  = 60 days its one `transfer.candidate` event (`dedup_key` = the card's
  key, and quiet when an earlier event named any rows of the same two
  lineages) and a `transfer_pair` card in the inbox (§6); older pairs stay in the
  register only, and a pair with a pending row waits for both to post — the
  auto paths' own rule, since the bank posts a pending row as a new row and
  a card on the pending pair would only churn. A person rejects a pair
  through its card, or — any candidate, card or not, whatever its age —
  through `POST /matching/transfer-candidates/reject` (write scope). The
  rejection is memory every AUTO path honours: both stages of
  `plan_auto_links` (so a rule's projected count is still the linked count,
  decision 66), an automatic conversion's counterpart (`_counterpart_in`),
  the candidate list and the inbox — and absorbs: a row is never absorbed
  into a transfer converted from the other side of a rejected (or unlinked)
  pair, in the plan's absorb phases or an automatic conversion's absorb
  target, the transfer standing for the row its reversal names
  (`transfers._conversion_sources`). An automatic `[account]` answer whose
  only counterpart in that account is a suppressed pair's other side is
  **no answer** (`transfers.machine_answer_refused`, `MachineAnswerRefused`):
  converted in place, the row would become a transfer to that very account,
  a second copy of the money its rejected counterpart already holds there.
  The categorize pass leaves the row to its next tier, a categorize rule's
  apply-history skips it (`skipped_not_a_transfer` — also when an earlier
  row of the same run took the counterpart a later row's check counted on,
  the one way its commit can differ from its dry run). The pass reads the
  memory once (`transfers.SuppressedPairs`). A pair is remembered
  by **lineage** (`matching.LineagePairs`): each side maps to its root —
  back through correction chains and the rows a void one-sided row was
  superseded by (a pending's posted successor, an unlinked original's
  clone; a merge or an absorb supersedes by a transfer and ends a lineage)
  — and every row of those lineages to the same root, so neither a
  correction (the categorize pass corrects most posted rows), the bank
  posting a pending row nor an unlink makes a rejected or unlinked pair
  new. A lineage whose live row is an open pending also takes in its
  successor in waiting (`lineage.open_pending_successors`, #407): a
  gap-window import (`window_start = None` — the outage repair and
  `POST /connections/{id}/refetch`) skips the reconcile step, so the
  posted row it brings lands beside its still-open pending, superseding
  nothing, while the import's transfer pass runs; the row the reconcile
  step would pick for that pending (`reconcile.find_posted_replacement`'s
  rule — an import posted row on the pending's account with its exact
  amount within `PENDING_MATCH_WINDOW_DAYS`, closest date first, never a
  row another bank line already lives on in, one row per pending in the
  reconcile order) and the rows that carry it on count as the pending's
  bank line until the reconcile step writes the real `superseded_by`. Confirm, the reject endpoint and a card's decision follow stale ids
  along one forward walk (`lineage.current_rows`) to the rows that carry
  the bank lines now. Explicit confirm and convert still link the pair;
  that is the only undo, as it is for an unlink. They never take a
  corrected original: every write that merges, absorbs, converts or
  corrects a row first locks it (`ledger.lock_rows`, `FOR NO KEY UPDATE`,
  rows before the balance watermark) and re-reads it, so a concurrent
  correction and merge of one row serialize, and `ledger.refuse_corrected`
  refuses a row a correction replaced (`ledger.RowChanged`; the automatic
  passes skip such a row and go on). On the
  machine path the counterpart comes from the transfer pool alone: never a
  manual row, never a replacement in which a person or an agent set a
  category.
- **Declared transfer pairs (0.14.0, issue #174, decision 46; per-pair window
  #210, decision 66):** an active `transfer_link` rule names an
  ordered-insensitive account pair for which the **name-signal requirement no
  longer applies**, and may give that pair its own **date window**
  (`window_days`, 0–14; unset = the global ±3 days). Everything else about
  the candidate pool is unchanged and still applies: exact opposite amount,
  posted rows only, cross-account, and unlink and rejection suppression — a
  pair a human unlinked or rejected stays unlinked, because a suppressed pair
  is never formed (it is ruled out inside the greedy pairing, before any
  signal is tested, and its rows stay free for their real counterparts) and
  the rule replaces only the signal test (and, for its own pair, the
  window). The window applies in **two stages, so it never changes
  what the standard window decides**: the absorb and pair phases first run
  over ±3 days exactly as before — there a declared pair links without a name
  signal only when its rule's window covers the gap, so a rule can also
  *narrow* its pair — and only then does a widened rule link its pair farther
  apart, among the rows the standard stage left **without any partner** (and,
  for absorbs, into the open legs it left unclaimed). A row the standard stage
  paired — linked, or left as a confirm-first candidate — is never taken by a
  farther one, and every undeclared pair keeps ±3 days, explicit conversions
  included. `transfer_link` rules are unordered (they carry no conflicting
  action, so a pair is covered if *any* active rule covers it, with the widest
  window among them) and, unlike the other rule types, retroactive for free:
  `auto_link_pass` already sweeps all live one-sided posted rows nightly, so
  an activated rule simply starts being true. That is why activating one
  **requires an explicit confirm of the projected link count** — a merge is
  balance-neutral, so §7.3's drift check cannot detect a bad one, and
  unbounded activation applies a drift-blind operation to all history at
  once. The count is taken **with the rule's window**, by running the pass's
  own selection (`transfers.plan_auto_links`, which `auto_link_pass` then
  executes) with the rule declared and counting the merges *and* absorbs it
  justifies — so the number confirmed is the number linked, and
  `preview_rule` / `POST /rules/preview` given a pair return that same count
  before the rule exists. An active rule's pairing scope (pair,
  `amount_exact`, `effective_from`, `window_days`) is frozen: an edit is
  refused until the rule is disabled, so widening it goes back through the
  confirm. `effective_from` bounds the blast radius. Motivating cases:
  recurring brokerage ↔ checking transfers whose feed descriptors ("BROKER TRANSFER
  LLC MONEYLINE" / "MONEY LINE RECEIVED EFT") carry no transfer keyword and
  fail the counterparty-name test; a monthly checking → card autopay whose
  legs posted four days apart (#210).
- **Apply-history covers all live history; the preview is a sample (#356).**
  A `categorize` or `rename` rule reaches history only through an explicit
  `apply-history`, which walks **every** live row in keyset batches
  (`(date, id)` descending, no cap) and reports `scanned`. Its dry run and
  its commit select from the same walk, and selection finishes before
  anything is written, so decision 35's preview-exactness holds. A predicate
  on payee or description text is pre-filtered by the search text cache
  (§9, decision 135; #141 phase 1c): each word of the rule's normalized text
  must appear in the folded field, which every row the rule matches
  satisfies (`normalize_payee` text is folded text with everything outside
  a-z and 0-9 made a space), so only those live rows are loaded, in the same
  order, and the unchanged per-row checks decide; `scanned` is still the
  live-row count, and the trade-rule projection (`project_matches`, decision
  119), which runs the dry run, gets the same speed-up. With the cache, the
  predicate preview (`preview_rule` / `POST /rules/preview`) covers all
  history for such a predicate (`scan_capped` false); without it (a process
  that never builds one, or before it is built) and for a predicate with no
  text, the preview is a windowed sample of the newest 5,000 live rows and
  says so with `scanned`/`scan_capped`, and apply-history walks every row.
- **A transfer schedule is a pair signal (issue #270, decision 65):** an
  instance of an active schedule with a counterparty (§6) **covers** a pair
  when it names the same two accounts in the same direction, exactly the
  pair's amount, and both legs sit inside the ±3-day transfer window of its
  date. In the standard stage's pair phase it replaces the name-signal test
  exactly as a `transfer_link` rule does — everything else still applies;
  absorption keeps the name and rule signals, and the widened stage admits
  declared pairs only — and the auto-link records `signal`
  (`rule:<id>` > `name` > `schedule:<id>`, the first that applies: a covering
  declaration is credited first, as in the absorb phase and the projected
  count). It needs no activation confirm because it cannot sweep history: an
  instance vouches only while it is open (materialized ahead, or overdue) or
  for a pair holding the very row that settles it, and the merge it covers —
  in either stage, whatever linked it — settles it at once through the
  ordinary matcher, so it covers one merge. Exact amount keeps an estimated
  instance whose bank amount differs out; that pair links by name, by rule,
  or by confirm.
- **Held legs stay in the pool; the settlement follows the bank line
  (decision 65).** The nightly job matches before it links, so when the two
  legs of a scheduled transfer post on different days the first is usually
  already matched (proposed — exact amount and date alone score 0.55 — or
  auto) to the two-leg instance when its counterpart arrives. A one-sided
  bank row whose live match is to a plain expected transfer, on one of its
  sides in the same direction, is **held**: it stays in the pairing pool —
  both pair phases of `transfers.plan_auto_links` (and so a rule's projected
  count), the candidate list, a conversion's counterpart — but pairs only
  with a row on that expected's other account, never with another held row
  (`MatchInput.pair_account_id`, enforced inside the greedy pairing loop,
  not after it), and is never absorbed. Every merge carries the originals'
  matches: a **confirmed** match whose expected the merge covers moves to
  the merge (`matches.posted_id` and the expected's `superseded_by`, audited
  `match.carry`); a **proposal** names a row that no longer exists, so it is
  rescinded and its expected re-matched at once (on the merge, an auto match:
  a shared counterparty is payee agreement); any other confirmed match stays
  where it was decided. The instance is settled exactly once, by the merged
  transfer, and a matched merge settles nothing else. A row held for a bill
  never leaves its bill.
- **A manual confirm proposes a payee-scoped pair rule (#271, decision 67).**
  Purser keeps no hidden memory of confirmed transfers. An ordinary
  `confirm_transfer` (REST and MCP; a split proposes nothing) upserts one
  `transfer_link` suggestion (§6) whose draft is a rule for the confirmed
  account pair with `payee_scope_id` = the outgoing row's payee (else the
  incoming one's; no payee → no suggestion), resolved through its aliases.
  A **payee-scoped** declaration covers a candidate pair only when either
  leg's payee is in the scope payee's alias group (`rules.alias_group`,
  resolved when the rule loads), so a rename whose apply-history aliases the
  payee keeps the rule in scope; `pair_declared` / `declared_window` take the
  legs' payees for exactly this test, and nothing else about the two stages
  changes. The scope only ever narrows a pair, and it is part of the frozen
  pairing scope and of the activation projection. Nothing links because of a
  confirm until a human accepts the suggestion (a DRAFT rule) and confirms
  its projected count, and unlinking a confirmed pair leaves no behaviour to
  unlearn: there is only the visible, rejectable suggestion.
- **Split loan payments (decision 62, §3.3):** unequal legs never auto-link,
  absorb or pair as candidates — every automatic path above requires exact
  opposite amounts. An explicit `confirm_transfer` with `remainder_category`
  joins them, keeping both bank amounts exact and booking the difference to
  that interest/fee category; same lineage and unlink as any confirm.
- **Unmatched reporting, both directions, with aging:** expected-but-missing
  (late bills) and posted-but-unexpected (new-spend triage).

## 6. Schedules & forecasting

- **Attention evidence (#520):** detector-owned recurrence cards expire with
  their evidence, and complete scoped scans audit withdrawal of unsupported
  patterns. A renewed pattern may reopen its withdrawn card; accepted and
  rejected decisions remain durable, and agent proposals do not expire this way.
  Detection distinguishes four-week calendar drift from monthly billing and
  rejects mixed-sign histories. A changed latest amount after a stable history
  is proposed explicitly with a verification warning, retaining historical
  median/range as evidence. Loan/investment-side patterns warn about internal
  allocations. Refund/reward/dividend/earned-interest credits are excluded from
  amount-and-date-only transfer candidates, with explicit linking still available.
- Open match inbox lists and counts require a live proposal and live expected/
  bank rows. Displayed variance is the current signed bank leg minus the expected
  leg. Dashboard groups are lazy, account-filterable and age/strength-sortable;
  failed checks are incomplete results, never all-clear. Per-account review
  summaries use the one needs-review predicate (§4, decision 141); global
  totals count each transaction once.


- **Occurrence certainty (decision 108, #512)** annotates existing expected
  transactions, never a new ledger type. `instance_certainty` records an immutable
  original amount/date, basis, observation window and capture time; migration
  snapshots are explicitly `original_backfilled`, not invented initial estimates.
  Rematerializing a released slot and cloning an unmatched occurrence retain the
  original. Encrypted history retains superseded confirmation evidence after edits
  and resets. Amount and date each expose `estimated` or `confirmed` independently.
- A declared fixed rule supplies its known amount/date; `date_type=estimated`
  marks approximate arrival dates. A detected pattern is inferred while it is a
  suggestion; once a person accepts it, its schedule's rule is declared like any
  other: `rule_states` reads `amount_type`, `date_type` and statement-cycle
  sizing only, never `source` (decision 144). Historical inference alone is never
  confirmation evidence. A generic override estimates only the changed
  dimensions; it does not invent confirmation. A statement confirms amount only.
- `PATCH /schedules/instances/{transaction_id}/certainty` / MCP
  `update_occurrence_certainty` accepts independent amount/date objects (state,
  source, as-of, evidence note, optional value), with write scope and
  `schedule.certainty_update` audit. It changes only this occurrence and never
  posts it. Explicit confirmation protects that dimension from refresh; it does
  not introduce a blanket pin on the other dimension. Confirmed occurrences
  survive rule-slot removal until explicitly reset/skipped. Existing blanket
  pins from ordinary overrides still hold. Reset clears current evidence and
  restores the rule, retaining original and historical evidence.
- `GET /schedules/instances/{transaction_id}/certainty` and MCP
  `get_schedule_occurrence` expose the original, current evidence, linked actual
  and original-to-actual amount/timing variance (positive days means later).
  Schedule detail separates live `instances` from the latest 50
  `matched_instances`. A proposed match reports `pending_review`; a confirmed
  link to a pending bank row reports `matched_pending`, never posted actual.
  `matched` names a posted actual. Unmatch copies both certainty and statement
  evidence to its replacement occurrence; only reset discards current confirmation.
- **Projected evidence (decision 109, #518)** addresses an occurrence by
  `(schedule_id, occurrence_date)`, including beyond the 60-day materialization
  horizon. `GET/PATCH /schedules/{schedule_id}/occurrences/{occurrence_date}/certainty`
  and the existing occurrence MCP tools accept this identity without a transaction
  UUID. This path only annotates existing calculated values: a supplied unequal
  value is refused, including after materialization. It creates no transaction,
  pin, posting or match and never changes another slot. Empty writes, blank notes,
  future as-of dates and historical confirmation are refused. `clear` removes
  only the named dimensions' evidence, keeping values and history.
- A fixed Decimal rule value can therefore be explicitly **estimated** for any
  projected or materialized slot, with source/note/as-of/actor. Calculation stays
  `fixed`; certainty-only evidence never switches to a history estimator or
  reports a value override. Unannotated fixed rules retain their legacy defaults;
  this is the per-slot annotation path, not an automatic rule-wide reclassification.
- The first projected evidence write retains the then-current projection,
  calculation basis and observation window as a **first retained snapshot**, with
  the actual capture time (no invented earlier evidence). Reads never capture it.
  Materialization transfers that snapshot, evidence and encrypted history into
  `instance_certainty`; a pre-existing instance original takes precedence.
  Released slots carry evidence/history back for rematerialization. Cleared or
  superseded evidence remains historical. Changed values show retained evidence
  as estimated with its `evidence_value`, never silently confirmed. Explicit
  confirmed dimensions still protect materialized values per decision 108.
- Slot writes and materialization serialize by a transaction-scoped advisory lock
  per schedule, with a second holder lookup after waiting. Metadata-only instance
  writes lock the transaction without editing the ledger or refreshing `next_due`.
  Migration 0048 creates an empty metadata table and a nullable basis discriminator;
  no financial rows, prior originals or evidence are rewritten.
- Forecast events, including projected slots, expose certainty. REST and the
  daily resource include evidence; compact MCP events include both dimension
  flags and basis, with the occurrence tool for detail. Amounts, originals and
  variances use the forecast account's perspective. The UI's accessible Estimate
  details identify the uncertain dimensions and evidence, and separate confirmed
  upcoming occurrences, proposed matches and matched actuals. A call that
  withholds amounts or descriptions (§9) loses evidence, original values and
  variance as well.
- Matching requires compatible account, currency, direction and counterparty at
  the final write boundary as well as scoring. Estimated dimensions cannot
  auto-resolve an occurrence. Candidates within 0.10 of the best score, including
  competing recurrence slots, require review. Confirmation locks the expected
  and bank rows and rechecks live ownership; the existing one-live-match indexes
  prevent double settlement. Proposed-match forecast suppression remains exactly
  decision 76's per-account behavior. Reject/unmatch restores the expected
  contribution; a matched occurrence contributes no duplicate cash flow.


- Recurrence is RFC 5545 RRULE (parsed/expanded with `dateutil`), anchored on
  the schedule's persisted `dtstart` (#231, decision 55): `FREQ` must be
  `DAILY` or coarser (sub-daily rules are rejected at 422), and the RFC
  `UNTIL=…Z` form is accepted.
- **Rule vs instance (decision 55).** The schedule is the durable rule;
  instances materialize as `expected` transactions on a rolling horizon
  (`MATERIALIZE_HORIZON_DAYS`, nightly + on activate/edit), idempotent on
  `(schedule_id, occurrence_date)` across every status. Instances are what a
  user edits: **override** (amount/date via the ordinary transaction edit;
  a transfer instance moves both legs, its amount read from the schedule
  account's side unless the edit names the other — §3.3, decision 78)
  pins the instance (`schedule_pinned_at`) and the rule never touches its
  amount, date or slot again; **reset** (`reset_instance`, write scope,
  decision 79) undoes that — the pin is cleared and the date (its slot),
  name, payee, category and current estimate are the rule's again, or the
  instance is voided and its slot released when the rule no longer produces
  the slot or estimates nothing (an instance whose legs lost the rule's
  shape is released and its slot materialized afresh), audited
  `schedule.instance_reset`; **skip** (void) keeps the slot filled so the
  occurrence does not come back; **mark paid** is a manual match. **Labels
  follow the rule** (decision 79): a description or payee edit does not pin,
  and renaming a schedule or changing its payee relabels every live
  instance, pinned ones too, whose description still equals the old name or
  whose payee still equals the old rule payee (normalized) — a label the user
  set differs and is kept; audited as one `schedule.relabel` row. Since
  decision 110 a schedule is entered as a **payee** and a **memo**; its name
  is the derived label (memo, else payee, else a transfer's counterparty
  account), so a payee or memo edit is what renames it. A payee-less flat
  schedule (memo only) still uses its label as its instances' payee, so it
  feeds match scoring (§5) and `whats_new`'s bills-due list. The rule side: **estimated**
  schedules refresh their live un-pinned instances whenever the estimate
  moves (audited `schedule.refresh`) — the estimate reads posted chain heads
  only (§5, decision 69); a rule **edit** resyncs — slots the new
  rule no longer produces are voided *and released* (`occurrence_date =
  NULL`, audited `schedule.resync`) so a later rule can fill them again,
  survivors are re-estimated, missing slots materialize; **pause** releases
  every live un-pinned instance and **resume** re-materializes; **end** is
  terminal (`ended_at`). Pinned instances survive all of it — they are the
  user's rows, skipped explicitly or not at all. `next_due` is a cache of the
  earliest live instance (an overdue one is still due), else the next rrule
  occurrence, refreshed by materialization and by every instance write path
  (edit, void, match, unmatch).
- **Transfer schedules (decision 56).** A schedule is flat (`category_path`)
  or a transfer (`counterparty_account_id`, the other real account), never
  both. Transfer instances are two-leg `expected` transfers — the schedule
  account's leg is `amount` (negative = leaves it), the counterparty leg its
  negation — so they appear in both accounts' forecasts and match the merged
  transfer the bank rows auto-link into (§5); the `whats_new` week of upcoming
  bills reads such an instance from the schedule account's leg, the paying
  side, so a card or loan payment is a bill there and a transfer into the
  schedule's account is not (#357). The schedule is itself the
  signal that links those bank rows, opaque descriptors and legs that post on
  different days included, and the merge settles the instance once (decision
  65); a schedule's matched history reads one amount per settling row, from
  the schedule account's side, so a two-leg merge never feeds an estimate an
  opposite pair. `estimate_basis =
  counterparty_balance` sizes the instance from the counterparty's reported
  balance ("pay the card in full"): a card owing money has a negative balance,
  which *is* the checking leg; nothing owed means no instance until it goes
  negative again, and the estimate refresh keeps live instances on the
  balance as it moves. That is the card's *current* balance, not its
  statement: the statement balance from the last close is **recorded on the
  instance** (decision 80) — `record_statement_balance` (REST `POST
  /schedules/statement-balance`, MCP `record_statement_balance`, commit
  scope, credit cards only) addresses the payment by id or by the card plus
  the statement's due date (the live instance of a transfer schedule paying
  that card nearest it, within `STATEMENT_DUE_WINDOW_DAYS` = 14; an equally
  near pair is refused), moves both legs through the ordinary transfer edit
  (the card leg takes the balance, decision 78), pins the instance and keeps
  the figure, its closing date and its source in `instance_statements`,
  audited `schedule.statement_balance`. `reset_instance` drops it, and
  `matching.release_settlement` copies it onto every clone (decision 108). A loan payment, or any other correction, is an ordinary override.
  Either way the exact amount is also what lets the instance vouch for its
  bank pair, since decision 65 needs it. Changing a schedule's shape releases every un-pinned
  instance (their legs are wrong) and re-materializes.
- **Card payments sized from the statement cycle (#674, decision 136).** A
  credit card may carry `statement_close_day`; a transfer schedule paying it
  may set `payment_amount` and `later_estimate` (both or neither). With both
  in place the schedule is *cycle-sized* and every slot gets its own amount
  (`purser.cycles` over the pure `purser.core.cycles`); without them, or
  while the card has no closing day, the estimate basis sizes every slot as
  before. The statement a payment pays is the close after the rule's
  previous slot and on or before this one (no grace-period constant). The
  closing balance counts POSTED chain-head rows only (a statement leaves
  pendings out). Per slot, after a recorded statement and an override:
  (1) the close has passed → what remains of that statement, the balance
  owed at the close less every credit, refund and payment posted since,
  never below zero (`statement_close`); (2) the first slot whose close is
  ahead → the card's reported balance now, less the closed statements still
  to be paid, plus the average daily spending of recent cycles until the
  close (`cycle_projection`); (3) later slots → `later_estimate`: the mean
  of the last `later_window` statements (default 6, a statement with
  nothing owed counting as zero; `statement_average`), the statement a year
  earlier when the history reaches it (`same_cycle_last_year`, else the
  average) or the schedule's amount (`fixed`). `payment_amount` then
  applies: `statement_balance` pays the figure; `fixed` pays the schedule's
  amount, never more than a known statement; `minimum_due` pays a recorded
  statement's `minimum_due`, else the schedule's amount; `current_balance`
  pays the card's balance on the first unpaid slot and the later estimate
  after. A card with no usable history falls back to the schedule's estimate
  basis. The nightly refresh moves a live, un-pinned instance to its slot's
  plan exactly once its statement has closed, and otherwise only past 5% (and
  1.00) of its amount, audited `schedule.refresh` with
  `statement_cycle: true`; setting or changing `statement_close_day`
  resizes that card's cycle-sized schedules at once. A new *estimated*
  payment to a card that has a closing day defaults to `statement_balance` +
  `statement_average` (also an accepted detection suggestion); fixed
  schedules stay fixed. Later-estimate slots carry the range band over the
  past statements (decision 85). `GET /accounts/{id}/statement-cycle` and
  MCP `card_statement_cycle` suggest a closing day — the day of the latest
  recorded `statement_date`, else the day whose closing balance equals a
  majority of at least three full payments (`core.cycles.fit_close_day`) —
  and list the latest statements; the suggestion is never applied for the
  user. `record_statement_balance` takes `minimum_due`, and returns
  `close_day_hint` when its `statement_date` disagrees with the card's
  closing day.
- **Suggestions (decision 57).** Detection — recurring payee/amount/cadence
  patterns in history — and `create_schedule` with `propose=true` do not create
  schedules; they land **suggestions**: one row per fingerprint (the account
  plus who it is with — `acct:<id>` for a transfer, `payee:<blind index>`
  otherwise) carrying a typed `ScheduleDraft`, evidence, a deterministic
  confidence, `seen_count`, snooze, and the decision. Re-detection upserts
  the open row; a rejected row is durable suppression (`reject_scope =
  counterparty` covers the whole (account, counterparty) pair); a pattern an
  existing schedule already covers is never suggested, and a `propose=true`
  `create_schedule` for a payee or counterparty the account already has a
  schedule for (active, paused or ended) is refused with a 422 naming that
  schedule (#250). An agent's proposal carries no confidence — NULL, since
  nothing scored it, so it sorts after scored rows and its card claims no
  certainty — and may carry a `note` of up to 200 characters, its evidence
  for the person deciding (a statement line, say), kept in the encrypted
  evidence and surfaced as `evidence_summary.note`. `decide` is commit
  scope: `accept` / `edit_then_accept` apply the draft through
  `create_schedule` unchanged (edits validated by the same schema) and record
  the schedule as `result_entity_id`; `reject` is remembered; `snooze` is a
  date and never auto-accepts. Proposing is the caller's choice per call
  (#436): an agent acting on its own initiative proposes, the user (or the
  agent on the user's request) decides. A suggestion is decided only through
  `decide` (REST `POST /suggestions/{id}/decide`, MCP `decide_suggestion`):
  the one-release wrappers that also took a suggestion id — MCP
  `confirm_schedule`, REST `POST /schedules/{id}/activate|reject` — were
  retired in 0.18 (#347), and a paused schedule resumes through `POST
  /schedules/{id}/resume` or MCP `end_schedule(action="resume")`. Events
  `suggestion.created` (dedup_key = fingerprint) and
  `suggestion.decided`; `whats_new` carries the open count, `list_recurring`
  and forecast coverage the open schedule count. A suggestion's `headline`
  (REST, MCP, the propose and detect responses, the digest) is presentation,
  composed when served: it names accounts as people know them (#552; a path
  no account carries reads as its last label in words) and keeps amounts as
  plain decimal strings, the spellings the privacy scrubber removes (§9); a
  schedule draft whose `amount_type` is `estimated` reads "≈ −95.00" (U+2248,
  a space, the amount with a real minus sign U+2212, #556), the mark the admin
  UI and the widgets give an estimate (shown "≈ −$95.00", read to a screen
  reader as "estimated"), and `privacy.amount_forms` knows that spelling. A
  name, unlike a path, is not an identifier the scrubber leaves whole, so a
  payee named like an account is replaced there too, the safe direction. The
  draft is identity: it keeps the paths accept applies and other calls take.
- **Suggestion kinds (decision 67).** `kind` selects the typed draft and the
  apply: `decide` dispatches on it. `schedule` carries a `ScheduleDraft` and
  accepts into `create_schedule` as above. `transfer_link` (source
  `confirm`, #271) is proposed by a manual transfer confirm (§5): its
  `TransferLinkDraft` is the rule — `from_account`/`to_account` (paths),
  `payee`/`payee_id` (the scope), and `amount_exact`/`window_days`/
  `effective_from`, unset unless edited (the only editable fields: the pair
  and payee are the suggestion's identity). Its fingerprint is the UNORDERED
  account pair plus the alias-resolved scope payee, so repeat confirms in
  either direction refresh one open row (`seen_count`, the confirmed pairs as
  evidence) and a later alias is caught by comparing alias groups, not
  fingerprints. Accept creates the rule through `rules.create` as a **draft**
  and reports `project_links` for it; it activates only through
  `rules.set_state` with that count confirmed (decision 46) — never from the
  inbox. Reject is remembered (`exact` = this pair and payee group,
  `counterparty` = this pair, any payee); a `transfer_link` rule already on
  the pair for that payee group (draft, active or disabled — an archived rule
  is a deleted one) suppresses a proposal; snooze is a date as for
  schedules.
- **Match cards (decision 86).** `match` (source `detected`, detector
  `matcher`) mirrors an open match proposal; the `matches` row stays the
  source of truth, because a proposal *holds* its rows (the one-live-match
  indexes, the candidate pool, decision 65's holds, the carries). Its
  `MatchDraft` is the pair as the card shows it — `expected_id`/`posted_id`,
  the `account` both were scored on, a `label`, each row's date and amount
  there, the `variance` — and the confidence is the match score; nothing is
  editable (`edit_then_accept` is refused: another bank row is `match`). The
  fingerprint is the slot for a schedule instance (`match:slot:<schedule>:
  <occurrence>:<bank row>`, which an unmatch clone keeps) and the expected
  otherwise (`match:tx:<expected>:<bank row>`). The matcher writes the card at
  the proposal insert, and a **sweep** at the end of every matching pass
  (`sync_match_suggestions`) creates the missing ones — the backfill for
  proposals made before cards existed — and **withdraws** an open card whose
  proposal is gone or no longer actionable (its expected skipped, its bank
  row voided). A bank row held for an expected transfer (decision 65) gets no
  card while its other leg can still arrive (`TRANSFER_WINDOW_DAYS` from its
  date): the merge usually settles it. Every path that moves a proposal off
  `proposed` calls one hook, `suggestions.on_proposal_closed` — the sibling
  rescind and the confirm in `_execute_match`, `reject_match`, `_rescind`
  (the feed's and a manual void's, decision 69), `_carry_settlements`, and
  unlink's `_release_settlements_of`: a token's confirm makes the card
  `accepted` (`result_entity_type = match`), a token's reject `rejected`
  (exact — written even when the proposal had no card), and any system
  action `withdrawn` (audited `suggestion.withdraw`). `decide` on a card
  confirms the proposal (`confirm_match`) or rejects it (`reject_match`, `reject_scope` must be
  `exact`), passing the card so the hook skips it; snooze only hides the card
  — the proposal stays live and keeps settling its instance in the forecast
  (decision 76 reads `matches`, never the inbox). Deciding a card whose
  proposal is already gone withdraws it and answers 422. A **rejection is
  memory**: the matcher's candidate selection drops a rejected bank row for
  that slot, and the row that superseded it (§5). A re-proposal of a
  withdrawn or accepted pair re-opens its card. The bespoke paths stay —
  REST `/matching/proposed`, `/{id}/confirm|reject` and `match` are the
  ledger operations the card calls — and `match.proposed` is still emitted
  beside `suggestion.created`.
- **Split cards (decision 118).** `split` (source `detected`, detector
  `split_like_last_time`, no confidence) asks "split like last time?" for a
  new bank row. After every feed import and in the daily matching job,
  `splits.sync_split_suggestions` looks at posted plain rows whose lineage
  starts at a downloaded row, left as automation wrote them, dated within
  `CARD_WINDOW_DAYS` = 30: when the payee's most recent live split on the
  same account (within `TEMPLATE_LOOKBACK_DAYS` = 120) was made by a person
  or an agent — never a QIF import's — it lands a card. "The payee" is its
  alias group (decision 46's rename, `rules.alias_group` plus the payee
  itself, resolved at each sweep; decision 130), for the template, the rows
  considered and a `counterparty` rejection alike. Its `SplitDraft` is
  the row, the template split and the lines: the template's, with the
  amount difference on its largest-|amount| category line (dropped if it
  reaches zero; no card when there is no category line to take a
  difference or fewer than two lines remain), account lines keeping their
  amounts and naming the one exact backing row when exactly one is free
  near the row. The fingerprint is `split:<first row of the bank row's
  correction chain>`, so the categorize pass correcting the row keeps the
  card. Accept applies the lines through `splits.split_transaction` on the
  row that carries the bank line now; `edit_then_accept` takes edited
  `lines` (the editor opens prefilled and saves through the card); reject is
  remembered (`exact`, or `counterparty` = this payee's alias group on this
  account);
  snooze is a date. Never automatic. A card whose row was split, linked,
  corrected or voided is withdrawn — at once when the row is split by hand,
  else by the next sweep.
- **Transfer pair cards (decision 102).** `transfer_pair` (source
  `detected`, detector `transfer_pairing`, no confidence: nothing scores a
  candidate) is a confirm-first transfer candidate (§5); the candidate list
  stays the source of truth, recomputed from the ledger. Its
  `TransferPairDraft` is the pair as the card shows it — `outgoing_id`/
  `incoming_id`, `from_account`/`to_account` (paths), the `amount` moved
  (positive), both dates, `date_gap_days` and both bank texts — and nothing
  is editable (`edit_then_accept` is refused: another pair is
  `confirm_transfer`). The fingerprint is the candidate's pair key in plain
  text (`transfer_pair:<low id>:<high id>`) over the first rows of the two
  correction chains (`matching.card_keys`): the plain pair key — the
  `dedup_key` `transfer.candidate` has always carried — for rows never
  corrected, and a correction since keeps the card, its snooze and its one
  event, the draft refreshed to the replacement; `subject_account_id` is the
  account the money left, `counterparty_account_id` the one it reached; an
  account move re-points the draft's paths at once, as it does a schedule's
  or a transfer link's (`ledger.accounts._repoint_suggestion_drafts`).
  Creating a suggestion never fails its caller over a race (any kind): the
  insert is `INSERT … ON CONFLICT (fingerprint) DO NOTHING`, so when two
  passes — an import and the daily job — find the same new fingerprint, the
  second waits for the first and reads its row back instead of rolling back
  its whole import or job; a schedule suggestion lost that way is refreshed
  with the loser's draft, as a later upsert would be. No SAVEPOINT: its
  release runs the session's commit hook (a balance recompute) at each new
  row, and more than 64 overflow the backend's subtransaction cache. The
  sync after each auto-link pass creates the card — or re-opens a withdrawn
  one, keeping any snooze it carried — for a pair whose rows are both posted, while its newer leg is within
  60 days (an imported history must not flood the inbox), and **withdraws**
  an open card whose pair is no longer a candidate at all (a row linked,
  absorbed, matched to a bill, corrected or voided; the pair unlinked; a
  closer row paired instead); a card that only ages past the window stays
  until it is decided. `_merge_transfer_pair`
  closes cards at the merge: the merged pair's open card is `accepted` only
  for an explicit confirm of that pair — `confirm_transfer`, REST or MCP,
  the register's Link ⇄ — with `result_entity_type = transaction` (the
  merge); any other merge withdraws it, whoever ran it: the auto-linker, a
  conversion on the machine path (the categorize pass, a rule's
  apply-history) even under a token, or an `[account]` edit that picked the
  counterpart itself (audited `suggestion.withdraw` with reason
  `transfer.convert`). Any other open card naming either original is
  withdrawn. A decision acts on the rows that carry the card's bank lines
  now (`lineage.current_rows`: a correction since the last refresh).
  `decide` accepts through
  `confirm_transfer_and_propose`, passing the card so the merge leaves it
  alone: the result is the merged transaction, the response carries the
  `transfer_link` suggestion the confirm chained (decision 67). It rejects exactly (`reject_scope`
  must be `exact`): "not a transfer", the memory §5's AUTO paths honour.
  Snooze only hides the card. Deciding a card whose rows no longer pair (both
  live in the pool, exactly opposite, inside the window — `live_transfer_pair`,
  regardless of a closer third row) withdraws it and answers 422; cards are
  made of posted pairs only, so none waits on a pending row. A
  rejection has no undo but an explicit link, as in decision 86. Neither
  `match` nor `confirm_transfer` retires: `confirm_transfer` stays the only
  path for a split loan payment, whose unequal legs are never candidates.
- **Detection v2 (`core/recurrence.py`, #234).** History (live pending/posted
  rows that are not schedule instances, 400 days) is grouped per **(account,
  counterparty)** over the account's perspective leg: one-sided rows by
  alias-resolved payee, two-leg transfers by the other real account —
  proposed once, on the payer's side. Same-day rows are summed (split legs).
  Cadence buckets: weekly, every two weeks, **semi-monthly** (the days of
  month cluster into two groups while the weekday drifts →
  `BYMONTHDAY=d1,d2`), monthly, every two / three / six months, yearly (two
  occurrences suffice). A gap that is a whole multiple of the period is a
  *miss*, not a disproof: a run is regular when ≥ 80% of gaps sit in the
  bucket and misses are rare; a pattern whose last occurrence is older than
  1.5 periods is lapsed and never proposed. **Amount is evidence, not a
  gate**: a coefficient of variation ≤ 5% is a `fixed` amount at the median,
  anything else `estimated` (`counterparty_balance` when the counterparty is
  a card, else `rolling_avg_3`). Confidence is deterministic — 0.4 ×
  evidence (occurrences / 8, capped) + 0.35 × in-bucket ratio + 0.25 × (1 −
  cv) — and ≥ 0.4 proposes. `dtstart` is the last occurrence; the draft
  carries the rows' most common category. Triggers: nightly
  `schedules.detect_daily` (07:05 UTC, after matching/auto-link and
  materialize, before the shortfall scan), `POST /schedules/detect` / MCP
  `detect_schedules` (write), and the **new-liability hook** — creating or
  mapping a `credit_card`/`loan` scans merged transfers to it and one-sided
  outflows whose payee names it (`core.matching.mentions_counterparty`,
  loose form) and lands `source = account_added` suggestions. Money stays
  `Decimal` throughout (the spread is a Decimal population stdev).
- Bill sources by design: manual · detected · **agent-written via MCP** (the
  reference OpenClaw skill parses statement emails and calls
  `create_schedule` / expected-transaction upserts — server never parses
  email) · future provider plugin seam (FDX / Plaid Liabilities if they become
  consumer-reachable).
- `forecast_balance(account, horizon)` = current balance + live expected
  instances on the account + **projected** rule occurrences for slots past the
  materialized horizon (#235: every active schedule touching the account,
  either side of a transfer, expanded on the fly for slots that hold no
  instance of any status — a skipped slot stays silent, the counterparty side
  sees the negated leg) → daily series with annotated events, honoured up to
  365 days — `schedules.validate_horizon` (1..`FORECAST_MAX_DAYS`) is the one
  horizon check, run by the tool, the `purser://forecast` resource and
  `forecast_account`, with REST bounded by the same constant (decision 77).
  Events carry `projected` (no row yet) and `overdue` (dated before
  today, still due, lands on day 0) and `basis`, where the amount comes from
  (`schedules.instance_basis`, decision 80): `statement` (a recorded card
  statement still sets it), `override` (a pinned instance), else the rule's —
  `fixed` (a non-schedule expected row too) or the schedule's estimate basis
  (`last`, `rolling_avg_3`, `rolling_avg_12`, `counterparty_balance`). REST and
  the `purser://forecast` resource carry it on every event; the MCP payload
  only for `statement` and `override`. **Estimate range band** (decision
  85): an event whose amount the rule estimates — an un-pinned instance or a
  projected occurrence of an `estimated` schedule — carries `range` (low,
  high) = `core.forecasting.estimate_range`, the min and max of the newest
  `ESTIMATE_RANGE_WINDOW` = 6 settled amounts (`matched_actuals`, posted
  heads only) together with its own amount, from at least 2 actuals and only
  when they differ; a card payment's band is therefore its past payments
  together with the card's current balance. Fixed amounts, pinned
  instances, recorded statements and non-schedule rows carry none, and the
  counterparty side of a transfer sees the band negated, ends swapped.
  `schedules.schedule_estimate` (amount, basis, actuals) is the one
  estimate, cached per schedule across a forecast; `instance_amount`
  delegates to it. When any event in the horizon is ranged, a pessimistic
  pass (every ranged event at its low) and an optimistic pass (at its high)
  give each day `low`/`high` and the forecast `pessimistic_low` /
  `optimistic_low`; MCP events carry `range` only when ranged, `low.range`
  is `{low, high, low_date}`, and when the pessimistic low crosses the floor
  the point low does not, the headline names the driver ("could dip to … if
  Citi payment comes in high" — the ranged event on or before `low_date`
  with the largest adverse spread; an inflow "comes in low"). Shortfall
  alerts stay on the point series. The MCP payload lists the events that
  fit its character budget — the one that makes the low always, then the
  largest, optionally only those at or above `materiality` — and accounts
  for the rest in `omitted {count, net}` beside `end_balance` (decision 77);
  the payload carries `coverage`
  (`schedules_active`, `instances`, `projected`, `suggestions_open`,
  `matches_pending`) and the headline names a flat line for what it is when
  nothing is modeled. **An instance an open proposal settles pending
  confirmation is left out** (decision 76) — overdue or due inside the ±5-day
  match window alike: its proposed bank row is live (pending or posted, not
  superseded) and posts to the account, so it is already in the opening
  balance, and the line is exactly what confirming the match would give
  (the posted amount wins; a variance is never carried as a remainder). A
  valuation account keeps such instances, its opening figure being a stated
  value. They are counted in `coverage.matches_pending`, with their net in
  `matches_pending_net` (present only when nonzero), and named in the
  headline; a rejected proposal brings the instance back on the next read.
  **Deterministic only** in v1. Crossing `accounts.min_balance` emits
  `forecast.shortfall` (nightly, 30 days, accounts with a floor only; the
  floor is editable, §3.4).

## 7. Feed layer

Two feed paths land in the **same** raw-first pipeline (every payload archived
verbatim in `raw_fetches`; the importer derives transactions by content-hash;
ledger, matching, forecasting, net worth, and MCP are unchanged): Connect
(SimpleFIN, background sync) and manual QIF import.

Manual QIF/CSV uploads are raw-first as of migration 0023 (issue #127,
decision 53): `import_qif` archives the verbatim file to `raw_fetches`
(`source='qif'|'csv'`, no connection) before any ledger write, skipping the
archive when an identical prior upload exists (content-hash idempotent on
the envelope, mirroring the ledger's dedup). The ledger rows a manual import
creates keep `source_fetch_id` **NULL** — doubly load-bearing: PR-7's cutoff
queries and the "no category" review reason (§4, decision 141) both read a
non-NULL `source_fetch_id` as "feed row".

**Retired-origin rows (issue #284, decision 72).** The rows the removed
Direct-to-Bank ingest wrote carry `source_fetch_id` NULL too — migration 0010
purged their captures (decision 25) — so decision 45's feed repair, which
selects by fetch, cannot reach them, and nothing else may remove a posted
row. `purser admin purge-retired-rows <account>` removes them by **creation
batch**: the account's `origin='import'` rows with no source fetch whose
`created_at` equals a named batch timestamp (every row one import commits
shares its transaction's `now()`, and no other import does). Manual imports
match the same predicate, so the command first lists the account's batches
with the change-audit actions recorded at the same instant (`qif.import`,
`connection.ingest_direct` — best-effort, the trail is pruned after
`audit_retention_days`), and the operator names the batch. Removal follows
the ledger's own rules: `expected`/`pending` rows take the normal void path
(`transition_status`, system actor) and stay as lineage; `posted` rows go
through the guarded delete the feed purge uses; `void` rows are left. A live
match or a live transfer holding a batch row refuses unless `--unlink`, which
rejects proposals, unmatches confirmed matches (the bill a row settled is
expected again) and unlinks transfers (the counterpart's bank line survives on
its own account; the batch row's resurrected clone, found by the content hash
that moves to it, goes with the batch). A corrected row, a row posting to
another real account and a corrected transfer always refuse. Dry run by
default; the apply run recomputes the plan, refuses when it no longer equals
the preview, and rolls back when what ran differs from it. Audited
`account.purge_retired_rows`, evented `account.retired_rows_purged`;
`raw_fetches` is never touched.

### 7.1 Connect (SimpleFIN)

- Protocol client, no SDK: one-time claim-token exchange → encrypted access
  URL; scheduled fetch; respect Bridge limits (≤24 req/day, ≤90-day reach).
- **45-day pages** (issue #490, decision 106). The Bridge recommends at most
  45 days per `/accounts` request and warns it may cap longer ones, so every
  multi-day fetch pages at `BRIDGE_PAGE_DAYS` (45): a first sync reaches
  `FIRST_SYNC_DAYS` (88) as one 45-day gap page plus an open-ended final window
  of at most 44 whole days (it runs to now); a long-idle catch-up pages its gap
  windows at 45 days (`SYNC_GAP_WINDOWS_MAX` 8, the reach four 90-day windows
  had); backfill windows are one page (`BACKFILL_MAX_WINDOWS_PER_RUN` 12,
  `BackfillRequest.windows` default 8, max 12, and `BACKFILL_EMPTY_STREAK_STOP`
  4, keeping the 180 days of silence that latch completion); the outage repair
  and `refetch` fetch their range (still up to 90 days) in `service.pages`
  (≤45 days each, one day of overlap) and need the whole range's pages in the
  day's budget or defer/refuse. A sync's counts cover every page it fetched
  (`gap_stats` is the older pages' share); per-fetch account counts
  (`unmapped_accounts`, `skipped_ambiguous_accounts`) are the final page's.
- **Protocol version** (issue #479, decision 97). Every `/accounts` request
  sends `version=2` (SimpleFIN 2.0.0). A v2 AccountSet carries structured
  `errlist` entries (`code`, `msg`, optional `conn_id` / `account_id`), a
  top-level `connections` list (one per bank login: `conn_id`, `name`,
  `org_id`, `org_name`, `org_url`) and a `conn_id` on every account, and has
  no `errors` and no per-account `org`. The archive keeps v1 payloads, and a
  server may answer v1 anyway, so nothing reads those keys directly:
  `purser.feed.envelope` answers for either shape — issues (a v1 string is a
  naked `gen.` issue), institutions (v1 derives them from `org`, with no
  `conn_id`), each account's institution, the Bridge's `x-api-message` notes.
  Unknown codes read as their prefix (`gen` / `con` / `act`; anything else
  `gen`). The connection is `warning` when a fetch carries a `con.*` or
  `act.*` issue or `gen.auth`, `active` otherwise; `gen.api` (the Bridge files
  its usage warnings there) and a naked `gen.` are reported but leave the
  status alone. A v1 fetch with any error string is `warning`, as before.
  Sync results, `GET /connections` and the `connection.sync` audit row carry
  `issues` beside the message list (`errors` / `last_errors`) and the
  fetch's `protocol_version`; `/discovered` names each account's login
  (`org`, `conn_id`). Account identity is unchanged — ids are the same in
  both versions — but v2 promises an id unique only within its connection,
  so an id two accounts share in one payload is **ambiguous**: the importer
  skips both (`skipped_ambiguous_accounts`), the drift check leaves them out,
  and `/discovered` flags them, rather than merge two logins' rows onto one
  ledger account.
- **Feed health** (issue #480, decision 98). After each completed sync,
  `purser.feed.health` records what is wrong now — bank logins with a `con.*`
  issue, mapped accounts with an `act.*` issue, mapped open accounts whose
  `balance-date` is more than `feed_stale_days` old (app setting, default 4) —
  as a `feed_health` block on the `connection.sync` audit row, and emits on the
  transitions against the previous syncs' blocks: `feed.auth_required` (a login
  newly reporting `con.*`), `feed.account_failed` (an account reporting `act.*`
  on `FAILED_STREAK` = 2 syncs in a row, once when the streak is reached),
  `feed.stale` (`events.emit_once`, keyed by connection, account and the frozen
  `balance-date`, so a bank that updates then freezes again fires again) and
  `feed.recovered` (`kind` `auth` / `account_failed` / `stale`). Backfill audits
  as `connection.backfill` and a failed sync writes no row, so only completed
  syncs count; a pre-#480 row reads as healthy. The check runs in a savepoint
  and never fails a sync. `whats_new` carries a `feed` block — `needs_login`,
  `failing`, `stale` (with `days`), five each — read from each connection's
  latest block, so it repeats every call until the problem clears.
- **Outage repair** (issue #481, decision 99). A bank that stops updating
  still answers every fetch, so `last_fetch_at` keeps moving and the next
  sync's window never reaches back to the outage. The `feed_health` block
  records every mapped account's `balance-date`; when an account's date moves
  forward from one the previous sync saw that is before this sync's window
  start, the sync owes a repair from that date (`health.repairs_due`). After
  the import it runs focused fetches (`account=` for the owed accounts, no
  `pending`, in 45-day pages) from the earliest owed date less a day, floored at
  `BRIDGE_MAX_RANGE_DAYS` back, to a day into the sync's window, archived and
  imported as a gap window (`window_start=None`, every posted row checked for
  re-description), in a savepoint. Reported as `gap_repair` (sync result,
  audit row, `trigger_sync`); `unreachable_before` when the outage began
  beyond the Bridge's reach; on a spent budget or a transport error the repair
  stays owed in the block (`deferred`) and the next sync runs it. `POST
  /connections/{id}/refetch` (write; MCP `refetch_feed`) re-fetches a range of
  at most 90 days for some or all mapped accounts by the same path, audited
  `connection.refetch`; neither touches `last_fetch_at`, the status or the
  backfill cursor. Because a repair, a refetch or a focused backfill archives
  a payload narrowed to a few accounts, discovery, `GET /connections` and the
  map re-import read the fetch named by the latest `connection.sync` audit row
  (`latest_sync_fetch`; the newest fetch when no row names one), never simply
  the newest archived fetch.
- **Feed inventory** (issue #482, decision 100). `GET /connections/inventory`
  (read) and MCP `feed_status` (read) read each non-disabled connection's
  latest sync fetch (`latest_sync_fetch`) and group every delivered account by
  bank login (`envelope.institutions`): the login's `con.*` issue; per account
  the ledger path it feeds or none, `connected` / `closed`, `balance_date`,
  `days_since_balance`, `stale` (past `feed_stale_days`), counts of holdings and
  transactions in that fetch, its `act.*` issue, `ambiguous`. For tokens that
  withhold external identifiers (`security.withholds_external_ids`, #437) the
  SimpleFIN ids, `conn_id` and `connection_id` are null and masked
  account-number suffixes are stripped from bank names (`inventory.redact_name`).
  No balances: read scope sees ledger balances elsewhere. `feed_status` returns
  one line per login and only the accounts that need attention
  (`not_connected`, `stale Nd`, an `act.*` code, `ambiguous_id`).
- **Agents map bank accounts from Purser's proposal** (issue #583, decision
  126; `feed/proposals.py`). A delivered account is not in Purser until it is
  mapped, which means choosing a name, a type and a ledger path, or ignoring
  it. SimpleFIN states the name, the bank login, the currency, the balances
  and (a Bridge extension) the holdings, and NO account type, while an
  account's type can never change afterwards. So Purser derives the choice
  and says what it rests on:
  - `proposals.plan` yields one proposal per delivered account that nothing
    takes and nobody ignored: `name` (the bank's, masked digits removed, made
    unique against the ledger and the plan, by the bank login's name first),
    `type` with `type_basis` and `confident`, `path` (`liabilities.` for a
    card or loan, else `assets.`; unique), and `starting_balance` (decision
    123, for the types it applies to).
  - `propose_type` reads, in order: the **name** (the bank's own words, the
    product before the brand: checking, savings, loan, brokerage, card);
    **holdings** when the name says nothing (the feed lists holdings:
    brokerage); the **balance** when neither does (a debt with credit left is
    a card; a debt nothing moves on is a loan, unsure; any other debt a card,
    unsure); else **default**: checking, `confident: false`. When the name
    names a cash product and the feed lists holdings for it too, the name's
    type is proposed with `confident: false` and a `note`: banks do deliver
    such accounts (the Bridge's demo savings account is one), only the person
    knows whether the reported balance is cash or cash plus investments, and
    proposing brokerage there valued a savings account as its rows plus its
    holdings, far from the bank (found by the setup drill).
  - The same account through a second login at the same bank (a joint
    account, once per person) is proposed as `ignore` with `duplicate_of`:
    same bank, another login, same cleaned name, currency and balance. A v1
    payload carries no login identity, so nothing is called a duplicate
    there. An account whose id two logins share is `blocked`
    (`ambiguous_id`), as discovery already treats it.
  - An agent names a delivered account by `ref`
    (`crypto.feed_account_ref`: `fa_` plus an HMAC of connection and bank id
    under the payee-ref key), never by the bank's id; ids, masked digits and
    balances stay out of everything a non-admin token sees, as decision 100
    set. `feed_status` carries the ref on each `not_connected` account.
  - `POST /connections/map-accounts` and MCP `map_feed_accounts` (**write**
    scope): without lines they answer the plan and write nothing; with lines
    (`ref`, and optionally `action`, `name`, `type`, `path`, `account` for an
    existing open account in the same currency, `starting_balance`) they
    apply them. A line with only `ref` takes the proposal. A line onto an
    existing account that already takes a feed is refused, naming that feed,
    unless it says `replace_feed: true` and the caller holds `admin`
    (decision 134); it then answers `replaces`, dry run included, and the
    `account.map` audit row's `before` keeps the mapping it overwrote.
    `proposals.apply`
    checks the whole batch against the current plan and the ledger first and
    names every problem at once; it then runs in one transaction, so a batch
    lands whole or not at all, and `dry_run` is the same path stopping before
    the first write. Each line is the admin form's own write
    (`service.map_account`, `set_ignored`): the same import of what was
    already fetched, starting balance, schedule suggestion and audit rows,
    attributed to the agent's token.
  - Mapping is not reversible through the API: the type is permanent and
    removing an account is the guarded `delete-account` command (decision
    33). The safeguards are therefore before the write: the plan states its
    basis, an unsure type is marked, the dry run is exact, and the tool tells
    the agent to get the person's yes on the plan first. Adding a
    connection, the setup token, the sync schedule, the basis pin and the
    discovery list with its balances stay `admin`.
  - The admin discovery list carries the same proposal (`DiscoveredOut
    .proposal`) and the map form starts from it, so a person and an agent see
    one proposal.
- **Ignored feed accounts** (issue #560, decision 112). `POST
  /connections/{id}/ignore` (admin; `external_id`, `ignored` default true)
  marks an unmapped account of the latest sync as not tracked, or tracks it
  again. Only reporting changes: `/discovered` and the inventory carry
  `ignored`, `feed_status` leaves the account out of `not_connected`, and the
  admin app stops asking for it to be mapped. Nothing is imported or removed,
  and the archive keeps its rows, so mapping it later imports them as for any
  unmapped account (mapping clears the mark). Audited as `feed_account.ignore`
  / `feed_account.unignore` on the connection; a repeat records nothing. A
  mapped account is refused (unmap by closing or remapping instead).
- **Login issues are matched to logins leniently** (issue #559). A `con.*`
  issue names its login by `conn_id`; a server may send it without the
  provider prefix the `connections` entry carries, so
  `envelope.login_of_issue` takes an id with no exact match as the one login
  whose id ends with `-<id>`. The health block keeps the issue's own id as its
  key.
- **Available balance** (issue #483, decision 101). `/discovered` carries the
  bank's `available-balance` as `available_balance` when it differs from the
  balance and the account is checking, savings, cash or a credit card (or
  unmapped, type unknown): spendable cash or a card's remaining credit.
  Brokerages and loans often report `0.00` there, which means nothing, so it
  is withheld for them. No ledger use. Requests longer than the Bridge's
  recommended 45 days (first sync, backfill, outage repair) draw a `gen.api`
  warning only; they are paged at 45 days if the Bridge starts capping.
- The fetch schedule is admin-configurable (`sync_schedule` in `app_settings`,
  Settings → Connections): daily at HH:MM in the household `timezone`
  (default 06:30; decision 111), every 12h (06:30/18:30 UTC), every 6h, or
  hourly (:30) — the interval presets land a run just before the 06:45 UTC
  matching job, and hourly (24/day) sits exactly at the Bridge budget; the
  per-connection fetch guard fails soft beyond it. Job id stays
  `feed.sync_daily` (contract test) regardless of cadence. Every other job
  time is UTC whatever the household `timezone` (decision 105): the setting
  moves the ledger day, not the job train. Changes to the schedule or to the
  `timezone` reschedule the running scheduler live in the single-process
  topology; in the split serve/worker topology they apply at worker restart
  (the API reports which via `sync_reschedule_live`). Each run is delayed by a random 0–10 minutes
  (`SYNC_JITTER_SECONDS`, APScheduler jitter; issue #483, decision 101), as the
  Bridge asks apps to spread their fetches: the :30 presets still land before
  06:45.
- A scheduled run that never happened is run once when Purser discovers it
  (issue #584, decision 124; `purser/scheduler.py`), with no setting. Two
  cases, because they leave different evidence:
  - **The host slept through it** (a laptop, a paused VM). The scheduler
    wakes past the job's hour of grace and drops the run, emitting
    `EVENT_JOB_MISSED`; `coalesce` has already folded several missed slots
    into one. `_on_job_missed` notes the job and schedules ONE catch-up half a
    minute later (so every job the same wake dropped reports in first), and
    `run_missed` runs each noted job once in the registry's order: the sync
    before the matching that reads it. This covers every registered job
    except the two that run again within the hour anyway (`webhooks.delivery`,
    `sessions.cleanup`). A failing job never stops the rest.
  - **Purser was not running** (stopped, restarted, the machine off). A
    scheduler that starts after a slot never sees it, so one minute after
    start `check_sync_at_startup` asks what the stored facts can answer: for
    the latest sync slot BEFORE this process started (`sync_slot_before`, the
    configured cron read in its zone; later slots are the scheduler's own),
    has every non-disabled connection seen a sync attempt since, a fetch
    (`last_fetch_at`) or a recorded failure (its `sync.failed` events)? If
    one has not (`feed.service.sync_owed_since`), it runs the sync and the
    matching pass that follows it, once. A failing bank is therefore not
    retried at every restart, and a restart shortly after a healthy sync
    fetches nothing. Only the sync is caught up this way: nothing stored says
    whether the rest of the morning train ran, and its jobs run again on
    their own schedule.
- Every payload lands in `raw_fetches` first, verbatim, append-only.
- Importer derives transactions with **content-hash dedup**
  (external account + date + amount + normalized description, plus the
  occurrence ordinal below). SimpleFIN transaction IDs are not stable —
  never trust them for identity.
- **Occurrence ordinal** (issue #275, decision 68): identical rows are
  legitimate — two same-day coffees at one price — so within one payload the
  n-th row whose identity equals an earlier row's is **occurrence n**, hashed
  with `#n` appended to the canonical string (`core.occurrence_part`).
  Occurrence 1 appends nothing, so every hash stored before the ordinal
  existed is unchanged. Rows are numbered per account in payload order,
  pending or not — the order in which the importer has always claimed hashes
  — and the count restarts in every fetch. Identical rows share a date, so a
  fetch carries all of them or, cut mid-day by a window edge, a prefix whose
  ordinals already exist: the 7-day overlap re-fetch lands on stored hashes,
  and per identity the ledger holds the largest count any one fetch carried.
  The import loop and the vanished-pending sweep (`_current_pending_hashes`)
  read one per-payload hash list, so a pending's stored identity is the one
  the sweep looks for.
- Idempotent by construction: re-running any import creates zero duplicates.
- **Holdings source** (issue #390, decision 88). A brokerage account whose
  `holdings_source` is `manual` takes no feed snapshot: its holdings come from
  its positions (§8), one source per account. Its feed holdings rows are
  counted as `holdings_skipped_manual` (sync result and audit row) and stay
  in the archived fetch; its cash transactions import as usual. One source
  per date too, judged by the set in effect on the fetch's date
  (`networth.holdings_set_on`, the readers' newest set at or before it):
  when that set is hand-tracked, a fetch taken before the account went back
  to the feed (`fetched_at` at or before `holdings_source_changed_at`; a
  re-import, as the map path does) is inside the manual period, adds nothing
  and counts as skipped the same way, while the first fetch taken after it
  ends the manual period once (§8, `manual_period_open`): the manual rows
  from its date on go, a manual tombstone ends each hand-tracked position it
  does not report, and its set imports (`manual_period_rows_deleted`,
  `manual_period_tombstones` in the sync result; audited
  `account.manual_period_end`). A later fetch that day reporting a
  tombstoned symbol replaces the tombstone. No (account, date, symbol) ever
  has two rows. `import_fetch` locks the connection's mapped accounts (FOR NO
  KEY UPDATE, id order) before its first watermark mark, so it reads the
  source under the lock a switch takes (#413).
- **Pending re-check** (issue #282, decision 70). A sync's window starts at
  the resync overlap (`last_fetch_at − 7d`) **or earlier**: at the oldest open
  import pending on the connection's **postings-balance** accounts (checking,
  savings, cash and credit card: `drift.ELIGIBLE_TYPES`, the §7.3 set;
  decision 74), less `PENDING_MATCH_WINDOW_DAYS` (7), never further back than
  `BRIDGE_PAGE_DAYS − 1` (44 days, one page; decision 106) — so every such open pending in reach is re-checked
  against the bank on every sync, and a posted successor dated before the
  overlap is fetched with it. A pending older than one fetch can serve widens
  nothing and stays as it is: every sync would otherwise pay for a maximal
  fetch that could never settle it. A brokerage, loan or property account's
  pendings never widen the window: holdings or valuations value those
  accounts, so their pendings move no balance, and a brokerage feed can list
  every fund purchase as pending forever, which kept every sync at the 90-day
  maximum. They are re-checked whenever the window covers them. The
  `connection.sync` audit row records the `window_start` fetched and the
  `overlap_start` it would otherwise have had. A pending
  the payload no longer lists is paired with its posted successor before it
  is voided: same account, exact amount, dated within 7 days either way,
  posted import, not already claimed by another **feed** pending — a matched
  expected's `superseded_by` link to that row claims the bill, not the bank
  line, so it never hides the successor. A posted row whose identity — its
  per-payload hash, occurrence ordinal included (decision 68) — an open
  pending on the same account holds is the bank posting that pending
  unchanged: the hash **moves** to the new posted row (the unlink precedent,
  decision 29) and the pending is superseded by it, on every import path
  (sync, backfill, map re-import, replay), with `identity_moved` on the void's
  audit row — it used to be skipped as a duplicate, after which the pending
  was voided as vanished and the transaction lost. These voids count in
  `voided_pendings`, the new posted row in `imported`. A pending voided with
  no successor emits `pending.vanished`, which `whats_new` reports as
  `pendings_vanished` (count, plus lines above the materiality bar, largest
  first, capped at 3). A pending already voided as vanished is never revived
  by a later sighting: void is terminal, and the digest is where a dropped
  row that really posted gets noticed.
- **Masked-reference dedup** (issue #171, decision 44): a provider that
  re-delivers a row with its reference digits masked between fetches
  (`ER13529574` → `ERXXXX9574`) changes the content hash. On a hash miss,
  the importer skips the row when a feed-origin row on the same account
  with the same date and real-leg amount (ANY status — voided merge legs
  still squat identity) has a description equal position-for-position
  except mask-character-over-digit (`core.masked_variant`). Deterministic
  identity under masking — not fuzzy similarity (decision 40's boundary
  stands); counted as `skipped_masked_duplicate` in sync and backfill
  results.
- **A broker's copy of trade cash** (issue #408, decision 104): on an
  account with hand-tracked trades, a new row of exactly a standing trade's
  Purser-posted cash, inside its window, is imported and linked as that
  trade's cash in place of Purser's row (`linked_trade_cash`); a pending
  copy is not stored (`skipped_trade_cash_pending`). §8 has the rule.
- **Re-description guard** (issue #331, decision 74). The description is part
  of a row's identity, so a posted row the bank re-describes after the ledger
  holds it (`…PORTLANDOR` → `…PORTLAND CREDIT`) arrives as a new identity. The
  resync overlap always had that exposure for its 7 days; a widened window
  also re-fetches the **tail** behind it, the rows dated before the overlap
  start the sync would otherwise have used. On a hash miss, a posted tail row
  is skipped as **re-described** when the account already holds, from an
  earlier fetch, a posted feed row (`source_fetch_id` set, hash held) with the
  same date and exact ledger amount, a different `core.normalize_payee`
  description, and no listing in this payload — neither under its own
  identity nor as a masked re-delivery (decision 44). The bank lists the new
  row in its place. Each such original stands in for one skipped row per
  import. A late-posted row with no such neighbour, or beside one the bank
  still lists, imports as before; so does a row that an open import pending
  the payload no longer lists may take as its posted successor (same amount,
  within `PENDING_MATCH_WINDOW_DAYS`), because #282's pairing comes first.
  Pending rows and rows inside the overlap are never checked. The sync passes
  its overlap start to every import it makes (`tail_before`, gap windows
  included). Any other import of a fetch (backfill, map re-import, replay)
  takes the overlap behind the fetch itself, `fetched_at` −
  `RESYNC_OVERLAP_DAYS`, which is never earlier than the boundary its sync
  used, so re-importing an archived fetch skips at least what its sync
  skipped. Counted as `skipped_redescribed` in sync and backfill results and
  the replay summary. The `connection.sync` audit row lists each skip under
  `redescribed`: account, date, amount and the `original_id` it re-describes.
  Residual: a bank line the ledger holds only inside a merged transfer has
  void leg rows, which are no neighbour, so its re-described copy imports as
  before.
- **Rules shape the row before it is created** (0.14.0, decision 46). The
  `_import_account` order is therefore: `feed_start` skip → zero-amount skip →
  dedup lookup on the row's (occurrence-qualified) content hash →
  `feed_invert` → masked-duplicate guard → re-description guard (posted tail
  rows) →
  **rename rules** (rewrite the payee) → **categorize rules** → payee memory
  (`category_for_new_row`, now consulted on the *renamed* payee) →
  `create_flat_transaction` → provenance audit row. Two properties follow from
  that placement and both are load-bearing. Rules run strictly **after**
  hashing, so decision 43's hash-on-raw guarantee is untouched — activating,
  editing or deleting a rule can never re-import history or disturb
  `_current_pending_hashes`. And rename precedes payee memory, so several raw
  descriptors renamed onto one friendly payee make that payee's memory
  *stronger*: `payee_memory` counts posted rows per `payee_id`. The row's
  `origin` stays `import` — it is a bank row a rule shaped — and the shaping
  is recorded beside the existing provenance payload.
- **Historical backfill** (`POST /connections/{id}/backfill`, ProposeToken —
  same scope as sync; issue #126): the first sync reaches 88 days back, so
  backfill pages **older** history in ≤45-day windows (decision 106) walking
  *backward* from the first sync's start. Each window ends one day into
  already-covered territory (1-day overlap; the idempotent import makes the
  re-fetch free), is archived verbatim as a `raw_fetch`, then imported with
  **`window_start=None`** — which makes the importer skip vanished-pending
  reconciliation. This is load-bearing: a backfill payload is an old,
  pending-free window (`include_pending=False`), and reconciling live pendings
  against it would wrongly void every one. Backfill **never touches
  `last_fetch_at`** (that anchors the forward window) or `connection.status`,
  and emits no sync events. It **shares the daily fetch budget** with sync via
  the `raw_fetches` count and reserves 2 fetches (scheduled sync + one manual).
  Progress persists in `backfill_cursor` (resumable across runs); two
  consecutive empty windows latch `backfill_complete` (history exhausted). A
  mid-run bridge error stops with a partial result, keeping the cursor. The
  result surfaces a **`qif_overlap`** warning — manual-QIF ledger rows
  (`origin='import'`, `source_fetch_id` NULL) inside the backfilled range that
  may duplicate — but never skips on it (content-hash still dedups identical
  rows; only near-duplicates slip through).
- **Per-account feed sync-from — `accounts.feed_start`** (issue #154, decision
  40): a nullable date; the importer skips feed rows dated **strictly before**
  it, so one boundary partitions an account's history `manual < boundary ≤
  feed` — the persistent mirror of §7.2's per-request cutoffs (decision 35's
  "strictly older" manual rule is its exact complement; a row dated ON the
  boundary imports from the feed). Enforced in `_import_account`, the single
  chokepoint all three feed paths share (sync, backfill, map re-import), and
  **before** `auto_link_pass` runs — a skipped row never exists for the
  transfer pass to pair, which is what makes a latch-reset re-page harmless
  (the 2026-07-14 incident: re-paged windows re-imported 121 rows whose
  earlier copies had been purged, and auto-link consumed some into
  `origin='system'` merges). Skips are counted (`skipped_before_feed_start`
  in sync and backfill results + audit). NULL = unscoped (prior behavior).
  Import-time only: setting it never deletes rows already in the ledger.
  Admin-set via `PATCH /accounts/{id}` (feed configuration, like connect/map;
  rename/hide stay write-scope). One narrow edge: a live import pending dated
  before a newly set `feed_start` whose posted twin is then skipped voids as
  `pending_vanished` instead of superseding — reconciliation is
  payload-derived, so the guard can never void live pendings; the documented
  rollout (set at the manual/feed boundary when mapping) never hits this.
- **Per-account feed sign inversion — `accounts.feed_invert`** (issue #170,
  decision 43): some feeds deliver an account's transaction stream
  sign-inverted (observed: Fidelity brokerage/HSA/401(k) accounts reporting
  money received as negative — which breaks balances AND makes transfer
  legs same-signed, so §5's pair detection can never see them). With the
  flag set, `_import_account` negates the amount **strictly after**
  content-hashing and dedup: a row's identity stays the bytes the bank
  sent, so flipping the flag never re-imports history, and pending-hash
  reconciliation (raw-amount-based) keeps matching stored hashes. The
  income/expense classification sees the corrected sign. Admin-set via
  `PATCH /accounts/{id}` like `feed_start`; the QIF importer's per-request
  `invert` (decision 35) is this flag's manual-import mirror.
- **Per-account drift-basis pin — `accounts.drift_basis_override`** (issue
  #307, decision 83): pins the basis §7.3's drift check reports on
  (`posted_only` | `pending_inclusive`; NULL = learned from sync history).
  Admin-set via `PATCH /accounts/{id}` with `feed_start`'s explicit-null
  rule (null clears, absent leaves it unchanged); refused (422) on types the
  drift check never runs on. Semantics in §7.3.
- **Account-focused backfill** (issue #154): `BackfillRequest.accounts` sends
  the protocol's repeatable `account` params so onboarding one account needn't
  re-fetch the rest. Advisory — a bridge may ignore the filter and return
  everyone; `feed_start` still guards the import, so the mechanisms compose.
  A filtered run's empty streak stops (`empty_history`) **without** latching
  `backfill_complete`: filtered emptiness proves only those accounts
  exhausted. The cursor still advances (it records "asked", not "returned").
- **Closing an account unmaps it** (§3.4): its `connection_id`/`external_id`
  clear, and the feed account reappears in `discover_accounts` as unmapped —
  honest, since a closed account takes no more postings. Reopen, then remap
  through the normal map path (`map_account` refuses a closed target) to
  resume syncing.

### 7.2 Manual bank download (QIF + CSV import v2)

Mapping-first and cutoff-aware (issues #125, #138). The user downloads a QIF or
CSV file from their bank and imports it via `/import/qif` or `/import/csv`
(preview + commit). Same content-hash identity and idempotency as Connect, so
manual imports and SimpleFIN syncs interleave on one account with zero
duplicates. **QIF and CSV share one planner** — CSV is only a second parser
producing the same parsed file (`purser/core/csv_import.py` → the `core.qif`
dataclasses), so every rule below (mapping, cutoff, invert, transfer
degradation, the preview==commit contract) applies identically to both. The two
REST surfaces differ only in the parse step and CSV's extras (`column_map`,
per-account skip); the audit action records `qif.import` or `csv.import`
accordingly, and CSV keeps the `qif:{file_account}` content-hash namespace so
the same history re-imported in either format dedups.

- **Mapping.** Every QIF file account maps to a Purser account (`account_map`);
  the preview drives the account selector (or inline account creation). A
  single-account file uses the parser's `__default__` name. An investment
  account may be left out (next bullet).
- **Split rows (issue #274, decision 87).** A QIF row's split lines (`S`
  category, `E` memo, `$` amount; `S` opens a line, `E`/`$` attach to the
  open one, a repeated `E`/`$` opens a blank one) categorize it, and its `L` —
  `--Split--`, or in some exporters the first line's category — is ignored.
  The planner decomposes the row (model B):
  - each **transfer line** `S[X] $a` becomes an ordinary transfer leg from the
    row's account to X, carved out of the row. It pairs with X's mirror row
    through the symmetric transfer hash, so two-leg creation, cutoff
    degradation, skipped counterparts, dedup and occurrence numbering are the
    existing transfer rules; its one-leg identity is keyed apart from the
    row's. This is what stops a split transfer line from moving the money
    twice (the mirror used to book its own transfer while the row stayed
    whole);
  - the **category lines** — a blank `S` (or a line to the row's own
    account) on the uncategorized placeholder, never payee memory, and
    whatever the lines leave unexplained on the placeholder too (counted
    `split_remainders`) — form the row's category part of `T − Σ transfer
    lines`: two or more lines are a split transaction (§3.3), one line an
    ordinary flat row. Its identity is the row's flat hash over `T`, so a file
    imported before split lines were read (one `--Split--` row) dedups; such
    old rows stay until purged by batch (decision 72) and re-imported;
  - the row lands in **one bucket**, decided by its category part; the carved
    lines are a sub-count, `split_transfers`, so `in_file` still equals the
    file's row count. When the transfer lines account for all of `T` there is
    no category part and the first transfer line carries the row's bucket
    (category lines that net to zero then book nothing). A split row carries
    the split marker and is edited through the split path like any other
    (decision 118); its identity stays on the corrected original.
- **Investment sections (issue #274, decision 84).** A QIF `!Type:Invst`
  section (case-insensitive) is investment actions — Buy, Sell, Div, ShrsIn,
  XIn/XOut — never bank rows. The parser keeps every dated record in it as a
  flagged row (`QifTransaction.investment`; amount read leniently, 0 when `T`
  and `U` are absent or garbage; no category or transfer; it never raises),
  maps the Invst/Port/401(k)/403(b)/Mutual account types to `brokerage`, and
  lists the file's investment accounts (`QifFile.investment_accounts`: owners
  of an Invst section plus accounts an `!Account` block declares with one of
  those types). The planner filters flagged rows first — before the unmapped
  skip, the reminders and the cleared-mark rule — into `skipped_investment`,
  and the preview leaves them out of the sign block, the category list and the
  date range. An investment account the request does **not** map is left out
  like a mapped-to-null account (`_unmapped_investment`): commit no longer
  requires a mapping for it, and a bank leg into it degrades to a one-leg flat
  on the bank side (`one_leg_transfers`). Mapped, bank legs into it still form
  two-leg transfers under the unchanged transfer hash, so re-imports dedup.
  Preview and commit derive the set from the same request, so preview==commit
  holds. Left out by default because a holdings-tracked brokerage adds its
  holdings' market value on top of its postings (§8), so importing historical
  contributions there would overstate net worth by every one of them.
- **Cutoffs.** Each mapped account may carry a `cutoff` date: a row imports
  only when its date is **strictly older** than the cutoff — the feed owns
  everything from the cutoff forward. The server **never imposes a cutoff that
  isn't in the request** (wizard/agent back-compat). The preview *suggests* one
  per account: `default_cutoff` = the account's earliest **feed-sourced**
  transaction date (`source_fetch_id` set, any status incl. void) minus a
  **3-day margin** — QIF carries transaction dates while SimpleFIN posted dates
  run 1–3 business days later — or null when the feed hasn't touched the account.
- **Invert.** Some banks export a card/loan file with spending as positive. A
  per-account `invert` flips every row's amount at consumption time — before
  hashing, category-root selection (`amount > 0` → income), payee memory,
  transfer direction, and opening-balance amounts. The preview computes a sign
  diagnostic `{positive, negative, net, suspect}` over non-transfer rows (raw,
  so the suggestion is stable) and sets `suspect` when a credit_card/loan target
  looks income-positive (`net > 0` or positives outnumber negatives); the UI
  pre-checks invert then. **Footgun:** `_transfer_hash` is abs()-based so
  inversion is transfer-hash-neutral, but flat/opening hashes are **not** —
  re-importing the same file with invert flipped is a *disjoint* hash set and
  duplicates. The preview's `skipped_dedup` count (0 across a flip) makes it
  visible; document it, don't silently swallow it.
- **Transfers across cutoffs** (both legs carry the `[account]` convention;
  evaluated against BOTH mapped accounts' effective cutoffs, a missing cutoff
  passing):
  - *older than both* → the 2-leg transfer as before, plus a guard that skips
    (counts `skipped_dedup`) when **either leg's flat content hash already
    exists**, so a prior split-degraded import isn't re-materialized as a
    duplicating 2-leg.
  - *inside both* → skipped entirely (`skipped_cutoff`); the feed owns that
    window.
  - *split* (older than one side's cutoff, inside the other) → degrades to a
    **one-leg flat** on the older side only (standard flat content hash,
    payee/memo preserved), counted `one_leg_transfers`; the post-import
    `auto_link_pass` (§5) absorbs/pairs it with the feed counterpart when the
    amount+window agreement is joined by a name signal. **Never** the 2-leg
    form here.
  - opening balances (Quicken self-transfers) respect cutoffs like any row.
  - **zero-amount rows are structurally non-importable** (issue #144): the
    ledger rejects zero postings, so the planner filters them before
    hashing/grouping into `skipped_zero_amount` — a $0 Quicken marker row can
    never 422 a commit or half-form a transfer pair, regardless of
    cutoff/invert options.
- **Identical rows (issue #275, decision 68).** A file's identical rows are
  occurrences 1..n exactly as in §7.1, numbered in file order and in the
  order the planner claims hashes, so occurrence 1 is the row that held the
  unqualified hash before: flat rows and opening balances share one count
  (they share the `qif:` hash space), and the k-th leg a file account carries
  for one transfer identity (counterpart, date, absolute amount) joins
  transfer k, together with the k-th such leg in the counterpart's register.
  Two identical same-day transfers are therefore two, and so is a same-day
  round trip between two accounts (one transfer identity, since the transfer
  hash ignores direction). A leg's flat hash — the identity of its one-leg
  form, and the key the two-leg guard checks — is numbered only among its own
  transfer's legs. Re-importing a file, or a later export overlapping it,
  lands on existing hashes; a file carrying a pair that an older import
  merged lands the dropped row once.
- **Quicken reminders and the cleared flag (issue #249, decision 60).**
  - *Reminders are not history.* A Quicken CSV export can carry reminder
    rows — upcoming scheduled bills/deposits the register shows ahead of
    time — flagged by a mark in its `Scheduled` column (anything but blank or
    an explicit `no`/`n`/`false`/`0`). The planner filters
    them before hashing into `skipped_scheduled` (after the investment
    filter and the unmapped skip, before every other rule), so a reminder
    never lands, never half-forms a transfer, and never enters the dedup
    identity, in preview and commit alike. They are not turned into schedules or suggestions; detection (§6)
    proposes recurring patterns from real history.
  - *The cleared flag is honoured per file account.* QIF reads `C` (`*`/`c`
    cleared, `X`/`R` reconciled, case-insensitive; blank or absent =
    uncleared); CSV reads a `Clr`/`Cleared` column, case-insensitively (the
    same marks, `y`, or `cleared`/`reconciled`/`yes`/`true`; blank, `n`, `u`,
    or `uncleared`/`no`/`false` = uncleared; any other value is a 422, never a
    guess). When at least one row of a file account is marked cleared, its
    unmarked rows are uncleared; an account with **no marks at all** carries
    no clearing information and every row counts as cleared — bank-generated
    exports never mark rows, and Quicken leaves a never-reconciled account
    (cash) unmarked, so neither turns its whole history into forecast items. A
    CSV without a cleared column is all-cleared for the same reason.
  - *Uncleared rows land `expected`*, counted `uncleared` (the subset of the
    created buckets that land expected, not a bucket of its own): the bank
    has not seen the row (an uncashed check), so it stays out of the
    posted/pending balance §7.3's drift check compares against the bank,
    appears in the forecast (an overdue one lands on day 0), ages into
    `bill.late` like any unmatched expected, and the matcher (§5) supersedes
    it with the posted bank row when it clears — exactly how a schedule
    instance settles. Cleared rows land `posted` as before. **Never
    `pending`:** `feed/reconcile.py` voids every `origin='import'` pending
    dated in a sync window that the fetch no longer lists, without asking
    which source the row came from, so an uncleared file row landed pending
    would be voided by the next sync of its account.
  - A two-leg transfer is `expected` only when **no** leg the file carries is
    cleared: once either bank has seen it the money has moved, posting keeps
    that side's balance right, and the other side's bank row is absorbed when
    it arrives (§5). A split-degraded one-leg flat follows its own leg.
    Opening balances always post — bookkeeping, not a bank line, so no bank
    row would ever clear one.
  - Status is not part of the content hash, so re-importing the same file
    still creates nothing (an expected row dedups even after the matcher has
    voided it).
  - *A later file that marks the row cleared promotes it* (issue #310): when a
    row's identity matches an `expected` row a file import created and the
    file now **marks** the row cleared, commit posts that row in place —
    audited `transaction.posted` with reason `cleared_in_file` and the import
    format as source, the `transaction.posted` event, balances dirtied from
    its date — and preview and commit count it `promoted` (a bucket; per leg
    for a transfer). Transfers follow the creation rule: an expected two-leg
    transfer is promoted when any leg the file carries is now marked cleared,
    a split one-leg flat when its own leg is. Only a mark is evidence: an
    account without marks reads as cleared by convention, which says nothing
    about a row having cleared since, so it never promotes (a CSV without a
    cleared column carries no marks). Never promoted: schedule instances,
    feed rows, rows on a closed account, and rows touching a feed-connected
    account — there the matcher settles the expected row against the bank's
    posted row when it arrives, and posting it here as well would count that
    bank line twice. A promoted row is `posted`, so the next re-import dedups
    it as before.
- **Preview is DB-aware but strictly read-only.** It resolves the mapping
  (unknown targets → 422, exactly like import), computes `default_cutoff` + the
  sign block, and returns REAL counts by batch-checking content hashes (chunked
  `IN` queries). Per file account: `{name, type, mapped, transactions,
  default_cutoff, counts, sign}` where `counts = {in_file, would_import,
  skipped_dedup, skipped_cutoff, skipped_unmapped, skipped_zero_amount,
  skipped_scheduled, skipped_investment, transfers, opening_balances,
  one_leg_transfers, promoted, uncleared, split_transfers,
  split_remainders}` — every file row lands in exactly one bucket (`in_file`
  is their sum); `uncleared` counts the created rows that land `expected`, and
  the two `split_*` counts are sub-counts of split rows (decision 87).
  **Contract:** the preview counts for a request equal the commit's
  per-account results for the *same* request — the preview is an exact
  dry-run (both share one planner; only commit writes). The import result adds
  `skipped_cutoff`, `skipped_unmapped`, `skipped_zero_amount`,
  `skipped_scheduled`, `skipped_investment`, `one_leg_transfers`, `promoted`,
  `uncleared`, `split_transfers`, `split_remainders`, and the `per_account`
  breakdown.
- **CSV formats (issue #138).** `/import/csv` accepts two layouts, auto-detected
  by header row; each row's file account, date, amount, payee, and (Quicken)
  category/memo become exactly what the QIF parser would produce:
  - *Amex activity export* — `Date, Description, Amount[, …]`: flat rows, a
    single `__default__` account, no categories or transfers. Charges export
    positive, so `sign.suspect` fires against a credit_card target and the UI
    pre-checks invert; the §5 auto-link is the transfer mechanism here.
  - *Quicken CSV export* — `Date, Payee, Amount[, Category, Memo, Account,
    Clr, Scheduled]`: an optional `Account` column groups rows per file
    account, and `Category`'s `[Account]` bracket notation is a transfer (the
    same parse as QIF), so CSV inherits the full 2-leg / cutoff /
    split-degradation behavior. A `Clr`/`Cleared` column carries the cleared
    flag and a `Scheduled` column marks reminder rows (the reminders and
    cleared-flag rule above).

  When neither header matches, the caller supplies an explicit `column_map`
  (`{date, amount, payee, memo?, category?, account?, cleared?, scheduled?}` →
  header names); until then the preview returns 422
  `{code: "csv_layout_unrecognized", columns: […]}` so the UI offers a
  column-mapping form seeded with the detected headers. Dates
  accept ISO `YYYY-MM-DD` unambiguously and slashed dates via the mdy/dmy
  toggle; amounts are `Decimal` only (strips `$`/commas, reads `(1,234.56)`
  accountant negatives; float-looking garbage is a clear 422). **No
  opening-balance convention**: Quicken's self-transfer opening-balance encoding
  has no CSV equivalent, so CSV never emits opening balances — mind the
  resulting offset vs a known statement balance (post one manually if wanted).
- **Per-account skip (issue #138).** Importing a subset of a multi-account file
  is explicit: an `account_map` entry whose value is null marks that file
  account "don't import". Its rows are removed before planning and counted
  `skipped_unmapped` (in preview counts *and* the import result's per-account
  breakdown, so preview==commit still holds); a transfer whose counterpart is
  skipped degrades to a **one-leg flat** on the imported side via the same split
  machinery. QIF's request map is non-nullable, so skip is a CSV-only surface,
  but the shared planner supports both — and QIF uses it implicitly for an
  investment account the map leaves out (decision 84).
- **Raw-first** (decision 53). Both formats archive the verbatim upload to
  `raw_fetches` (`source` `qif`/`csv`, `connection_id` NULL) before any ledger
  write, and re-uploading an identical file archives nothing new. The ledger
  rows keep `source_fetch_id` NULL: the archive link is the content hash plus
  the import's audit row (`raw_fetch_id`).
- *(History: a Direct-to-Bank path — OpenClaw running signed Bank Skills and
  POSTing envelopes to `/v1/ingest/direct` — shipped in 0.2.x and was removed
  in 0.3.0; see §12 and migration 0008.)*

### 7.3 Post-sync balance-drift check (0.9.0, issue #149, decision 39)

**Account financial reads (#505).** `GET /accounts/{id}`, the account's
`/balance` route and MCP `account_balance` include `bank_snapshot`, using one
shared archive reader (`feed/snapshot.py`) under ordinary `read` authority.
Read access covers transactions AND ledger/bank/available balances, freshness
and comparison basis. Connection discovery and configuration remain admin-only;
there is no separate balance permission and no per-account/tenant ACL today.
The snapshot is the requested account alone from `latest_sync_fetch`, with an
allowlisted schema excluding provider identifiers, bank numbers and secrets.
No fetch/import/reconciliation/basis observation happens on read; normal call
auditing and token last-use tracking remain. No schema change.

`kind=latest` remains explicit even when the enclosing ledger read has an
historical `as_of`. `balance` and `available_balance` stay separate, including
equal values; currency is the source currency, never guessed. Missing/invalid
amounts and unavailable comparisons are null, not zero. Closed, disconnected,
disabled, never-fetched, missing and ambiguous accounts have explicit states.
Source epochs retain their instant in UTC, offset-bearing ISO instants retain
their offset, date-only sources retain their date with no invented midnight,
and malformed timestamps are unknown. `fetched_at` is separate ingestion time;
freshness uses the source date and the configured stale-day threshold.

The live comparison uses the existing eligibility, sums and history/pin choice
below, explicitly `ledger_cutoff=all_recorded_dates` (future live postings
included), with both totals and the selected total. Its `difference` is always
bank minus that selected total; `matches_either_basis` separately describes the
existing clean-if-either-matches policy. This additive diagnostic does not
change the sync alert delta, discovery's legacy fields or the emission gate.
Available balance is not used in the comparison. Unknown/mismatched currency
and ineligible account types have an explicit comparison-unavailable reason.

Every successful sync ends by reconciling the feed-reported per-account
`balance` against the ledger (`feed/drift.py`, called from `sync_connection`
only — backfill pages and map re-imports never run it). It is the external
counterpart of §3.5's internal parity probe: it catches missed transactions,
duplicates, seam gaps, and sign errors on every sync instead of at the next
manual reconciliation (#146). **Warning only, never a gate**: no sync failure,
no auto-adjustment, no ledger writes; a bug in the check must not fail a sync
(the whole pass is exception-guarded). Resolution stays a human decision;
reconciling the account to its statement (§3.7) is the audited way to act on
it.

- **Eligibility.** Mapped `(connection_id, external_id)`, open
  (`closed_at IS NULL`), type ∈ {checking, savings, cash, credit_card} — or a
  brokerage account an admin opted in with `feed_balance_is_cash` (decision
  90), allowed only while its holdings are tracked by hand: its feed balance
  is then the account's CASH (a cash sweep, its positions in Purser), compared
  with its postings exactly as a checking account's is, with the same emission
  gate, basis history and pin, discovered fields and `whats_new` lines.
  Opt-in, because many brokers report the whole account value. Excluded:
  loan/property (their reported balance already feeds the valuation path, §8),
  brokerage without the opt-in (reported balance is market value,
  holdings-driven, §8), unmapped accounts, accounts with no parseable
  `balance`. Credit-card signs need no flip: SimpleFIN reports cards
  negative-when-owed, the same convention as our liability postings (a
  nonstandard bridge reporting cards positive would surface as an honest ~2x
  drift). The type set (`drift.ELIGIBLE_TYPES`, the postings-balance accounts)
  also scopes which open pendings widen a sync's window (§7.1, decision 74)
  and which accounts reconcile to a statement (§3.7); the brokerage opt-in
  joins the drift check only, not those two.
- **Dual-basis compare.** Banks differ on whether the reported balance
  includes pendings, so both live postings sums are computed in one grouped
  query — posted-only and pending-inclusive (`SUM … FILTER`; NOT the stored
  running balances, which are recomputed only at the `before_commit` hook and
  are therefore stale mid-sync, and pending-inclusive only). Clean iff either
  basis matches exactly (Decimal numeric equality). Otherwise the drift is the
  delta on the account's **basis** (next bullet). `available-balance` is
  ignored entirely — for cards it is credit-remaining, a different quantity.
  The canonical delta string is `str(delta.quantize(0.0001))`, used
  identically in the observation block, the event payload, and the dedup key.
- **Basis per account, from sync history** (issue #283, decision 64). Whether
  a bank's balance counts pendings is a property of the bank, so the basis
  belongs to the account, not to one sync. Over the account's last 20
  observations (`BASIS_WINDOW_SYNCS`: this sync plus the account's entries in
  the newest 19 `connection.sync` rows), each basis's delta — reported minus
  that ledger sum, recomputed from the stored `reported`/`posted`/`pending` —
  is compared step by step, and the basis whose delta **changed on fewer
  consecutive-sync steps** wins: the bank's true basis moves only when the gap
  itself does (a missed or in-flight transaction), the other basis also moves
  with every pending. Changes, not distinct values: a hold that comes and goes
  every sync has two values but changes on every step, and a changing delta is
  what opens episodes. Equal counts — a first sync, every step moving both
  bases alike, a quiet account whose bases never differ — keep the `basis` the
  previous observation recorded; with none recorded the per-sync rule decides:
  smaller |delta|, tie → pending-inclusive (the primary balance definition
  everywhere else). The choice is recorded as `basis` on every observation,
  clean ones included; the history is the existing audit memory, so no schema
  change and no warm-up after an upgrade. The basis only picks which delta is
  reported — cleanliness stays either-basis, so a basis guess can never create
  drift on an account whose other basis matches.
- **Per-account pin** (issue #307, decision 83). When an account's history is
  short or misleading, an admin pins the basis: `accounts.drift_basis_override`
  (`posted_only` | `pending_inclusive`, the drift vocabulary, so the pinned
  value equals the reported one; set through `PATCH /accounts/{id}`, admin
  scope, checking/savings/cash/credit-card only, audited in `account.update`).
  A pin only chooses which delta is reported — cleanliness stays either-basis.
  The history rule keeps running under it: each pinned observation also
  records `pinned: true` and `learned` (the basis the history picks), and the
  tie-break reads `learned` from a pinned observation and `basis` from any
  other. Clearing the pin (explicit null) therefore resumes exactly where the
  history would be, inheriting nothing from the pin. Unpinned observations
  carry neither key, so their blocks are unchanged.
- **Emission gate** (an in-flight transaction must not false-positive). For a
  nonzero delta, emit only when (a) the account has no ledger activity at all
  (nothing can be in flight; a freshly mapped empty account with a nonzero
  bank balance alerts immediately), (b) the feed's `balance-date` (unix epoch
  → UTC date) is **strictly** newer than `MAX(transactions.date)` over the
  account's live postings — same-day cannot order intraday events at date
  granularity, so it does not confirm; this also keeps newly-onboarded
  accounts quiet while their delta shrinks sync-over-sync — or (c) the
  identical canonical delta was observed by the previous sync (two consecutive
  syncs). Missing/garbage `balance-date` simply disables (b); the consecutive
  rule decides.
- **Cross-sync memory = the recent `connection.sync` audit rows.** The check
  returns a per-account observation block (`{delta|null, emitted, reported,
  posted, pending, balance_date, basis}`, plus `pinned`/`learned` on pinned
  accounts) that `sync_connection` stores under
  `balance_drift` in that row's `after`; the next sync reads it back (filter
  on plaintext action/entity columns; `before_after` decrypts via the ORM) —
  the newest row for the emission gate and the episode dedup, the newest 19
  for the basis choice. Datetime-granular (multi-sync days work),
  backfill-immune (backfill audits as `connection.backfill`), transactional
  with the sync (retry-safe), and it degrades conservatively if audit
  retention prunes an idle connection (a shorter history only means fewer
  steps for the basis choice).
  Rejected alternatives: an events-table memory cannot gate its own first
  emission; re-deriving from the previous raw fetch cannot distinguish
  backfill fetches (decision 32: request params unrecorded) and is unsound
  once pendings mutate to posted.
- **Episode-scoped dedup.** Exactly one `balance.drift` event per (account,
  delta) *episode*: emission is suppressed only while the previous observation
  carries the same delta with `emitted: true` (the flag is carried forward on
  every sync, including — for candidate/emitted entries — syncs whose payload
  omits the account, so one payload hiccup cannot amnesia an episode). A
  changed delta emits fresh (new dedup key); a drift that resolves and later
  reappears at the same delta is a NEW episode and alerts again — a bare
  existence check on `dedup_key` would suppress that second signal forever.
  `events.dedup_key = "{account_id}:{delta}"` remains the structural grouping
  id. Payload: account path, reported, both ledger bases, delta, `mode` (the
  account's basis), `basis_pinned: true` only when that basis is the pin,
  balance_date, raw_fetch_id, currency (encrypted at rest; nothing in it is
  filtered on).
- **Surfaces.** The event (wildcard webhook subscribers get it free); the
  `whats_new` digest (`balance_drifts`, capped at 3 + truncated flag, each
  line naming its `basis` — the event's `mode`, present only when recorded —
  and `pinned: true` only when the event's `basis_pinned` says so; the
  headline reads "(posted-only basis, pinned)"); the audit trail (observation
  block); and `GET /connections/{id}/discovered`, which carries
  `balance_date`, `ledger_balance` (pending-inclusive), `drift`,
  `drift_basis`, `drift_basis_pinned` and `drift_basis_learned` per account —
  **ungated and recomputed live** from the latest archived payload vs the
  current ledger, on the basis the same sync history (or the pin) selects
  (tri-state: both null = not applicable; ledger set + drift null = clean;
  both set = drifting; `drift_basis` and `drift_basis_learned` are set
  whenever `ledger_balance` is). Settings → Connections shows the result per account
  ("Compared with Purser"); its "How balances are compared" table (under
  Maintenance) renders the basis (and a "pinned" badge) next to the drift, and a
  per-row basis select (Auto, showing the learned basis, or a pin) that sends
  the `PATCH`; deliberate asymmetry: the UI
  shows current raw drift immediately (it is the convergence meter while
  onboarding/backfilling an account), the event stream stays quiet until
  drift stabilizes. `SyncOut` is unchanged.
- **Documented residuals.** A just-authorized transaction reflected in the
  bank's balance but not yet in its transaction list can emit one transient
  event when the balance-date is strictly fresh (self-resolves; episode dedup
  prevents repeats). A vanished-pending void can pair one drift event with the
  `pending.vanished` event — both describe the same feed inconsistency. Rapid
  manual double-syncs can confirm via (c) early: this moves *when* the single
  episode event appears, never adds events. Concurrent same-connection syncs
  share the existing check-then-emit race posture (matching/schedules idiom).
  A basis switch changes the reported delta, so it opens one new episode at
  the corrected delta — this is how an account corrects a basis the per-sync
  fallback guessed before its history could tell the bases apart. Setting,
  changing or clearing a pin is such a switch whenever the two bases differ. A sync
  where the other basis matches by coincidence (the pending total exactly
  equal to the gap) is clean and ends the episode; the gap reopens it.

### 7.4 Brokerage balance true-up (issue #591, decision 119)

A brokerage account whose holdings come from the feed is reported as its
postings (its cash) plus its holdings' market value (§8, decision 50). The
broker reports the account's whole balance in the same fetch, so the
account's cash is *reported balance − holdings value*. When the feed sends a
deposit without its buy row (or a buy without its deposit, or skips a sale's
proceeds), the postings keep cash that has already become shares, and every
balance surface and net worth read above (or below) the broker by exactly
that amount.

- **When.** At the end of every successful `sync_connection`, after every
  import it made (its gap windows and outage repair included), beside the
  drift check (§7.3), exception-guarded per account in a savepoint like it: a
  bug never fails a sync (`feed/trueup.py`). Backfills, refetches, map
  re-imports and archive replays never run it.
- **Who.** A mapped, open brokerage account with `holdings_source = 'feed'`
  and `balance_true_up` on (the default there, CHECK
  `accounts_balance_true_up_feed_brokerage`), in `equity.securities`'
  currency.
- **What.** One fetch gives the balance R (`balance`), its date B
  (`balance-date`, UTC date) and the holdings; their value H is read from
  the snapshot set stored for the fetch's date, valued as every reader values
  it (decision 92's overlay), once that set says what the fetch reports
  (below; decision 130). The target cash is R − H; the account's postings
  P are the pending-inclusive sum of chain heads dated on or before B
  (`reconciliation.ledger_balance`, the running balance's own definition).
  When |R − H − P| ≥ 0.01 Purser posts ONE flat transaction for the
  difference: posted, `origin = system`, dated B, payee "Balance
  adjustment", against `equity.securities` (cash that moved into or out of
  the holdings, never spending or income; `create_flat_transaction`'s
  `system_leg`); a `brokerage_true_ups` row names the fetch, the
  `account.balance_true_up` audit row carries reported, holdings value,
  postings before and the fetch, and `account.balance_adjusted` is emitted.
  Afterwards postings + holdings at the snapshot date equal R, so every
  balance surface and net worth agree with the broker. A sub-cent gap is a
  fund price's rounding, not missing cash.
- **Never on data it cannot trust** (each skip is recorded with its reason
  in the sync's `connection.sync` audit row under `balance_true_up`): no
  balance or no balance date; B after the snapshot's date (the fetch's UTC
  date) or more than `feed_stale_days` before it; holdings missing from the
  payload (`no_holdings`) or a symbol it lists twice (`partial_holdings`,
  stored once); a stored set for the fetch's date that is not what the fetch
  reports (`holdings_mismatch`): any row not a feed row, other symbols, or a
  quantity or value that differs at the columns' scales (the fetch's figures
  read by the importer's own `feed_holding` and rounded as Postgres rounded
  them). The set is trusted by its content, not its provenance (decision
  130): the importer keeps the day's first set (decision 88's one row per
  date and symbol; a later fetch adds only symbols the day lacks), so a later
  fetch that day — after a deploy, a newly mapped account or the switch
  turned on — adjusts while its holdings still match, and a price that moved
  during the day waits for the next day's first fetch; a holding with no value
  (`unpriced_holdings`, decision 92); a closed account,
  hand-tracked holdings or the switch off; another currency; a fetch that
  already adjusted the account (UNIQUE `(account_id, raw_fetch_id)`).
  An account the feed reports with no holdings is not adjusted: with nothing
  to subtract, the balance is a cash figure the drift check's opt-in
  (decision 103) is for.
- **It is Purser's bookkeeping, not a trade.** The row carries a system leg,
  so the matcher, the transfer pool, rules, schedule detection and the
  classifier leave it alone (the decision-103 machinery); it is no copy of a
  trade's cash (the double-count probe looks for a category on the other
  side, and a broker's copy is linked only to a recorded trade, decision
  104); the register labels it `balance_adjustment`, and it never needs
  review (decision 141: it has a category and is no bank-sync row). No
  recorded trade holds it, so a
  person may recategorize it (`update_transaction`) when they know what the
  gap was; there is no separate undo, because a wrong figure is replaced by
  the next fetch's true-up (a buy row the broker sends later moves the cash
  back, and the next true-up puts it in step again).
- **The switch.** `PATCH /accounts/{id}` `balance_true_up` (write scope: it
  decides what Purser books in the user's own ledger, like a category, not
  feed configuration), MCP `update_account(balance_true_up)`, and the
  account settings checkbox "Keep cash in step with the broker's balance";
  audited in `account.update`. Off stops future adjustments; past ones stay.
  Switching the holdings source to manual clears it, back to the feed turns
  it on (the default for feed holdings).

### 7.5 Starting balance from the bank (issue #585, decision 123)

A feed delivers about three months of rows and no balance from before them,
so a newly mapped account's postings sum to a fraction of what its bank
reports, and net worth is off by the difference on every account. The
starting balance is ONE system entry standing for everything before the first
row Purser holds (`purser/starting_balance.py`).

- **Who.** An open, mapped checking, savings, cash or credit-card account
  (`drift.ELIGIBLE_TYPES`: the accounts whose balance is their postings) whose
  latest sync fetch carries a usable balance in its currency
  (`feed/snapshot.account_snapshot`: status `ok`, a comparison, not stale).
  Refused otherwise with a code naming why; a brokerage account, a loan and an
  asset take their value from the feed and need none.
- **When.** Asked for, never implied: the map form's "Start from the bank's
  balance" (ticked for a new account, unticked for an existing one, whose
  ledger may be deliberate) sends `starting_balance: true` on
  `POST /connections/{id}/map`, which sets it after the re-import and skips it
  silently where it does not apply; `POST /accounts/{id}/starting-balance` and
  MCP `set_starting_balance` (write scope, `dry_run`) give one to an account
  that lacks it. All are idempotent: an account that has one is answered with
  it. The API's own default is off, so an API client's mapping does what it
  did before.
- **What.** `amount = reported - before(basis) - older`:
  - `reported` is the bank's balance in the feed's sign (a card negative when
    owed, the ledger's convention, §7.3), so no caller flips a sign;
  - `before(basis)` is the account's ledger sum over ALL recorded dates on a
    basis when it was set: the §7.3 live comparison's own cutoff, so rows a
    bank dates ahead of the ledger day are counted and there is no day to wait
    for (a reconciliation refuses a future date, §3.7; this records no date);
  - `older` is the sum of the account's live rows dated before the `horizon`,
    the earliest row it held when it was set (zero then).
  The entry is a flat posted transaction, `origin = system`, payee "Starting
  balance", against the system account `equity.opening_balances`
  (`create_flat_transaction`'s `system_leg`; migration 0059 seeds it), dated
  the day before the account's earliest row, so every balance from the first
  feed row onward is what the bank would have shown and a balance series has
  no jump on the day of setup. `account_starting_balances` keeps the facts it
  was derived from. When the ledger already agrees, the row is stored with
  amount 0 and nothing is posted.
- **Equity, not income.** A category would put the whole balance of every
  account into income (QIF's own opening balances book to
  `income.opening_balances`, a file's statement that an import preserves);
  the system account keeps it out of every spending and income report, and
  the decision-103 machinery keeps the matcher, the transfer pool, rules,
  schedule detection, splits and the classifier away from the row.
- **It gives way to older history.** A row that arrives dated before the
  horizon (a QIF or CSV import, a feed backfill, an archive replay, a
  transfer's other leg, a backdated entry) is part of what the entry stood
  for: `reseat` recomputes `older` and replaces the entry through the
  correction pair (a posted row is corrected, never edited), dated the day
  before the new earliest row. The entry moves by exactly minus the rows'
  sum, so NO balance on or after the horizon changes, and a reconciliation
  claim there stays in balance. A row inside the feed's window is not older
  history: the entry stays and the drift check reports the difference, as for
  any account. History that reaches back to the account's opening leaves the
  entry at zero.
- **It follows the basis the sync history shows.** Whether a bank's balance
  counts pendings is learned from an account's sync history (§7.3). A new
  account has none, and the per-sync rule (the smaller of two deltas that both
  lack the whole history) says nothing, so the entry is first derived
  pending-inclusive, the comparison's own tie-break. A pin decides at once.
  Otherwise only evidence counts (`_evident_basis`: decision 64's rule
  without its tie-breaks, so one basis's delta changed on fewer sync steps
  than the other's): when it shows the other basis and the two sums differed
  when the entry was set, `reseat` re-derives the entry on it. Only while
  `reconciled_through` is NULL: a reconciliation is a person's statement about
  the balance, which a basis switch would move.
- **Where it runs.** `reseat_all` after every `sync_connection` (beside the
  drift check and the true-up), backfill, refetch, archive replay, manual
  import and mapping; each account in its own savepoint and never waiting on
  another writer's account lock (it may already hold the balance watermark
  that writer needs next: `SKIP LOCKED`, and the next pass has the account).
  Like the drift check, a failure never fails the import. A changed entry is
  listed on the caller's audit row under `starting_balances`.
- **Not a reconciliation (§3.7).** It records no claim and moves no marker,
  and it is refused where it would contradict one: a reconciled account that
  does not already agree with the bank (`reconciled`). "The statement said X
  on D" stays an explicit, audited write.
- **Purser's own entry.** The register labels it `starting_balance`, and it
  never needs review (decision 141); an edit, a recategorize, a
  split, a match and a transfer merge are refused, naming the two ways to
  change the account's balance (reconcile to a statement, or remove it).
  `DELETE /accounts/{id}/starting-balance` and `set_starting_balance(remove)`
  reverse it to zero and delete the row, so nothing keeps it afterwards.
- **Audit and event.** Every write is `account.starting_balance` with
  `reason` (`set`, `older_history`, `basis`, `removed`), the amount before and
  after, the entry's date, the basis, the bank's figure and the fetch; the
  correction pair audits as `account.starting_balance_replace`;
  `account.starting_balance_set` is emitted with the same facts.

## 8. Investments, property, loans, net worth

- Brokerage: normal cash transactions + a `holdings_snapshots` time series
  from ONE source per account, `accounts.holdings_source` (decision 88):
  `feed` (SimpleFIN snapshots, the default) or `manual` (positions recorded by
  hand and projected into the same table, below). A hand-tracked position may
  track tax lots and an account may hold equity awards (decision 107, "Lots,
  captures and awards" below); a feed account holds snapshots only. No
  TWR/IRR and no tax computation; the only buy/sell postings are the cash of a
  hand-recorded trade (decision 103, below), rows a person, an agent or a
  rule marked a securities trade, and balance true-ups (decision 119, below
  and §7.4).
- **Securities trades a person marks** (issue #591, decision 119; amends
  decision 103). Purser never decides which rows are trades: brokers word
  them differently ("YOU BOUGHT", "Buy", "Reinvestment"). On a brokerage
  account whose holdings come from the feed, a buy or sell row is cash the
  feed's holdings already count, so it is neither spending nor income.
  - *The mark.* `PATCH /transactions/{id}` and MCP `update_transaction` take
    `securities_trade: true` in place of `category`, and the register's
    category picker offers "Securities trade" on such an account's register
    only. It is the ordinary category edit (§4: in place on a pending row,
    the correction pair on a posted one, audited) with the
    category leg re-pointed to `equity.securities`; `equity.securities` as a
    `category` is still refused everywhere. Refused (422) on any other
    account (another type, or hand-tracked holdings, where the trade is
    recorded as a position event and this row linked as its cash, decision
    103, so the shares and the cash move together and the double-count probe
    sees it), on a transfer, a split, an expected row (schedules never book
    to it), together with a `category`, and on a row a recorded trade holds.
    Classifier, payee memory, schedules, close adjustments, split lines and
    the generic category pickers keep refusing it.
  - *Changing it back.* A marked row is edited like any row: a `category`
    changes it back (`securities_trade: false` needs one); an amount, date or
    label edit keeps the mark. What decides is whether a recorded trade
    holds the row (`ledger.held_by_trade`: a position event, standing or
    reversed, names a row of its bank line — its correction chain, or Purser's
    own cash row a broker's copy took over): such a row stays read-only
    (`TransactionOut.securities_trade_locked`, `_flat_legs`), every other row
    on `equity.securities` is editable. A marked row carries a system leg,
    so it stays out of the matcher, the transfer pool, schedule detection
    and rule candidates; converting it into a transfer is refused until it
    is changed back to a category.
  - *Rules.* A categorize rule may target "Securities trade" (REST
    `securities_trade: true` in place of `category_id`, MCP
    `propose_rule(securities_trade=true, account=…)`; `RuleOut.securities_trade`)
    only when its `account_ids` is non-empty and every one is a feed-holdings
    brokerage account (`rules._check_category_target`, on create and on any
    edit of the target or the scope). It runs like any categorize rule: at
    import (the row is born booked to `equity.securities`), in the nightly
    categorize pass over uncategorized rows, and through apply-history,
    dry run first; drafts never execute and activation needs no count
    confirm, since a categorize rule only acts forward until apply-history.
    A row whose account has since switched to hand-tracked holdings takes no
    answer (`categorize.fits_securities_target`; apply-history counts it as
    `skipped_not_trade_account`).
  - *The rule a mark proposes* (decision 67's flow). Every mark through
    REST or MCP upserts one `trade_rule` suggestion (`source = mark`, no
    confidence): a `TradeRuleDraft` for a categorize rule on the row's
    account, `payee_or_description` `prefix` the first two words of its
    payee (else its description), the row's direction. Fingerprint: the
    account, the text's blind index (never plaintext) and the direction, so
    a repeat mark refreshes the open card (`seen_count`, the marked rows as
    evidence) and the PATCH response carries its `suggestion_id`. Nothing is
    proposed for a row with no text, when a securities-trade rule on the
    account (draft, active or disabled) already matches the row, after a
    rejection of that draft, or after a `counterparty` rejection (any trade
    rule for this account). Accepting (`edit_then_accept` edits
    `match_field`, `match_mode`, `match_text`, `direction`) creates the rule
    as a DRAFT and answers with `projected_matches` (apply-history's dry-run
    count); activating it is the ordinary state change. The headline names
    the account and direction only; the matched text stays in the draft,
    withheld from agents like other bank text.
- **Manually tracked holdings** (issue #390, decisions 88/89). For a
  brokerage account whose bank sends cash but no holdings.
  - *Exclusive source.* Readers take every row at an account's newest
    `as_of` (`holdings_addends`, `latest_holdings`, the balance series), so a
    date carrying rows of both sources would drop symbols. An admin switches
    the source (`PATCH /accounts/{id}`, field-conditional admin scope like
    `feed_start`, audited `account.update`). Feed → manual touches no row:
    the projection starts the day after the account's last FEED snapshot, so
    feed history is never rewritten. Manual → feed needs a feed mapping
    (422 without one) and touches no row either; it records the moment
    (`accounts.holdings_source_changed_at`, database clock) and opens the
    period (`accounts.manual_period_open`). The hand-tracked set stays in
    effect, so the switch day keeps its value, until the first fetch taken
    after that moment ends the manual period in the importer, once
    (`projection.end_manual_period`, audited `account.manual_period_end`):
    the manual rows dated on or after the fetch's date go, a MANUAL zero row
    (a tombstone with its `position_id`) dated that day ends each
    hand-tracked position the fetch does not report, the fetch's set imports,
    and net worth is re-marked from that date. A later fetch that day
    reporting a tombstoned symbol replaces the tombstone. A feed that sends
    cash and no holdings so leaves the account holding nothing from its first
    fetch on; the history before stays, one source per date and at most one
    row per (account, date, symbol). Tombstones never move the feed floor, so
    a later switch to manual re-derives the hand-tracked history with no
    hole. An account whose period is still open and whose feed mapping goes
    (unmapped, remapped, closed) ends it that day, every position tombstoned. Positions and events stay, read-only until the
    account is switched back. `list_holdings` reports the newest set's own
    source, not the account setting.
  - *Positions and events.* A position is one symbol on one account (one
    open per symbol). Its share count is the history of its append-only
    `position_events`: `set_quantity` (absolute, optional total
    `cost_basis`), `buy`, `sell` (deltas), `split` (a ratio, below), ordered
    by `(occurred_on, created_at, id)` with a split first in its day. A correction is a reversal row; neither
    it nor the event it reverses counts. Basis is average cost: a buy adds
    `quantity × price + fees` when priced (else the basis becomes unknown), a
    sell removes `basis × sold / held` rounded to 4 places, so removed and
    remaining basis always sum to the basis before. A `set_quantity` with a
    `cost_basis` sets the basis; without one, a re-count of the count held
    just before keeps the running basis, a changed count makes it unknown,
    and a count of zero has a basis of zero. Every write checks the
    WHOLE timeline after it — a backdated sell can push a later date below
    zero — and is refused (422) naming the first such date; an event dated
    after today is refused, because the projection runs only to today. A
    position closes only while it holds nothing, and a symbol's positions
    on one account never overlap in time: after EVERY event, recorded or
    reversed, the days the position occupies (`core.occupied_span`: the
    days it holds shares, from its effective events, plus the day it sold
    out) must not meet the days any other position in the symbol occupies,
    or the event is refused (409), since a date holding both would count the
    shares twice. The check looks both ways, so a position reopened or
    backdated into another's span is refused once it would hold shares
    there; a closed position's span ends at its sell-out day, not at a later
    re-confirmed zero; the sell-out day itself is refused to a re-buy, since
    that day's set would carry both; a reversed event and its reversal are
    not history, so a position that never held shares occupies nothing. A
    closed position reopens (`PATCH /positions/{id}` with `closed: false`,
    write scope, audited `position.reopen`, `position.updated`
    `change='reopened'`) so a wrong event — a final sale, say — can be
    reversed, recorded again and the position closed again; the reopen is
    refused (409) while another position in the symbol is open on the
    account (one open per symbol) or a later one exists (its history follows
    this one's, so a correction here could overlap it). Every write locks the
    account, then reads the position again (`service.lock_position`), so a
    write that waited on the lock sees what the writer before it committed:
    a close refuses it, an earlier `opened_on` stays. Writes are write scope at
    every surface (a position has no pending state; decision 73's reasoning):
    REST `/accounts/{id}/positions`, `/positions/{id}[/events]`,
    `/position-events/{id}/reverse`; MCP `record_position` ("I hold N as of
    D": opens the position if needed, then a `set_quantity`),
    `record_sale` (a `sell` with its cash, decision 103) and
    `reverse_position_event` (the reverse route: an agent undoes a wrong
    `record_sale` or `record_position`), and `reopen_position` (the reopen,
    its rules unchanged; both answers and the "position is closed" refusal
    carry the `position_id`).
  - *The projection* (`purser.holdings.projection`). Manual rows are a pure
    function of the events, the closes, the feed floor and today, so they are
    regenerable: rows are compared on (date, position) and only the ones that
    differ are rewritten. Bounds: from the first effective event (or the day
    after the last feed snapshot, if later) to today (or the close date). A
    row set is written on every event date and every price date of a symbol
    some position holds that day; every set carries a row for EVERY position
    held that day; the day a position sells out gets a zero tombstone (else
    the previous set would stay newest and bring the shares back, in net
    worth and in `readmodel.v1_holdings_latest`); the first set also lists
    known positions at zero, so it replaces whatever came before. A held
    position with no price gets `market_value` NULL: it adds nothing, and the
    read surfaces report it as unpriced (`no_price`), never as 0. The
    projection runs synchronously in the writer's transaction, under the
    account row lock (FOR NO KEY UPDATE, ids in order, taken before the
    balance watermark — reconciliation's lock order, §3.7, so a sync that
    holds the watermark while its posting inserts take KEY SHARE never waits
    in a cycle), and lowers `networth_dirty_from` to the first changed date
    (a trade's cash still in transit rides in the rows: decision 104):
    net worth heals through `consume_watermark` (decision 38) with no manual
    rematerialization. Readers are unchanged (decision 50's overlay).
    A write projects only its window (#404): the rows from its date to
    today are computed (`core.projection_rows(start=…)`, exactly the full
    computation's rows from that date: what the set before the window
    showed is read off the day before it, since every date that changes a
    position's shares or cash in transit is a change date) and compared,
    from the closes a book needs from that date on (`projection.price_books
    (start=…)`: the closes dated then or later, the newest stored date
    before it and the feed-implied close in effect, dated the first day of
    its unchanged run), so a write dated near today costs its window, not
    the account's history. Hypothesis tests on real Postgres pin both to the
    full computation. `manual_spans` still reads one grouped row per
    snapshot date of the account.
  - *Prices* (decision 89). `security_prices` holds manual closes
    (`record_price`, an upsert of that date) and provider closes. Resolution
    is NEWEST DATE FIRST; the source order — manual, then a provider, then
    feed-implied — only breaks a tie between closes of one date, so an old
    manual close never pins a symbol. A reader that needs only today's
    close (position states, `/prices/status`, staleness, the value of
    unvested units) loads only the
    closes in effect today (`projection.latest_books`: the newest stored
    date per symbol through a LATERAL query, and the feed-implied close in
    effect), resolved through `core.PriceBook` like any other book (#404).
    `record_price` loads the books of every account it re-projects once,
    projects each from its date, and lowers the watermark once after the
    last, to the earliest changed date, so the watermark row is held from
    then to the commit only. A feed-implied close is market value /
    quantity of a feed snapshot of the same symbol that day, computed on read
    and never stored. The provider is `none` (default), `tiingo` or `eodhd`, with an optional fallback provider (decision 139)
    (`price_provider`, env or Settings → Market data); its API key is Purser's own
    write-only secret in `app_settings`, never an env value, a log line or a
    response. The provider sees ticker symbols only. The daily job
    `prices.fetch_daily` (06:40 UTC, after the sync, before the 07:30
    materialization; also an admin's `POST /prices/fetch`) asks the provider,
    for every symbol a position on a manual account has held (closed
    positions and closed accounts included), for the dates its positions
    need less the date ranges the provider has answered for good
    (`core.needed_ranges`, `core.fetch_windows`). Each position needs its
    held span — from its first day holding shares to its last: today while
    it holds them, its account's close date for a closed account, else the
    day before the date that sold it down to zero, read from its EFFECTIVE
    events (`core.held_span`) — from a week before its first day (the close
    in effect on a weekend or holiday is dated before it; clamped at the
    first representable date). Two positions' spans stay apart. The answered
    ranges are a `datemultirange` per (symbol, source) in `price_answered`,
    never the span between the oldest and the newest stored close, so an
    island of old closes (a reversed history, an account switched back to
    the feed) covers its own dates only and a gap next to it is still asked
    for. An answer is final for dates at least three days old (a provider
    publishes the latest closes late) and up to the newest close it
    returned (`core.answered_through`); an empty answer or a not-found for
    such dates counts as answered, so a range it has nothing for (before a
    listing, a weekend after a sell-out, an unknown ticker) is asked for
    once while a too-recent "nothing" is asked again. The run reads what
    it needs (the held spans, the answered ranges) and ends that
    transaction before any provider call; it asks through one shared HTTP
    client, and writes each symbol's answers in that symbol's own short
    transaction — its closes, the `price.closes` audit row recording them
    (committed together, #405), its failures, and last the watermark where
    a feed row valued from stored closes holds it — so no connection idles
    in a transaction across a provider call and the watermark is never held
    across one (#404). A symbol whose write fails as a whole rolls back
    alone and is reported (`store failed`). The windows go newest
    first; each is asked, stored and recorded inside its own try, so a
    window the provider refuses, or whose store fails, never starves
    another or the run, and a failed window is asked again on the next run. One
    failing symbol never blocks another — whatever its provider call raises
    fails that window only (`price.fetch_failed`, once per symbol per day,
    with a `reason`) — and one absurd close fails no more than its row: the
    parser rounds a close to six places in a local decimal context, then
    drops one that does not fit a price, counts it and reports it the same
    way, and stores the rest. Every close is range-checked again where it
    enters valuation (`PriceBook`), so a feed-implied one (dust shares, a
    large value) cannot be absurd either, and a market value that does not
    fit an amount at its close is no price for that row (`core.valued`),
    never a failure of the whole account. Every failure surface carries the
    reason: the run's `failed[]`, its `price.fetch` audit row,
    `GET /prices/status` `last_failure` and Settings → Market data. The job then
    re-projects every manual account (this also picks up
    feed-implied prices and heals a missed trigger, at no cost when nothing
    changed); then emits `price.stale` once per symbol per stale close. A
    close is stale when it is older than `price_stale_days` (7). Only a
    symbol HELD today (an open position on an open manual account with more
    than zero shares, `prices.open_symbols`) is fetched daily, can turn stale
    and is listed in `GET /prices/status`; one sold down to zero but not yet
    closed is history, like a closed one. The status also reports the job's
    `last_run_at` (its newest `price.fetch` audit row) and `next_run_at`
    (#678). Nothing calls a provider from an ordinary request path.
  - *A trade's cash* (decision 103). A `sell` moves its net proceeds
    (`quantity × price − fees`) onto the account unless `proceeds_to` is
    `none` (shares withheld for tax); a `buy` takes its cost
    (`quantity × price + fees`) off it only with `funded_from='cash'` (a
    payroll plan purchase is funded from outside). Either is rounded once,
    half up, to the cent: a broker settles in cents, and the feed's copy of
    the cash reads in cents. The shares come first: the whole timeline, with
    the new event in it, must pass before the cash is planned, probed or
    posted, so an oversell is the 422 naming its date whatever the cash
    would have run into, and a dry run fails exactly like the call.
    - *The posting.* One ordinary posted flat transaction, dated the trade
      date (or `settle_on`, a later day, for a broker whose cash should post
      at settlement), `origin='system'`,
      balanced against `equity.securities` — a SYSTEM virtual account of
      type `equity`: virtual like a category (outside net worth and the
      running balances) but never a category (§3.2), so spending, income,
      the classifier, payee memory, schedules and detection never see
      it (a rule may target it only on feed-holdings accounts, decision
      119). Net worth is unmoved by the posting: the projection moves the
      shares on the trade date, so by default the cash arrives the same day
      the shares' market value leaves the holdings; cash that lands later —
      a later `settle_on`, a linked bank row, a broker row that took
      Purser's over — is *in transit* until its date (decision 104, below).
      `equity.securities` is USD and v1 is single-currency (decision 4): on
      an account in another currency a trade moves no cash — one that would
      is refused (422), so it is recorded with `proceeds_to` /
      `funded_from` `none` — and a link refuses a row whose currency is not
      its account's.
    - *The double-count probe.* Before posting, the account is probed for
      its own copy of the cash — the shape a broker's "SOLD" row has: a
      live (pending or posted) chain head with exactly two legs, that amount
      (same sign, to the cent) on the account and a category on the other
      side — dated from the trade to five days after settlement
      (`settle_on`, else the next business day, T+1, when a broker books
      it); a transfer, a split, a corrected original, a trade's cash or a
      reconciliation adjustment is not one. A copy found refuses the write
      (409 `cash_already_recorded`, naming the row and the ways out) rather
      than counting the cash twice: `transaction_id` LINKS that row when it
      is the trade's cash (a pending copy is linked once it posts, so its
      409 says to record the sale then), and `force_cash=true` — an explicit override,
      audited on the trade's `position.record` row with the row it posted
      over — posts the cash when that row is a different payment of the same
      amount.
    - *A copy that arrives later* (decision 104, #408). The probe runs when
      the trade is recorded; a copy the feed delivers AFTER Purser posted
      the cash is caught at import (`importer._import_account`, every import
      path: a sync, its gap windows, an outage repair, a manual refetch, a
      backfill, a replay). A new feed row on the account of exactly the
      amount of a standing trade's cash that Purser posted itself (a live
      posted row, origin `system`, no content hash, not a correction), dated
      from the trade to five days after the later of its `settle_on` and the
      next business day (`cash.copy_window_end`, the probe's own window),
      is imported as usual and then LINKED as the trade's cash, exactly as
      `transaction_id` links a row (`position.link_cash`), and Purser's row
      is voided with `superseded_by` pointing at the link's replacement
      (the one mutation a posted row allows, as in a transfer merge),
      audited `position.feed_cash`; the oldest such trade takes the row, a
      trade at most one. The trade's event still names Purser's row, and
      every reader of a trade's cash follows `superseded_by` to the live one
      (`cash.live_cash`: the undo, the register's lock, the purge's refusal,
      the projection's cash date). A pending copy is not stored at all
      (`skipped_trade_cash_pending`; a link takes only a posted row), so the
      posted row the bank books later takes over; it is skipped while any
      standing trade's cash of that amount and window exists, taken over or
      not, so a re-import skips it again. A row outside the window, of
      another amount, or beside a trade whose cash was already linked is an
      ordinary row (the drift check shows a double count left that way on an
      opted-in account, §7.3). Import stays idempotent: the copy is stored
      with its content hash; `linked_trade_cash` (also counted in
      `imported`) is in the sync, gap-repair, refetch and backfill results,
      and `skipped_trade_cash_pending` in the sync's (the other paths fetch
      no pendings).
    - *Cash in transit* (decision 104, #421). The shares leave the holdings
      on the trade date while the cash keeps its own date — Purser's row on
      `settle_on`, a linked row (or one that took Purser's over) on the
      bank's. From the trade date to the day before that date the projection
      counts the cash (a sale's proceeds +, a funded buy's cost −) in the
      position's row: added to the held row's market value, or, once the
      position holds nothing, as a zero-share row worth only the cash;
      `holdings_snapshots.in_transit` records it, the cash date is a change
      date (the next set drops it, with a tombstone for a carrier row), and
      only effective events count, so a reversed trade carries nothing. A
      held row with no value (no price, out of range) stays without one.
      `latest_holdings` keeps a zero-share row that carries cash, `list_holdings`
      shows `in_transit` and leaves it out of `unrealized_gain`, and
      `GET /holdings` returns it.
    - *The link.* `transaction_id` re-books the row to `equity.securities`
      through the ordinary reversal-pair correction (the trade settles on
      that row's date). It names exactly this trade's cash: a posted chain
      head on the account, one real leg and one category leg, of the trade's
      sign and its net to the cent (so a cash-moving trade always needs its
      price), dated from the trade to five days after its next business day
      (the trade alone sets a link's window: `settle_on` is the row's own
      date and never widens it), and settling no bill (a live match on any
      row of its correction chain is refused, naming the match and its
      remedy: reject a proposal, unmatch a confirmed one; sale cash never
      settles a bill); any other row,
      or an id that names no row, is a 422, never a re-booked sale.
    - *The cash and the shares move together.* A trade's cash row cannot be
      edited or recategorized (`_flat_legs` refuses it). It, the bank row a
      trade linked and the correction chain between them — every row
      `ledger.trade_cash_lineage_ids` names: one with a system leg, or one
      whose chain's live head has one, so a row freed by its trade's
      reversal is ordinary again — stay out of the matcher's candidates, the
      transfer pool and schedule detection's history (`link()` puts the
      system leg on the replacement, so the bank original, still posted,
      would otherwise pool and merge, or recur as a deposit), and a
      conversion's merge leaves them out. Every explicit path refuses one
      (422, `ledger.refuse_trade_cash_lineage`): a transfer merge
      (`confirm_transfer`, the auto-linker's merges), a conversion to a
      transfer (absorb, merge or in place) and a match (`match`, Mark paid,
      confirming a proposal) — sale cash never settles a bill, and the
      reconciler's pending-to-posted carry releases a bill rather than move
      its match onto a successor a trade claims — and so does
      `purge-feed-rows`, naming the trade: deleting the linked bank row would
      NULL its chain's lineage and leave the trade impossible to reverse, so
      the trade is reversed first (which frees the row), and the purge then
      takes the row's whole correction chain (`--include-corrections`), so
      no replacement stands beside the replayed row. The automatic passes (the
      nightly matcher, the auto-link pass) read the lineage once
      (`trade_cash_lineage_set`) and test membership for every candidate,
      auto-match and merge; the explicit paths walk the row's chain
      (`is_trade_cash_lineage`); the transfer pool, an explicit
      counterpart and an absorb target leave trade cash out through
      `matching.trade_cash_clause` (decision 102's one term: on chain heads,
      a row with a system leg). Every one of them locks the bank row first
      (FOR NO KEY UPDATE, read afresh: `ledger.lock_transaction`, and
      `ledger.lock_rows` on the merge, absorb and conversion paths, which
      then refuse a row that changed, `RowChanged`): a sale's `link`, a
      match (`_execute_match`), a transfer merge (both rows, in id order)
      and a conversion exclude each other, so no guard passes on a state the
      other writer is about to change. Explicit paths wait; the automatic
      ones (the matcher's auto-match, the auto-linker's merges and absorbs,
      the classifier's and rules' conversions) first take the lock with
      SKIP LOCKED and skip a held row, or one a trade claimed meanwhile
      (`RowBusy`, distinct from `RowChanged`: the row may be unchanged, only
      busy), for their next pass — they may already hold the balance
      watermark the waiting writer needs. `purge-feed-rows` takes the
      account lock a sale takes before it reads the links. Lock order stays
      account, then row, then the watermark.
    - *The undo.* Reversing the trade undoes its cash through the ledger's
      reversal pair (guardrail 3: a posted row is corrected, never offset).
      Purser's own row is corrected to nothing: the replacement keeps both
      legs at zero, so the chain nets to zero and its live head records the
      undo (a bare reversal would be a head of its own and leave the
      heads-only running balances at -X where every sum shows 0). A linked
      row is corrected back to the category it had. A cash row that is no
      longer a posted chain head is refused rather than undone.
- **Lots, captures and awards** (issue #393, decision 107; amends decision 8
  and §13 for hand-tracked positions). Provider-neutral: Purser models,
  validates and serves lots and awards; reading them off a broker's pages is
  the agent's job, never Purser's.
  - *A sub-ledger.* A position's share count stays the history of its events
    (the projection, prices, cash and net worth are unchanged). A lot
    (`lots`) is opened by one event — a `buy` with a lot (by default on a
    position that already tracks lots; `unallocated` keeps a buy's shares
    out), or a `vest`, which always opens one — and counts from that event's
    day; or it is ADOPTED from a capture and counts from the END of the
    capture's as-of day, so only a later day may draw on it (the broker's
    figure already left out that day's disposals). A lot is live while its
    opening event is effective and it is not voided. Its remaining quantity
    is its quantity less its live dispositions (`lot_dispositions`, live
    while their event is effective; a reversed event's rows stay, inert).
    `acquired_on` sets the term; `effective_on` the ledger day.
  - *The invariants* (`core.lots.check`, run by `service._check_timeline`
    after EVERY write to a position with lots — an event, a reversal, a
    recount, a capture, a void — so no entry point bypasses them): no lot
    below zero; on every day the counted lots hold at most what the position
    holds (the difference is UNALLOCATED, derived, never stored); a
    disposition draws only on a live lot it may draw on that day; once any
    lot can be drawn on, every `sell` / `transfer_out` is allocated in full.
    A refusal is a 422 whose `detail.code` names the rule (`coverage`,
    `overdrawn`, `dead_lot`, `before_lot`, `unallocated_disposal`,
    `allocation_required`, `insufficient_lots`).
  - *Disposals.* A `sell` (cash exactly as decision 103: the probe, the
    link, the in-transit value, the undo) or a `transfer_out` (shares that
    left with no price and no cash — never invented as a sale) on a day lots
    can be drawn on names them: specific identification `lots [{lot,
    quantity}]` (a lot id, the broker's reference matched by blind index, or
    `unallocated` for shares outside every lot), or a method — `fifo`
    (acquisition date, then ordinal), `lifo`, `hifo` (basis per share,
    highest first; refused while a candidate has no basis). A method never
    reaches the unallocated shares. Each disposition records its basis
    (pro rata to the lot's total, 4 places, never more than is left; the
    disposition that empties a lot takes the remainder, so the lot's
    dispositions plus its remaining basis are its basis exactly), its share
    of the net proceeds (the sale's cash amount in cents, spread pro rata in
    units of 0.0001 by largest remainder: the parts sum to it exactly and
    none has the other sign, however small the amount or many the lots), the
    realized gain when both are known, and
    the term (`long` only AFTER the one-year anniversary; a Feb 29
    acquisition's anniversary is Feb 28). A backdated disposal draws only on
    shares no later disposal consumed.
  - *Basis.* A lot's basis is per share and total, or unknown (both NULL);
    a buy's lot takes the buy's cost with fees, a vest's the fair market
    value. A given total is authoritative and stored as given (filling or
    replacing a basis from a capture keeps the broker's total, never one
    rebuilt from a rounded per-share figure); a derived per-share figure or
    total must fit its column, or the basis is refused; a row with no shares
    left carries no basis. A lot-tracked position's `cost_basis` (position states,
    `list_holdings`, the projection's `holdings_snapshots.cost_basis`, hence
    unrealized gain) is the sum of its counted lots' remaining basis, NULL
    when any share sits in a lot with no basis or outside every lot — never
    the running average. Before its first lot counts, a position keeps the
    average-cost basis of simple mode.
  - *Captures* (`upsert_lots`, `POST /accounts/{id}/lot-captures`;
    `upsert_awards`, `POST /accounts/{id}/award-captures`). A broker's list
    as of a day, `complete` (each listed symbol's whole list) or `partial`
    (only these rows). The dry run (the default) is the reconciliation: a
    plan of changes and conflicts per symbol and `plan_hash`, a keyed hash of
    the request, the plan and a digest of every fact the plan read. A commit
    takes the account lock (the lock order every holdings writer uses),
    recomputes the plan and refuses (409 `preview_stale`) a hash that is not
    the caller's `expect_hash`; refuses (409 `capture_conflicts`) a plan with
    conflicts unless `skip_conflicts` (a symbol with any conflict is then
    left out whole); archives the canonical request in `raw_fetches`
    (`source='capture'`, raw-first); records `holdings_captures`; applies;
    audits `capture.apply`; emits `holdings.captured`. The exact request
    again (same keyed `request_hash`) is a no-op answered with the first
    capture — also for a concurrent duplicate that waited on the lock. The
    same economic content later (a new captured_at or as_of) records a
    capture with `repeat_of` for freshness and changes nothing else.
    - *Identity.* A row matches a lot by its broker reference, else by
      (acquired_on, plan, ordinal). Reference-less rows of one date and plan
      must carry distinct ordinals (422 otherwise); a referenced row meeting
      exactly one reference-less lot of its date and plan assigns the
      reference, several is `ambiguous_identity`.
    - *Never inferred, always a conflict:* fewer shares left in a lot
      (`quantity_decrease`: record the sale or transfer out naming it), more
      (`quantity_increase`), a lot a complete capture leaves out
      (`missing_from_capture`), a complete total below Purser's count with
      every lot accounted for (`unexplained_decrease`), a known basis that
      differs (`basis_differs`; `basis_policy='replace'` takes the broker's
      while nothing drew on the lot, else `basis_locked`), a partial
      capture's new lots exceeding the unallocated shares on any day from
      as_of (`insufficient_unallocated`), and a capture older than the
      newest applied for that symbol (`stale_capture`: compared, never
      applied) — ordered by as_of, then by `captured_at`, so an earlier
      reading of the same day never overwrites a later one; awards are
      ordered the same way per account. An exact retry stays a no-op. A partial capture never changes the share count; a complete
      one recounts the position UP to the broker's total with a
      `set_quantity` on as_of (the new lots explain it). A zero row Purser
      never saw is skipped.
    - *Freshness.* `captured_at`/`as_of` (capture freshness: `list_lots`
      `capture`, `GET /positions/{id}/lots` `summary.capture`,
      `GET /accounts/{id}/captures`) are reported apart from `price_as_of`
      (quote freshness).
  - *Corrections* (audited, under the account lock). A lot an event opened
    goes with that event's reversal, refused while a disposal still draws on
    it (reverse that first); the reversal voids the lot (`lot.void`, status
    `reversed`), so its reference and (date, plan, ordinal) are free for the
    corrected event recorded next. An adopted lot is voided (`void_lot`,
    `POST /lots/{id}/void`, audited `lot.void`), refused while a live
    disposal draws on it or a vest is linked to it; then a new capture (a
    new captured_at) records the right lot. A basis is corrected in place
    (`correct_lot_basis`, `PATCH /lots/{id}`, audited `lot.basis`) only while
    no live disposition drew on the lot. Dispositions and captures are never
    edited.
  - *Awards.* `awards` (grant reference, symbol, grant date, granted and
    cancelled units, the broker's reported vested count and its date) and
    `award_vests` (dated units, `scheduled` / `vested` / `forfeited`).
    Nothing that values holdings, balances or net worth reads them: units are
    not owned until they vest.
    - *Entitlement* (`core.awards.entitlement`, the one calculation the
      planner, every mutator and every summary use). Vested = the broker's
      reported vested count (the baseline, kept when a later capture omits
      it) — which includes every vest Purser recorded on or before its date —
      plus the vests Purser recorded after it; with no baseline, the
      recorded vests. Cancelled = the larger of the broker's cancelled count
      and the units of the vests marked forfeited: both describe units that
      will never vest, so a forfeiture the broker also reports as cancelled
      is counted once, and one it has not reported yet still counts.
      Remaining (unvested) = granted − cancelled − vested,
      unknown when there is no baseline and the recorded vests, schedule and
      cancellations do not account for every unit (then the scheduled units
      are reported, marked not known). Scheduled = units on dated vests to
      come; unscheduled = remaining − scheduled (units with no date yet),
      never inferred from a complete schedule. Every path that changes an
      award — a capture, `record_vest` (on a scheduled row or a new one),
      reinstating a vest, correcting granted or cancelled units — is refused
      when vested + scheduled + cancelled would exceed the grant.
    - `list_awards`, `GET /accounts/{id}/awards` and the `unvested` block of
      `list_holdings` report unvested, scheduled and unscheduled units and
      whether they are known, valued at the latest close for information
      only. `list_awards` pages inside the response budget: the awards, or
      one award's vest schedule, continue through `next_cursor` (each entry
      once, the same filter on every page); the per-symbol summary rides on
      the first page, largest first, cut to half the budget
      (`unvested_truncated`); plan labels and references are shortened.
      `list_holdings` itemizes the three largest unvested symbols per
      account (`unvested_more` counts the rest). An award capture adds grants and vests,
    re-estimates a scheduled quantity and raises cancelled units; a changed
    grant size, fewer cancelled units, a listed vest Purser has vested or
    forfeited, a schedule exceeding the grant, or (complete) a scheduled
    future vest the broker no longer lists is a conflict — forfeiting is
    explicit (`update_award_vest`, `PATCH /award-vests/{id}`). A scheduled
    vest on or before as_of the broker no longer lists is counted as due and
    unrecorded.
  - *Vests* (`record_vest`, `POST /awards/{id}/vests`). Gross, withheld and
    net (net = gross − withheld) and the fair market value. Either a `vest`
    event adds the net shares and opens their lot (basis: the fair market
    value), or `lot` LINKS a lot already held (adopted from the broker's
    list): same account and symbol, acquired on the vest date, the net
    shares (an adopted lot may hold fewer, sold before its capture; an
    event-opened one exactly), the fair market value as its basis when both
    are known, linked to no other vest — no event, no shares added. A vest
    whose every unit was withheld (net 0) is recorded with no event and no
    lot, and undone like a linked one. With an unlinked live lot acquired
    that day and neither `lot` nor `force_new_lot`, the vest is refused
    (`possible_duplicate`; a reversed lot never counts). The vest row turns `vested`
    and names its lot, so its units leave the unvested total exactly when the
    lot starts counting. The same vest again with the same figures is a
    no-op (`already_recorded`); other figures are a 409 `vest_conflict`.
    Reversing the vest event hands the row back to `scheduled`; a linked
    vest goes back through `update_award_vest`.
  - *Disclosure* (decisions 91, 125). Lot and grant references are account
    identifiers: encrypted with a blind index, omitted from every agent
    answer unless the call includes `external_ids`, and omitted for
    non-admin API tokens over REST (`external_ref_withheld`); they are always
    accepted as input. Plan labels are narrative (withheld when a call
    withholds `description`); a lot's basis — its per-share figure too, which
    times the remaining shares gives it away — proceeds and gains are single
    amounts (withheld when it withholds `amount`), and so are a position
    event's price and fees (with its share count they give the trade's cash
    away; a split's cash-in-lieu sale is priced to give it exactly) and a
    vest's fair market value (times its net shares, the basis of the lot it
    opened) (#667). Share counts stay: they are not money.
    `realized_gains` is an aggregate.
  - *Reads.* `list_lots` / `GET /positions/{id}/lots` (FIFO order, paged,
    with the lot summary: shares in lots, unallocated, shares of unknown
    basis, the lots' basis, capture freshness), `GET /lots/{id}` (with every
    disposition, `live` false once reversed), `realized_gains` /
    `GET /accounts/{id}/realized-gains?year=` (by term; only dispositions
    with both basis and proceeds are summed, the rest counted).
  - *Out of scope here:* tax computation, ESPP qualifying flags, corporate
    actions other than stock splits (below), CSV lot import, forecast vest
    events.
- **Stock splits** (issue #624, decision 127). A `split` position event,
  for simple and lot-tracked positions alike, carries a ratio of whole
  numbers, `split_numerator:split_denominator` (2:1 forward, 1:10 reverse;
  1..1,000,000, never 1:1), and nothing else. Recorded through
  `service.record_split` (REST `POST /positions/{id}/events` with `kind`
  `split`, MCP `record_split(account, symbol, ratio, effective_date)`,
  the Positions tab's "Record split"; write scope), audited
  `position.record` with the ratio, `position.updated` like any event.
  - *When.* A split takes effect at the START of its effective date (the
    first day the shares trade split): `core.effective_events` orders it
    first in its day, so every other event that day is in post-split shares.
    Refused on a position that held nothing the day before, for a second
    standing split on one day, and in the future.
  - *Shares and basis.* The count becomes `core.split_quantity`: the exact
    product rounded to six places, half to even. The running basis is
    unchanged. A lot counted the day before keeps its remaining basis (so
    its basis per share is divided by the ratio), its acquisition date and
    its term; the lots split together (`core.lots.Book._walk`): their exact
    new counts floored to millionths, and the millionths left to reach
    `split_quantity` of their sum go one each to the largest remainders, so a
    fully allocated position stays fully allocated with no dust. A lot's
    stored `quantity` and `basis_per_share` stay as acquired; `remaining`,
    `available` (a backdated disposal's, undone by every later split), a
    disposal's basis (`cost_basis × q / (quantity × the ratio since)`),
    HIFO's ranking and a capture's basis comparison (`Book.per_share`) are in
    the shares of their day. Filling a lot's basis from a later capture takes
    the broker's total and derives the per-share figure as acquired. Without
    a split every one of these is computed exactly as before.
  - *Value.* Provider closes are stored unadjusted (Tiingo's `close`,
    decision 89), so a close dated on or after the split is in post-split
    shares. A close dated before a split that has taken effect by the day
    valued is divided by its ratio (`core.adjusted_close`: in the projection
    and in position states), so value is continuous across the effective
    date in the full and the bounded projection (#404); the row shows the
    adjusted close with its own date. A feed account's rows are the feed's
    (no split events), and award units are not position shares: neither is
    adjusted.
  - *Cash in lieu.* `cash_in_lieu` (cents, above 0): the broker paid cash
    for the fractional share. The fraction — the post-split count less its
    whole number — leaves in a `sell` recorded right after the split, priced
    so its net proceeds are exactly that cash, with `in_lieu_of` naming the
    split: decision 103's cash (the probe, `transaction_id`, `settle_on`,
    `force_cash`, in transit, a later feed copy) and decision 107's lots
    (an allocation on a lot-tracked position, the realized gain) apply
    unchanged. Refused when the split leaves a whole number.
  - *Corrections.* Reversing the split reverses its cash-in-lieu sale
    first (its cash undone through the reversal pair), so the shares, the
    lots and the cash are restored exactly; that sale is never reversed
    alone (422 naming the split). A split corrected with `replaces` takes
    the reversed split's place, as any event (decision 93).
- **Feed funds valued at 0** (issue #392, decision 92). A plan's feed can
  report a held fund at market value 0: a plan-only fund (a collective trust,
  say) that no market-data provider prices. The readers value such a FEED
  row — `quantity > 0`, `market_value` 0 or NULL (the importer stores a
  numeric 0 or a missing value as NULL) — as `quantity × close`, the stored
  close (`security_prices`, manual or a provider) in effect on the row's own
  `as_of`, by decision 89's rule (newest date first, manual over a provider
  on the same date), quantized like every market value. The row's symbol is
  matched as `record_price` stores one (stripped, upper case); a feed symbol
  that can never be a ticker (a description) is `unpriceable` — reported so
  in `list_holdings`, `GET /holdings`, `holding.unpriced` and `whats_new`,
  never with advice to record a price. Feed-implied closes do not apply
  (such a row implies none), every close is range-checked where it is valued
  (`PriceBook`), and a value that does not fit an amount keeps its close
  with no value (`value_out_of_range`). The rule lives in two places, changed
  together and pinned by parity tests: Python, `core.feed_value` through
  `holdings.overlay.Valuer` (the one helper behind `as_held` and
  `overlay_totals`), and SQL, `holdings.overlay.FEED_VALUE_SQL` (folded into
  `holdings_addends`' aggregate, so a day costs one statement) and the
  migration-0039 view. It is a
  read-side overlay, like feed-implied prices: the stored row is never
  rewritten, and a non-zero feed value is never overridden. Every reader of
  a feed row's value applies it: `networth.latest_holdings` (and through it
  `list_holdings` and `GET /holdings`, where an overlaid row carries `price`,
  `price_as_of`, `price_source` and turns stale after `price_stale_days`),
  `holdings_addends` (the account surfaces, `net_worth_at`, the
  `net_worth_daily` materialization, attribution), the account balance
  series and `readmodel.v1_holdings_latest` (migration 0039, the same
  overlay in SQL, half-to-even rounding, so Grafana agrees). The other
  readers of `market_value` stay as they are: feed-implied prices read
  non-zero feed rows only, and the importer, the projection and the
  delete-account CLI never value a row. A zero-valued feed row with no
  stored close is unpriced: no value (`market_value` null, `no_price` in
  `list_holdings`), never a silent 0; the daily price job emits
  `holding.unpriced` (through `events.emit_once`, as `price.stale` and
  `price.fetch_failed` are) once per account and symbol when it turns unpriced
  (dedup key: account, symbol and the newest stored close on or before the
  row, `none` without one, so the line re-arms once the position was
  priced; `events.emit_once` serializes overlapping runs on an advisory
  lock, #405), and `whats_new` lists it (`unpriced_holdings`). An agent
  records the fund's unit price from the plan's site with
  `record_price(symbol, date, close)`; weekly is enough, the newest close
  carries forward. `record_price` marks net worth dirty from its date when a
  zero-valued feed row of the symbol is dated then or later (counted in its
  audit row and answer as `feed_accounts_revalued`), so `net_worth_daily`
  heals through the watermark; a provider close the daily job stores does
  the same (one statement for every symbol that got closes,
  `overlay.first_revalued`). With a provider configured, the daily job asks it for
  these tickers too, the close in effect on each zero-valued row's date; a
  ticker it does not know is quiet (`not_covered`), never a failure
  (decision 137, #680). An overlaid fund's close turns stale like a
  manual position's (`prices.watched_books`: `price.stale`,
  `/prices/status`, `whats_new`), judged on the stored closes the overlay
  reads. No provider fetch is made for these symbols, and the importer is
  unchanged.
- **Hand-valued assets are ledgers** (issue #566, decision 113). A
  `property` account (a house, a car, land: the UI says "Asset") is valued by
  its postings, like a checking account. A change in its value is an entry: a
  posted two-leg transaction between the asset and the system virtual account
  `equity.revaluation` (type `equity`, never a category, so path reports,
  spending and income never see it), through one service,
  `assets.record_value_change` (REST `POST /accounts/{id}/value-changes`, MCP
  `record_value_change`, write scope). Inputs: `as_of` (today or earlier in
  the ledger day), a signed nonzero `amount` fitting NUMERIC(20,4), an
  optional `note` (the entry's encrypted description) and an optional
  `reference`: a reference already used on the account posts nothing and
  answers with the first change (`created: false`, REST 200), so a retried
  call never posts twice. Refused on any other type (naming where that
  account's balance comes from), on a closed account and in the future. It
  locks the account row first (reconciliation's lock order), audits
  `asset.value_change` and emits `asset.value_changed`. "Worth X on D" is
  reconciliation (§3.7), which posts the difference the same way, so a target
  is a calculator over the same entries, not a second model. Such rows carry
  a system leg, so the matcher, transfer pool, rules and detection leave them
  alone (the decision-103 machinery: `has_system_leg`), the register marks
  them `value_change` (not `securities_trade`), they never need review
  (decision 141), and `update_transaction` refuses them: a wrong change is
  undone by `assets.reverse_value_change` (REST
  `POST /value-changes/{transaction_id}/reverse`, MCP `reverse_value_change`)
  through the reversal pair with a zero replacement, as trade cash is undone
  — a change a reconcile posted included, whose claim then reads out of
  balance like after any backdated change. A feed-mapped asset's reported
  balance, when it differs from the asset's pending-inclusive balance on the
  fetch's ledger day, becomes a value change for the difference (origin
  `import`, note "Balance the bank reported"); the drift check still excludes
  the type. Migration 0054 turned every property account's stored valuations
  into entries (the newest-recorded row per date; a closed account's from its
  close date on skipped and its entries taken back out on the close date) and
  re-derived running balances; the valuation rows stay, unread. Loans:
  liability account, SimpleFIN-synced or manual valuations.
- **Asset kinds, money put in and equity** (issue #567, decision 114). Each
  asset has an `asset_details` row: `kind` (house, land, car, boat, rv,
  jewelry, art, equipment, other — a label and an icon, never behaviour),
  `acquired_on` and an encrypted `description`, set at creation
  (`POST /accounts` `asset_kind`/`acquired_on`/`asset_description`, refused
  on other types) and by `PATCH /accounts/{id}` or MCP
  `update_account(asset_kind)`, audited `asset.update`; `AccountOut.asset`
  carries them. A value change takes `kind`: `revaluation` (default, against
  `equity.revaluation`) or `capital` — money put in that no tracked account
  paid (the purchase before the user's history, an improvement paid in cash),
  against the system account `equity.capital`, so it never reads as a gain;
  money a tracked account paid is a transfer to the asset. The register marks
  those rows `money_put_in`. A loan's `secured_by_id` names the property
  account that secures it (`PATCH /accounts/{id}`, MCP `update_account
  (secured_by)`, audited `account.secure`; loans only, pointing at a property
  account); the asset then reports `equity` = its reported balance plus the
  reported balances of the open loans it secures (ledger sign) and
  `secured_loan_ids` on the account surfaces with balances, and MCP
  `list_accounts` shows `asset_kind`, `equity`, `secured_loans`,
  `secured_by`. The admin UI calls the type "Asset", lets a person add one
  (the purchase price becomes money put in on the purchase date), record a
  value or a change, edit its details, link loans and undo an entry, and
  shows an icon for every account type and asset kind (lucide-react,
  decorative beside text).
- **Stale values** (issue #568, decision 115). `asset_details.revalue_after_days`
  (1..3650, NULL = never; POST/PATCH `/accounts`, MCP
  `update_account(revalue_after_days)`, 0 clears). An asset's value was last
  stated on `assets.last_valued`: the later of its newest live, nonzero,
  posted value entry (a leg on `equity.revaluation` or `equity.capital`,
  chain heads only, so a reversed entry does not count) and its newest
  reconciliation's `as_of` (a clean reconcile posts nothing but still states
  the value). An open asset with a limit is stale when that date is more than
  the limit ago, or there is none. `AccountOut.asset` carries
  `revalue_after_days`, `last_valued` and `stale`; MCP `list_accounts` adds
  `value_stale` and `last_valued` to a stale asset only. The daily job
  `assets.stale_check` (07:20 UTC, after the shortfall scan, before net-worth
  materialization) emits `asset.stale` through `events.emit_once` keyed
  `{account}:{last_valued}`, so a value that stays stale alerts once and a
  refreshed one that goes stale again alerts again; `whats_new.stale_assets`
  reads the stale set live on every call (capped at 10), like the feed
  block.
- **Sale or disposal; money put in and gain** (issue #569, decision 116). An
  asset reports `gain` (the live sum of its postings in rows with a leg on
  `equity.revaluation`) and `money_put_in` (its value less that: the purchase
  and every transfer in or out, proceeds included) on `AccountOut.asset` and
  MCP `list_accounts`; ledger sums, no tax computation (§13). `assets.dispose`
  (REST `POST /accounts/{id}/dispose`, MCP `dispose_asset`, write scope,
  `dry_run`): the sale's money is recorded first, as transfers out of the
  asset dated on or before `as_of`; dispose refuses an `as_of` before the
  asset's latest entry, then closes the account with `on=as_of`. Closing a
  property account (dispose or the ordinary close, which dates it today)
  posts its leftover balance as a value change against `equity.revaluation`
  — a gain or loss at sale, the whole value for a write-off — instead of an
  adjustment category, so the asset leaves net worth on the sale date and
  nothing reads as spending. Audited `asset.dispose` beside the close's own
  rows.
- **The newest valuation is the latest date, then the latest recorded**
  (#565): readers order `(as_of, created_at, id)` newest first through one
  helper, `networth.VALUATION_NEWEST_FIRST` (the balance-series SQL spells
  the same order), so a loan whose feed balance changes twice in one day, or
  a figure re-recorded for a date, answers with the later one. The feed's
  unchanged-balance check reads the same order.
- **Only loan accounts take valuations** (decision 81; property left the set
  in decision 113): `networth.VALUATION_TYPES` is the one set every reader
  below filters on and the feed's balance valuation uses, and an account's
  type never changes, so `networth.record_valuation` refuses every other real
  type (422 over REST, a tool error over MCP) before the sign rule, naming
  where that account's balance comes from instead: its transactions, plus its
  latest holdings snapshot for brokerage; for a property account its value
  ledger (`record_value_change`, `reconcile_account`). Valuation rows already stored on another
  type stay where they are and are never read.
- **Valuations are stored in ledger sign** (decision 71): a loan negative
  while money is owed — the sign SimpleFIN reports (§7.3) and
  every reader below assumes. A manual valuation
  (`POST /accounts/{id}/valuations` or MCP `record_valuation`, decision 73,
  both through `networth.record_valuation`, the one write path) takes
  `convention`:
  `ledger` (default) is the value as stored, and a positive value on a
  liability is a 422 naming both corrections rather than an asset;
  `statement` is the figure as printed (a liability positive when owed),
  converted by reconciliation's own `to_ledger_sign` (§3.7). The response,
  the audit row and the `valuation.recorded` event carry the stored figure.
- **Account surfaces honor the valuation model** (decision 42): the accounts
  API/MCP listing, single-account GET, and `/balance` report an OPEN
  loan account's latest valuation as its balance
  (`balance_method="valuation"`, `balance_as_of` = valuation date), falling
  back to postings when no valuation exists; `postings_balance` rides
  alongside for flows that operate on postings (close). The overlay is
  presentation-only: `ledger.account_balances()` and the running-balance
  store stay postings-sums (parity probe and `close_account` depend on it),
  and the register's per-row Balance column stays postings history.
- **…and the holdings model** (decision 50; feed or manual snapshots alike,
  decision 88): the same surfaces add an OPEN
  brokerage account's latest holdings market value ≤ as_of *on top of* its
  postings basis (`balance_method="postings+holdings"`, `balance_as_of` =
  snapshot date), so brokerage cash and securities are reported together as
  net worth already did. A valuation REPLACES the basis; a market value ADDS
  to it — one rule, `networth._apply_overlays`, shared by every surface.
  Two bases exist and differ deliberately: `networth.reported_balances`
  overlays the LIVE postings sum (`ledger.account_balances()`, every
  pending/posted row regardless of date) and backs the listings, the register
  headline and the forecast's opening balance; `networth.account_balance_at`
  overlays the STORED running balance at a date (§3.5) and backs
  `/accounts/{id}/balance` and MCP `account_balance`. The forecast keeps the
  live basis on purpose: a future-dated *pending* row is not an `expected`
  row, so the projection's event loop never sees it, and dropping it from the
  opening balance too would erase it from the forecast entirely.
- Net worth at time T = Σ postings ≤ T (real accounts) + latest holdings
  snapshot ≤ T (market value) + latest valuation ≤ T (loans). Materialized into
  `net_worth_daily` (Grafana's flagship source; keeps the MCP tool fast) —
  **watermark-driven** (decision 38, §3.5): every balance-affecting write
  LEAST-updates `networth_dirty_from`; `consume_watermark` re-materializes
  cursor→today (nightly job, post-import/sync/backfill/valuation/close
  kicks), and stored rows at/after a set cursor are never served (the
  series readers fall back to live compute). A backdated import therefore
  self-heals the whole affected range with no manual re-materialization.
  Every reader computes a range set-based (`networth.net_worth_on`, #610):
  three statements read the posting sums by (account, date), the valuations
  and the snapshot-set totals (`_set_market_value`, the aggregate
  `holdings_addends` uses) for every account and every requested day, and
  the days are walked in order in Python — never a query per account per
  day, so re-materializing years of imported history costs a few dozen
  statements. `net_worth_at` is its single-day form.
  A **closed** account contributes nothing from its close date onward (its
  postings were zeroed at close; valuation/holdings branches are skipped past
  that date), while T *before* the close date stays exactly as it was (§3.4).

## 9. Security model

First-admin bootstrap is serialized by a PostgreSQL transaction advisory lock
(namespace 1347773011, key 1) before checking whether users exist. This prevents
concurrent unauthenticated setup requests from creating multiple administrators;
operators must still complete setup before exposing a fresh instance (#429).

- **Scopes:** `read` · `write` · `admin`. Recommended agent default:
  `read` + `write` (#436, decision 90). `write` is every write — what
  `commit` granted before; `propose` and `commit` are retired, and migration
  0037 converted every token holding either to `write`, one
  `token.scopes_migrate` audit row each. Minting a token with a retired
  scope is refused with a message naming `write`. Proposing is not a scope:
  the agent chooses it per call (`activate` false on `propose_rule` /
  `propose_memory`, `propose=true` on `create_schedule`, or the suggestions
  inbox), and the safety net for direct writes is undo — immutable posted
  rows corrected by reversal pairs (§4) and the attributed audit below.
  `read:redacted` is retired too (#437, decision 91): migration 0038
  converted it to `read`, because its only effect — external account
  identifiers omitted — is now the default for every API token.
- **Agent-requested privacy** (#613, decision 125; first built as minimal
  disclosure, #437, decision 91). An agent that reads data into its
  conversation may send it to its model provider, so an agent can ask, per
  call, for less. There is no user setting and no approval step: nothing is
  withheld unless the call asks, the agent decides, and the tool guidance
  (MCP `instructions`, `describe()`'s conventions, the tool descriptions,
  `GET /llms.txt`, the skill) teaches it to withhold what a question does not
  need. Most financial questions need some detail, which is why a default
  that withheld everything (decision 91's two settings) was retired: agents
  overrode it on nearly every call, and its "by default" read as a guarantee
  it never was. It is a privacy aid, not an access control; scopes are.
  - **`withhold`** (`payee` · `description` · `amount`) on every MCP tool and
    every REST read route that emits one of them. `payee`: each payee is
    returned as a stable reference (`py_...`, §3.1 `encryption_keys`) in
    place of its name. `description`: descriptions, posting memos, schedule
    and suggestion-draft names and rules' match text are omitted. Accounts
    and categories stay (they carry most of the value, and the user controls
    their names). `amount`: single-transaction values are omitted — row and
    posting amounts, the register `balance` column (it gives each row's
    amount away by subtraction), forecast-event and schedule(-instance)
    amounts, a match's variance, rules' amount bounds. **Aggregates stay
    exact** (`spending_summary` totals, `account_balance`, `net_worth`,
    `balance_history` series and extremes, the forecast's start/end/low
    balances): a total *is* the answer, so calling one is the disclosure
    choice. Amounts are exact or omitted, never rounded or noised. An unknown
    field is refused.
  - External account identifiers are a separate, security default: omitted
    for every agent unless an MCP call passes `include: ["external_ids"]`
    (`include` takes nothing else, and only the tools that emit external
    identifiers take it: there `payee`/`description`/`amount` are refused
    with an error that names `withhold`; elsewhere `include` is an unknown
    argument); REST omits them for every
    non-session token without `admin` (feed configuration needs them).
  - **The purser:// series** follow the surrounding call's choice when read
    through `read_series` (which takes `withhold` and `include`); a direct
    resource read withholds only external identifiers. The forecast's daily
    series drops event labels and amounts (each day's projected balance
    stays); the per-transaction balance history, whose deltas are the
    amounts, collapses to end-of-day balances when amounts are withheld —
    as `GET /accounts/{id}/balance/series?withhold=amount` does.
  - Every omitted field is **named** — `withheld: [...]` on the response (on
    each item of a bare-list result) — never silently null (#176 Q1). Only
    fields this response actually lost are named.
  - **By reference.** A payee reference is accepted wherever an argument
    names a payee (`payee`, `payee_name`, `payees`) and resolved server-side
    — MCP arguments in `audited_tool`, REST query strings and JSON bodies in
    `DisclosureMiddleware` (which skips `/mcp`); a reference inside free text
    (`description`, `memo`, `note`, `text`, `name`, `match_text`) is refused
    (422 on REST), so it can never become a real name. A plain name the user
    typed is still a valid filter.
  - **`present(transaction_ids, note?)`** (MCP) and `POST
    /transactions/present` (read scope, audited as a read) return a stateless
    `PURSER_PUBLIC_URL/selection?id=…&note=…` link (ids and note only, up to
    50 rows, ~2 KB; `purser/selection.py`) that the SPA renders in full detail
    from `GET /transactions/selection`, a session-only route — an API token
    gets 403, because the point is that the values reach the user without
    passing through the model.
  - **Enforcement.** One engine (`purser/privacy.py`) serves both surfaces.
    MCP: `audited_tool` takes a required `emits` declaration
    (`privacy.Emits`; `privacy.NOTHING` for none) — the same no-default-open
    structure as `scope` — and adds `withhold`/`include` to a tool's
    signature from it. REST: every read route declares
    `dependencies=[disclose(Emits(...))]` (`purser/api/disclosure.py`), which
    adds the `withhold` query parameter when there is something to withhold;
    `tests/test_privacy_rest.py` fails for a read route without a
    declaration (admin, sign-in and instance routes are exempt). It walks the
    routes the way FastAPI's own OpenAPI generation does (an included router
    is one wrapper entry in `app.routes`) and fails when the walk misses a
    GET the schema documents: until #648 it saw only the exempt top-level
    routes and checked nothing. The scrub is
    central and runs after the answer is built: MCP before
    `_ensure_text_block` serializes `structuredContent` into text, so no tier
    leaks; REST on the serialized JSON body in `DisclosureMiddleware`, inside
    `AuditMiddleware`, so the audit inventories what actually left. (1)
    Declared key paths are dropped (running balances are dropped with
    amounts but never used to scrub other strings: they are aggregates), and
    the dropped values remembered. (2) Every string is then scrubbed by
    value, case-insensitively with word boundaries: payee names become
    references; narrative — schedule names, open suggestions' draft names
    and labels, live expected/pending rows' descriptions (forecast and bill
    labels), rule text, and the descriptions dropped in (1) — and the
    withheld amounts (dropped in (1), plus bill, suggestion and rule
    amounts) become `[withheld]`. A string that is itself a plain number is
    never value-scrubbed, so an aggregate that happens to equal one item
    stays exact; static guidance (`describe`'s conventions) is never
    scrubbed. Error messages of a call that withholds get the full value
    scrub, plus every amount-shaped number when amounts are withheld; an
    output-contract failure names the path, never the values. The names
    dictionary is rebuilt only when a fingerprint moves: per table
    (payees, schedules, rules, suggestions, live expected/pending rows) the
    row count and the sum of a 64-bit hash of each row's id and `xmin`,
    which moves on every committed change whatever order concurrent writers
    commit in (the newest `xmin` alone missed an older writer committing
    last, #648). Canary tests (`tests/test_privacy.py` for
    MCP, `tests/test_privacy_rest.py` for REST) seed distinctive values, call
    every emitting tool and every declared REST read route withholding all
    three fields, and assert none appears in any tier or error; the
    registry's `EMITS` map makes an emitting tool the test does not call a
    failure, and the REST canary covers every withholdable route. A canary
    proves only what its seed exercises: an undeclared path is caught once
    seeded data reaches it, which is why the REST seed carries
    evidence-bearing suggestions (a detected schedule and match cards) and
    their events (#648), and a hand-tracked position with a buy, a vest, a
    sale and a split paid partly in cash, its lots and the award (#667); a
    withholdable route that answers empty fails the REST canary unless it is
    listed as unseeded. A structural test fails a declared path that names
    a field the route's response schema lacks, since such a path drops
    nothing while the response still says `withheld` (#667).
  - **Audit.** Every MCP tool call, MCP resource read and REST integration
    read records `detail.privacy` = `{requested, withheld, identifiable}`
    (`privacy.audit_record`): the fields the call asked to withhold, the
    fields the answer left out, and the payee/description/amount fields it
    returned with real values (from the sharing inventory's field names,
    prefixed names such as `expected_payee` included, plus the declared
    paths). `requested` and `identifiable` are also plain columns
    (`audit_log.privacy_requested`, `identifiable`, migration 0060), so the
    Data shared view filters on "privacy used" and "identifiable"
    (`/audit/activity?privacy=requested|identifiable`,
    `/audit?privacy_requested=true|identifiable=true`) and the CSV export
    carries both. `audit_log.disclosed` keeps recording the `include` fields
    (external identifiers) an MCP call asked for and received.
  - Scope: the MCP surface and the REST read routes. Write responses echo
    what was written and are not scrubbed. Purser's own pages show the
    signed-in person full detail (the SPA never passes `withhold`). Known side
    channels, accepted: counts (`q` matches — finer with the field scopes
    of decision 135: an agent withholding descriptions can still probe
    `memo:` or `payee:` by counts — and `preview_rule`), per-group
    totals of a single row, a forecast's `omitted.net` when one event is left
    out, and balances by subtraction in the aggregate series.
- **Memories** (0.14.x, decision 48; #437). Reads need `read`, writes
  `write`, like every surface. A call that withholds payees gets payee names
  inside a memory's text as references. `propose_memory` stays a
  draft unless the user asked the agent to remember something (#436).
- **MCP tools declare their scope and what they emit** (0.14.0, issue #188;
  #437). `audited_tool` takes a required `scope`, enforced before the tool
  body runs, and a required `emits` (above), so a tool that omits either
  does not register at all. Scope enforcement being structural rather than a
  convention repeated in each tool closure is guardrail 4 applied to the MCP
  surface.
- **Ask me before** (#722, decision 151). One admin setting, `ask_before`
  (`never` default · `when_supported` · `always`; an `app_settings` key with no
  `PURSER_*` default, Settings -> Agents & API, `PUT /config`, audited as
  `config.update`), decides whether Purser asks the person, through MCP form
  elicitation, before a consequential write. The writes that ask are declared
  on their registration, `audited_tool(ask=asking.Ask(...))` (the
  `_registry.ASKS` table): `dispose_asset`; `reconcile_account` when it would
  post an adjustment on a date not yet reconciled; `set_starting_balance`
  when it would set or remove one; `save_budget` when `activate` replaces the
  active budget. Purser builds the question from the call in the admin UI's
  words, from a dry run in a session that is always rolled back; a dry-run
  call never asks. `purser/mcp/asking.py` runs before the tool body: accept
  proceeds; decline or cancel returns `{"declined": true, "answer", "message"}`
  and the body never runs, so nothing is written. With the setting not
  `never`, an `account` argument that is neither an id nor an existing path
  but names 2 to 20 open real accounts (by name or last path label,
  case-insensitive) is put to the person as a choice; otherwise
  `resolve_account`'s "not found" error stands. The client can ask when it
  declares form elicitation and the connection carries the question: always
  on 2026-07-28 (an `input_required` result; the client retries the same
  call, so the gate runs on every round), only with a back-channel on the
  handshake era, which Purser's stateless endpoint lacks. A confirmation's
  input-request key is a digest of the question text, so an answer counts
  only for the question as the retry rebuilds it (a moved figure is asked
  again); a choice of account made on an earlier round rides `requestState`
  (sealed by FastMCP, AES-256-GCM, under keys derived with HKDF and the
  label `purser/mcp-request-state/v1` from each `PURSER_ENCRYPTION_KEY` entry,
  the first sealing and every one unsealing, so a retry survives a restart,
  another serve process and a key rotation; bound to the tool and calling token, and
  honoured only while it is one of the reference's matches). When the client
  cannot ask, `when_supported` proceeds as before and `always` refuses with a
  message naming where the person can do it. Each call row records
  `detail.ask` = `{setting, questions: [{kind: confirm|account, outcome:
  asked|accepted|declined|cancelled|unsupported, question, reported_by?}]}`,
  where an answer (`accepted`, `declined`, `cancelled`) carries
  `reported_by: "client"`; with `never` nothing is added. A server cannot know
  whether anyone is present: an unattended runtime should not declare
  elicitation. **Not a security boundary** (#740): the answer is whatever the
  MCP client reports, and on 2026-07-28 a confirmation's key is computable
  from the question, so a script holding the token or a compromised agent
  runtime can answer yes itself; the same writes are open to a `write` token
  over REST without asking. The setting's own text in the admin UI, the
  how-to and the configuration reference say so; scope, attribution and
  reversal remain what protects the ledger.
- Structural guarantee: token minting is admin-only (`POST /tokens` requires
  the `admin` scope, decision 52) — an agent can never create tokens, so it
  can never grant itself more access or clone its own. Agents receive
  their tokens from the admin UI or the wizard's connect-agent step.
- **Who sees and revokes a token** (issue #355, decision 75). Any token may
  revoke itself. A `session` token (a person's sign-in) lists and revokes
  every token of its own user, so the Tokens page works for every user,
  non-admin members included. An `admin`-scoped token revokes any token and,
  like a session, lists its own user's. Any other token — an agent's — sees
  only itself in `GET /tokens` and can revoke only itself; every other id gets
  the same `404 token not found` as an unknown id, so a refusal reveals
  nothing. The rule lives in `admin/service.may_manage_token` /
  `manages_user_tokens`; `POST /auth/logout` revokes only the calling token.
  Every agent token is minted under the admin's own user, which is why a plain
  same-user check is not enough: it let one leaked read-only token sign the
  admin out and revoke every sibling agent.
- Every mutation is audit-logged with actor token, action, entity,
  before/after. Browser sessions resolve to token identities too — one audit
  mechanism.
- **Where MCP event webhooks may go** (#721, decision 150). Purser makes
  outbound requests to agent-supplied URLs only for MCP Events webhooks, and
  only to `https` URLs whose origin (scheme, host, port; compared exactly) an
  admin listed in `PURSER_EVENT_CALLBACK_ORIGINS` (env and runtime setting,
  **Settings -> Agents & API**). Empty by default: webhook delivery is off
  until an origin is named; poll needs nothing. The allowlist is the
  destination check, instead of the specification's "globally routable
  addresses only": the person's own agent gateway usually sits on a private
  address on the home network, and an admin-named origin is what the
  specification's allowlist path permits. The check runs at subscribe time
  and again before every delivery (an origin taken off the list ends its
  subscriptions); redirects are never followed; the verification handshake
  still proves intent per (token, URL). The check covers the whole origin: a
  `read` token can have the signed challenge POSTed to any path and query on
  it, and the error category it gets back can tell paths apart, so the
  configuration reference and the how-to tell admins to list only an origin
  that does nothing but receive events (#740). Handshakes are limited per
  token (5 a minute, one in flight, failed ones counted; over the limit
  `ResourceExhausted` and no request) and run on a capacity limiter of their
  own (4 threads), never on the worker threads REST routes and MCP tools
  share (decision 150). Each subscription belongs to the
  token that created it, needs `read`, is re-checked before each delivery
  with the liveness rule `authenticate_token` applies (absolute expiry, and a
  session's inactivity window: `admin.service.token_is_live`), and ends (with
  a signed `terminated` notice) when that token is revoked, expires or idles
  out. Callback URLs, arguments and secrets are encrypted at rest (and
  re-encrypted by `purser admin rotate-key`); `last_error` holds a category,
  never an endpoint's response. Each callback request has a 10-second overall
  deadline and reads at most 64 KiB back, and agents' deliveries run in their
  own bounded pass after the admin webhooks (§10, decision 150), taken in turn
  per token and then per subscription, so a slow or hostile endpoint can
  neither hold a worker, delay the admin webhooks, nor hold up another
  agent's deliveries by more than a turn.
- **Where Purser is reached from** (#581, decision 117). Supported: the
  machine it runs on (`http://localhost:8000`, the Compose default, published
  on `127.0.0.1` only) and other machines on the home network over plain HTTP
  (`PURSER_BIND_ADDRESS=0.0.0.0` with `PURSER_PUBLIC_URL` set to the host's
  address; both are needed). Purser terminates no TLS and manages no
  certificates. Beyond the home network, an operator puts their own HTTPS
  reverse proxy in front; that setup is theirs and is not tested. The MCP
  endpoint's Host/Origin guard (FastMCP's DNS-rebinding protection) admits the
  host in `PURSER_PUBLIC_URL`, the exact names in `PURSER_ALLOWED_HOSTS` (the
  machine's address, name and `<name>.local` on a home network; decision 132)
  and the loopback names; any other Host gets `421`, and
  `purser/mcp/mount.py` replaces the guard's bare body with the address that
  works and how to allow another name. Bearer authentication runs first, so
  only a token holder is told the instance's addresses. `PURSER_PUBLIC_URL`
  stays the one address Purser gives out (links, the OIDC callback); the
  cross-site check treats the allowed names as Purser's own origin too.
  **Settings -> Agents & API shows how Purser is reached** (#632):
  `GET /config/network` (admin) and `reach` in MCP `describe` report
  `this_machine` (port published on loopback), `home_network` (any other
  address), `reverse_proxy` (an `https://` public URL: Purser terminates no
  TLS, so something in front does) or `unknown`. The app cannot see the
  host's port mapping from inside its container, so the deployment reports it:
  Compose passes `PURSER_BIND_ADDRESS` (same default as its `ports:` line);
  the Helm chart's ingress yields the https public URL and otherwise reports
  nothing. Nothing reported reads `unknown`, never a guess. The route also
  says whether the Host the admin UI is open at is one agents can use
  (`purser.network.accepts`, the guard's own comparison), which drives the
  page's mismatch hint. A newly
  minted token is shown once together with connection steps for each
  supported client (`frontend/src/pages/wizard/ClientInstructions.tsx`), so
  the person can carry it from Purser's page to the client's configuration.
  Pasting it to the agent is an equal choice (decision 122): the page and the
  setup guide say what each means and steer to neither.
- **Sharing evidence** (#525, migration 0049). REST integration responses,
  MCP tools and direct financial resource reads record a value-free inventory
  of the final response after privacy filtering, with its privacy record
  (requested / withheld / identifiable, #613). Requested extra fields and
  observed returned fields are separate. Unknown shapes/free text are marked
  partial; empty results, denials, failures and legacy entries remain distinct.
  An inventory is not an exact historical value snapshot.
  `request_id` links a call to its mutation rows. A nested `read_series` resource
  read shares its tool record rather than double-counting a disclosure.
- **Capture before release.** An API-token REST response and every MCP result
  must commit its audit record before release (up to three idempotent attempts).
  REST buffers at most 16 MiB in memory; larger integration responses are
  withheld with 413 and a narrowing instruction. Capture failure returns 503
  for REST or a tool/resource error for MCP, withholding the response. A write
  may already have committed: the error explicitly requires checking its state
  before retrying. Mutations retain their atomic before/after record. Browser
  activity remains best-effort to preserve administrative recovery access.
  Completion is a separate append-only receipt: HTTP send completion for REST,
  tool/resource return to the transport for MCP. A missing/interrupted receipt
  makes a successful response's delivery uncertain; neither kind proves client
  receipt or downstream forwarding. Process-local capture failure counters and
  their observation start time are exposed only to admins; they reset on restart
  and do not claim fleet-wide or historical health.
- **Integration identity and authorization.** Each API token has an integration
  UUID (existing API tokens use their token UUID). Admin token creation can name
  `replaces_token_id` from the same owner to preserve that identity. It does not
  revoke the old token: update the client, then explicitly revoke it. New grants
  retain the issuing actor, time and scopes in encrypted metadata; calls snapshot
  the credential, owner and effective scopes at authentication. Historical grants
  remain unknown when not recorded. Shared credentials identify their shared
  integration, never an inferred downstream agent. No per-request approval gate.
- **Audit UI and APIs.** The default Data shared view shows API-token calls;
  Changes made, Access & permissions and Technical activity expose the rest.
  `/audit/activity` filters integration/account/data type/outcome/extra fields,
  time range and request ID server-side with `(at,id)` keyset pagination. A fixed
  upper time bound keeps a review window stable. `/audit/options` lists all
  integration identities, accounts, observed types, actual retention and earliest
  retained entry. `/audit/export` streams every matching page as CSV or JSON
  with formula-safe CSV cells. All three require admin scope. Old `/audit` and
  `/audit/sessions` APIs remain compatible; the UI no longer relies on inferred
  thirty-minute sessions. Evidence-dependent filters cannot match legacy rows
  lacking that evidence, which the UI explains explicitly.
- **Audit retention is finite and uniform**: `audit_retention_days` (config
  registry, default 90, floor 7) — `audit.prune_daily` (08:15 UTC) deletes
  older rows in id-batches. Consequences, owner-acknowledged: write audit is
  no longer forever; register category-provenance badges age out with their
  audit rows (same render path as never-categorized); read rows anchor dead
  login sessions for the retention window, after which `sessions.cleanup`
  hard-deletes them — self-healing, no cleanup change. The `events` table is
  unaffected and remains the durable "never unlogged" record for transfer
  automation.
- **Token kinds & session lifecycle.** `api_tokens.kind` (`session` | `api`)
  is server-controlled — only the login paths mint `session` — and origin
  attribution (HUMAN vs AGENT) plus schedule source key off it, never off the
  client-chosen token name. Sessions carry an absolute TTL
  (`PURSER_SESSION_TTL_DAYS`, default 7; single source for token expiry and
  cookie max-age) plus a sliding inactivity window
  (`PURSER_SESSION_IDLE_HOURS`, default 8), both enforced at auth time.
  `GET /tokens` returns live tokens only (`include_expired=true` reveals
  retained rows). A session cookie (HttpOnly, SameSite=Lax, Secure under an
  `https://` public URL) is ambient, so an unsafe-method request
  authenticated by it is refused (403) when the browser says another page
  sent it: `Sec-Fetch-Site` other than `same-origin`/`none`, or, without
  that header, an `Origin` that is neither the request's own nor
  `PURSER_PUBLIC_URL`'s (#429; Lax alone lets a sibling subdomain's page
  through). A bearer token, a read, or a client sending neither header is
  unaffected. Every request body is capped at `PURSER_MAX_REQUEST_BYTES`
  (32 MiB, 413 before it is read), because FastAPI reads a body before it
  resolves authentication. The hourly `sessions.cleanup` job hard-deletes dead
  sessions nothing references (their own login/logout audit bookkeeping goes
  with them) and stamps the rest expired: rows referenced by any foreign key
  to `api_tokens` (`transactions.created_by`, `matches.decided_by`,
  `app_settings.updated_by`, …; the set is read from the ORM metadata, which a
  test pins to the migrated schema, #473) or by other audit entries are
  attribution anchors and are never deleted.
- **Password sign-in is throttled** (issue #212, decision 59).
  `POST /auth/login` counts failures per email (casefolded) and per client
  address (the ASGI peer; IPv6 grouped by /64) in an in-memory
  `admin.throttle.LoginThrottle`, one per app. At `PURSER_LOGIN_MAX_FAILURES`
  (5) for an email or `PURSER_LOGIN_IP_MAX_FAILURES` (20) for an address, the
  next attempt gets `429` + `Retry-After` (whole seconds) **without the
  password being checked**, for a lockout of `PURSER_LOGIN_BACKOFF_SECONDS`
  (30) doubling per further failure up to `PURSER_LOGIN_BACKOFF_MAX_SECONDS`
  (900). A refused attempt neither counts nor extends the lockout. Attempts
  are charged on admission and refunded when the password verifies, so
  concurrent requests cannot race past a limit. Success clears the email's
  count, never the address's; a count is forgotten after
  `PURSER_LOGIN_FAILURE_RESET_SECONDS` (3600) with no failure and no lockout in
  force (measured from the lockout's end). All five are env-only; `0` turns a
  limit off. The app parses no forwarding header: uvicorn's own
  `FORWARDED_ALLOW_IPS` (default `127.0.0.1`) decides whether a proxy's
  `X-Forwarded-For` rewrites the peer, and behind a proxy it does not trust,
  every client shares the proxy's address — the per-address limit then acts
  instance-wide. Failed and throttled attempts resolve no principal, so the
  middleware writes no call row for them; the route audits them itself as an
  unattributed change row (`auth.login_failed` / `auth.login_throttled`,
  entity `user`, no entity id) carrying the email as entered and the client
  address — plus `retry_after` and `limited_by` when throttled — and never the
  password; with no actor, it groups under System.
  OIDC sign-in and Bearer tokens do not pass through the throttle.
- **Sign-in does not reveal whether an account exists** (issue #304). Every
  admitted password attempt runs exactly one argon2 verification: an unknown
  email, or an account with no password, is verified against a fixed dummy
  hash (`security.dummy_password_hash()` — the hash of a discarded random
  secret, made by the same hasher as real passwords so it carries the same
  cost parameters, and derived at app start so no attempt pays for it) and
  refused whatever that returns. Every refusal is the same
  `401 invalid email or password`, with the same `auth.login_failed` audit
  row, and the throttle above counts per email without looking the account
  up, so a `429` says nothing either. Skipping the hash for an unknown email
  would answer roughly ten times faster than a wrong password, a probe the
  throttle only slows down.
- **OIDC sign-in validates per OIDC Core 3.1.3.7** (#416, #429;
  `purser/admin/oidc.py`). Code flow with state, nonce and PKCE S256, all
  three in one HttpOnly cookie: `__Host-purser_oidc_state` (`Secure`,
  `Path=/`, no Domain) when cookies are secure, so a sibling subdomain cannot
  plant an attempt; on plain HTTP `purser_oidc_state` scoped to `/auth/oidc`.
  The callback reads only the name its own mode sets. Discovery must name the
  configured issuer (trailing slash aside) and, for an `https` issuer, `https`
  endpoints; discovery and the JWKS are fetched per sign-in (no key cache to go
  stale), with a timeout and no redirect following. The id_token (joserfc) is
  `RS256`/`ES256` only, key by `kid`; `iss`, `aud`, `sub`, `exp`, `iat`,
  `nonce` are essential; several audiences need `azp` = client id. `exp` has
  no leeway, `iat`/`nbf` tolerate 60 s of skew. Failures are fixed messages
  (400 state, 401 id_token, 403 account refused, 502 provider) and logs name
  the check, never a code or token.
- **SSO account resolution** (#211, #429 decision 95;
  `service.login_with_oidc`). An identity is (issuer, subject), the issuer
  being the validated `iss` without its trailing slash — always the
  configured provider's. In order: (1) the linked pair signs in; (2) a legacy
  link with a NULL issuer and this subject is claimed and the issuer recorded
  (`user.oidc_issuer_recorded`) — only the configured provider can have made
  it, migration 0041 having backfilled every link it could attribute;
  (3) the account whose email matches case-insensitively, only when the OP
  asserts `email_verified` (boolean `true`): unlinked → link; linked through
  another issuer → relink, the provider-migration path (`user.link_oidc` with
  `previous_issuer`); linked to another subject of this issuer, or a legacy
  link → **refused** 403 and audited `user.link_oidc_refused`, nothing changes;
  (4) otherwise provision a member only with `oidc_auto_provision`. Only an
  admin's `DELETE /users/{id}/oidc` (`user.unlink_oidc`, 409 when unlinked)
  frees a refused account; the account and password stay. Email matching is
  case-insensitive for password sign-in, linking, provisioning and the
  admin's user create (409), backed by the unique index on `lower(email)`;
  emails are stored as entered.
- **Encryption at rest is required, not optional** (#93). `PURSER_ENCRYPTION_KEY`
  (Fernet; comma-separated keys accepted, first encrypts) must be set or every
  role command fails fast pre-bind. The `encryption_canary` row binds the key to
  the database — a wrong key fails closed at startup with both fingerprints
  named. The first-run wizard reveals the key exactly once for recording (410
  after acknowledgment; ack audited).
- **Narrative / skeleton split** (#137, decision 36 — supersedes 22's
  ledger-plaintext stance). The *narrative* layer — the identifying words —
  is encrypted at rest via the `EncryptedText`/`EncryptedJSON` ORM
  TypeDecorators (transparent bind=encrypt / result=decrypt on `*_enc` BYTEA):
  `payees.name`, `transactions.description`, `postings.memo`, `schedules.name`,
  `audit_log.before_after`, `audit_log.detail`, `events.payload`,
  `memories.text` (§3.6) and the narrative fields
  on `rules` (`match_text`, `payee_name`, `note`) — joining the
  raw bank envelopes (`raw_fetches.payload_enc`), SimpleFIN access URLs, webhook
  secrets, and config secrets already encrypted. The *numeric skeleton* —
  amounts, dates, statuses, ltree paths, ids, `content_hash` — stays plaintext
  because every SQL invariant, aggregate, and readmodel view computes on it, and
  app-side Fernet cannot be decrypted in-database.
  - Equality and dedup survive ciphertext through three plaintext skeleton
    columns and a keyed hash: **`payees.name_bidx`** (a blind index
    `HMAC(bidx_key, normalize_payee(name))` that replaces the old
    `normalized_name` — leaving *that* plaintext would leak what `name_enc`
    hides), **`events.dedup_key`** and **`audit_log.replacement_id`** (structural
    ids lifted out of the now-encrypted payloads so the once-only emit guards and
    the register's provenance badge still filter in SQL), and
    **`transactions.content_hash` as a keyed HMAC** (`keyed_hash(sha256_identity)`
    — a dictionary attack on a DB dump can no longer confirm a guessed
    (date, amount, description) tuple).
  - Both HMAC keys are random 32-byte **wrapped DEKs** in `encryption_keys`
    (Fernet-wrapped, loaded lazily + fail-closed), alongside a third,
    `payee_ref`, which keys the payee references agents receive instead of
    names (decision 91, migration 0038). Deriving them from the primary key
    would silently invalidate every blind index, content hash and reference on
    each rotation; wrapping them makes rotation re-encrypt ciphertext + re-wrap
    the three rows, leaving indexes, hashes and references provably
    byte-identical (`purser admin rotate-key`).
  - **Search over the narrative (#137, #141, decision 135):** substring
    search over descriptions cannot be an `ILIKE` over ciphertext. The `serve`
    process keeps a decrypted, folded copy of each transaction's searchable text
    (description, posting memos, payee name) in memory
    (`purser/search/textcache.py`), built by a background thread at startup
    and never written anywhere: nothing new is stored at rest. **The at-rest
    promise covers the database and its backups, not the running process**,
    which holds the key and already caches decrypted payee, schedule and rule
    names (decision 125's dictionary). A search scans memory for the matching
    ids and hands only those to SQL, which applies the account, category,
    status, date, payee and needs-review narrowing, the register order, the exact
    total (`count(*) OVER ()`) and the page; full rows (postings, their
    accounts, the payee) load for the page alone; `q=None` keeps the pure-SQL
    path. Status, dates, amounts and accounts are never cached, so a status
    change needs no cache work. Freshness needs no hook on a writer, so rows
    the separate `purser worker` writes are seen:
    - **new rows** by a watermark on `created_at` (indexed, 0062) that never
      passes the start of a transaction still open in the database (the
      oldest `pg_stat_activity.xact_start` of any client session, ours
      included, whether or not it has written yet). `created_at` is the
      inserting transaction's start, so a long import committing after a
      short one is still read; while its transaction is open a row stays
      after the watermark and is read again on every refresh, and a row that
      rolled back drops out. A session whose state the role may not see
      holds the watermark ten minutes behind instead;
    - **pending and expected rows** (the only rows whose text changes in
      place: posted rows are immutable by trigger, void rows are lineage) by
      a fingerprint of the row's and its postings' `xmin` and `ctid`
      (`ctid` moves on every update, even twice in one transaction); a row
      seen posted or void is frozen;
    - **payees** by id, when the table's count or newest `xmin` moves (they
      are only ever inserted);
    - **reconcile**, every ten minutes: the count and an id checksum of the
      rows before the watermark against the cache, and a rebuild on a
      mismatch (a delete, a restore that keeps old `created_at` values,
      another role's writes) or when a quarter of it is dead slots.

    The cache is keyed to the key's fingerprint and the database URL, and is
    never used across either (a rotation restarts with a cold build). Until
    it is built, and in a process that never builds one, `q` decrypts per
    row in two phases: stream the ordered narrowed set's text (only the fields
    the query's clauses read), match, load the page — correct, only slower.
    Both paths implement one reference, `core.search_query.text_matches`,
    and the grammar's structured clauses (`account:`, `category:`,
    `amount:`, `date:`, `status:`, `is:`, payee references) are SQL on the
    plaintext skeleton in both. Measured on synthetic data
    (`tests/test_search_cache.py`: 10k rows in CI, `PURSER_BENCH_LARGE=1`
    for 200k; a shared host): at 200k rows a whole-ledger search took
    2.8–4.7 s decrypting per row and 24–190 ms from the cache (2,250 to
    33,521 matches), an account-scoped one 0.6–1.4 s and 55 ms; at 10k,
    135–250 ms and 5–20 ms. The cache holds about 13 MiB per 200k rows and
    builds in about 4 s. The page query looks each matched id up by primary
    key (a `LATERAL ... LIMIT 1` over `unnest`): `id = ANY(ids)` walked the
    date index backwards and a plain join hashed the whole table, both
    100–200 ms. The register's search box is debounced 250 ms.
    **The token blind index (HMAC per word in a child table) is withdrawn**:
    it would put per-row word frequencies at rest (open to frequency analysis
    against known bank vocabularies), lose substring and phrase matching,
    and need a backfill and a hook on every writer.
  The Settings → Security page surfaces this posture read-only (issue #123): live
  canary check, key fingerprint, acknowledgment state, and the encrypted-scope
  list (now naming the narrative scopes + the keyed content hash) — with the
  explicit note that encrypting the database files themselves is a
  storage/deployment concern outside the app's ability to attest.
- **Runtime config is admin-scope, curated, and audited** (#102, #105).
  `/config` (GET/PUT/DELETE) edits the `app_settings` overrides for a fixed
  registry: sync schedule, AI provider settings, session lifetimes, Grafana
  URL, OIDC (issuer / client id / client secret), and the household time zone
  (`timezone`, decision 105: validated against Python's IANA zones and the
  database's `pg_timezone_names`, 422 otherwise). Env vars stay the
  bootstrap defaults; a DB row overrides. `ai_api_key` and
  `oidc_client_secret` are write-only — Fernet-encrypted at rest, never
  echoed by any endpoint, masked to set/unset in audit rows; an explicit null
  `ai_api_key` stores "no key" over the env (decision 133). Every change
  writes one `config.update` / `config.reset` audit entry. OIDC is safe to
  edit live: `OidcClient` is built per request and password login is
  independent, so a bad value cannot lock the admin out; an explicit null
  override on issuer/client id disables SSO even when env configures it.
  Infrastructure settings (database URL, encryption key, bind host/port,
  public URL, `log_level`) are deliberately env-only: they are deployment
  concerns, and a DB override that only takes effect at restart would be a
  trap.

## 10. MCP toolset (v1)

Read: `list_accounts` (a reconciled account carries its latest
reconciliation's live check, decision 61) · `card_statement_cycle` (a credit
card's closing day, the suggested one and its latest statements, decision 136)
· `account_balance` (point-in-time
from the stored running balances, 0.8.0) · `balance_history` (ONE account's
reported balance over time from the same store plus its overlays — adaptive
density, end-of-day extremes over every active day of the window on that
basis, movers; 0.15.0, decisions 51/63/129) · `search_transactions` (rows carry the register
`balance` under a real-account perspective, 0.15.0; `q` is the search grammar of decision
135, the same as REST `GET /transactions?q=` and the register's search box) · `spending_summary`
(server-side group-by category|payee|month; baseline mode vs the user's own
history, 0.2.0) · `net_worth` (point/series + attribution, 0.2.0) ·
`forecast_balance` (events fitted to the response budget with `omitted` /
`end_balance`, optional `materiality`, decision 77; `basis` on a supplied
amount, decision 80; `range` on an estimated event and `low.range`,
decision 85) · `read_series` (a
`purser://` series URI's body byte for byte, for clients and gateways that
forward tools but not resources; budget-exempt, decision 77) · `read_skill` (one agent skill's `SKILL.md` byte
for byte, for clients and gateways that forward tools but not the Skills
extension, decision 152) ·
`list_recurring` (subscription radar over ACTIVE
schedules with monthly-normalized totals + price-change history, 0.2.0;
`source` is provenance, never a status, and `suggestions_open` counts the
schedule suggestions awaiting a decision, #347) · `whats_new`
(cursor-chained agent digest over the events stream, 0.2.0) ·
`list_lots` (a position's lots, paged, with its lot summary and capture
freshness; decision 107) · `list_awards` (unvested units per symbol, awards,
one award's schedule; never net worth; decision 107) · `realized_gains` (by
term, decision 107) ·
`list_holdings` (each open brokerage account's newest snapshot set — the
rows' source, value, positions, `stale_price` / `no_price` counts — with the
largest positions itemized inside the budget; one named account is paged
instead — keyset paging in symbol order, `cursor` / `next_cursor` (the
last symbol listed), stable across writes between pages, every page inside
the same budget, each
row with its `cost_basis`, `totals` that account's own (a named closed
account is marked `closed`, `totals` 0.00); three tiers, so an empty answer
still carries its headline; decisions 88/89) · `list_schedules` ·
`get_transaction` (postings +
provenance) · `list_categories` · `list_unmatched` (a row with an open
proposal names its bank row, `proposed_posted_id`, decision 76, and the
proposal, `proposal_id`, decision 86) · `search_docs`
(documentation search over the bundled build-time index, 0.11.0) ·
`list_rules` / `preview_rule` (deterministic rules and a dry-run of a
predicate over history, 0.14.0; given `pair_accounts`, the projected link
count of a `transfer_link` rule with its `window_days`, decision 66;
`list_rules` shows a pair rule's `payee_scope`, decision 67, and every
rule's `applied` count, §3.1) · `review_batch` (the transactions that need
review with their reason and what it takes to fix them, decision 141) ·
`list_memories`
(recorded financial context, 0.14.x) · `list_suggestions` (the inbox: open
suggestions with headline, draft, evidence summary, confidence; 0.16.0,
decision 57; `kind` = schedule | transfer_link, decision 67 | match, decision
86 | transfer_pair, decision 102; `sort` = confidence | oldest |
difference, as REST) · `needs_attention` (the Dashboard card's picture with
a link and the allowed actions on every item; three tiers, decision 148) ·
`list_budgets` (unarchived budgets,
the active one first, with monthly-equivalent income, expense and net;
§3.8, decision 143) · `budget_status` (budget against actual for a month, a
year or a prorated range; `budget` an id or exact name, default the active
one; compact rows (category, budget, actual, left, state, the markers that
apply and `scheduled_remaining` when something is still expected) fitted to
the response budget, over and projected-over lines first, then the largest;
then, while the budget allows, over and projected-over rows gain their
pace, year to date and everything else; totals the sums of the rounded
rows, `truncated`; zero or redundant totals and empty warnings are left
out, and a budget that starts inside the view says so once
(`budget.starts_on`) instead of on every row that covers all of it since;
three tiers, the `budget` widget. Its rows are fitted to 3400 characters
(`STATUS_CHARS`, #738), not the shared 1900: a budget's table is already
the summary, and a typical twenty-line budget (about 3200) is whole in one
answer; the detail on over rows is still added within 1900, so a short
budget's answer stays inside the target) ·
`suggest_budget` (per-category history facts and `suggested`,
`lookback_months` 3..36; compact rows, spending before income, each largest
first, without a rollup whose figures equal one child's; `omitted` counts
what did not fit; the full table behind `table_uri`)
Write: `create_transaction` · `update_transaction` (atomic reversal pair when
posted; `category='[account]'` is the transfer-conversion sugar, 0.5.0) ·
`create_schedule` (active; `propose=true` lands a suggestion instead, #436; `dtstart`, `counterparty_account`, 0.16.0) · `update_schedule` /
`end_schedule` (`action` = pause | resume | end, #347; `update_schedule`
reports how many instances a rename `relabeled`, decision 79) · `skip_instance`
/ `override_instance` (per-occurrence edits, 0.16.0, decision 55) /
`reset_instance` (undo an override, write scope, decision 79) ·
`record_statement_balance` (a card statement balance on the payment due
nearest `due_date`; write scope, credit cards only, decision 80; `minimum_due`
and `close_day_hint`, decision 136) ·
`decide_suggestion` (accept | edit_then_accept
| reject | snooze, write scope, 0.16.0; a `transfer_link` accept returns a
DRAFT rule and its projected link count, decision 67; a `match` accept or
reject decides the proposal and returns `match{id,state,variance}`, decision
86; a `transfer_pair` accept merges the pair and returns
`transfer{merged_transaction_id, suggestion_id}`, its reject is "not a
transfer", decision 102; a `split` accept or `edit_then_accept` with
`lines` splits the row and returns `split{transaction_id}`, decision 118) ·
`match` (confirms an existing proposal of the same pair, decision 76;
can pair a rejected one, decision 86) / `confirm_transfer` (optional
`remainder_category`: a split loan payment, decision 62; an ordinary confirm
proposes a payee-scoped `transfer_link` suggestion and returns its id,
decision 67; it accepts the pair's `transfer_pair` card and can link a
rejected pair, decision 102) · `split_transaction` / `unsplit_transaction`
(category and `[Account]` lines with optional `backing_ids`, `dry_run`;
write scope, decision 118) · `record_value_change` / `reverse_value_change` / `dispose_asset`
(a hand-valued asset's change in value against `equity.revaluation`, or money
put in against `equity.capital` with `kind="capital"`, with an optional retry
`reference`, its reversal, and its sale or write-off; write scope,
decisions 113/114/116) ·
`reconcile_account` (statement-balance
reconciliation with dry run, write scope, decision 61; a property account's
value on a date, decision 113) · `set_starting_balance` (a bank-fed
account's starting balance from the bank's reported balance; Purser takes the
figure, date, sign and basis; `remove`, dry run; write scope, decision 123) ·
`record_valuation`
(a loan's value on a date, `convention` ledger or statement,
write scope, decisions 73/113) · `record_position` ("I hold N shares as of D" on a
manually tracked brokerage account; opens the position when needed; commit
scope, decision 88) / `record_price` (a manual close of a symbol on a date;
write scope, decision 89) / `record_sale` (a sale and its cash through the
REST `sell` path: `cash_already_recorded` refusal, `transaction_id` link,
`dry_run` that writes nothing, `force_cash` past a coincidence; write scope,
decision 103) / `reverse_position_event` (reverses an event and undoes its
cash, the REST reverse route; write scope, decision 103) / `reopen_position`
(reopens a closed position, the REST reopen; write scope, decision 103) ·
`upsert_lots` / `upsert_awards` (bulk captures of a broker's lots or awards:
dry run by default, commit with the preview's `plan_hash` as `expect_hash`,
exact retries no-ops, conflicts never applied; write scope, decision 107) /
`record_vest` (a vest as an event plus its lot, or a link to a lot already
held; idempotent; write scope) / `record_transfer_out` / `void_lot` /
`correct_lot_basis` / `update_award_vest` (write scope, decision 107);
`record_sale` takes `lots` / `lot_method` on a lot-tracked position ·
`update_account` (rename / re-describe / hide a
real account or set its floor, `min_balance`; no `path`, categories refused,
write scope, §3.4, issues #353/#466)
· `trigger_sync` ·
`propose_rule` (lands a draft rule that never executes until activated, or
an active one with `activate=true`, #436; 0.14.0; `window_days` on a
`transfer_link`, decision 66) · `accept_reconciliation_adjustment`
(idempotent, write scope, decision 141) · `propose_memory` (a draft, or
active with `activate=true` when the user asked, #436) /
`archive_memory` (0.14.x) · `save_budget` (creates when `budget` is
omitted, blank or `copy_from`, otherwise edits: rename, notes, an atomic
line batch that names a refused line, `activate` (default not active: a new
budget is a scenario; activating replaces the previous active budget, which
stays a scenario; `activate=false` never deactivates), `archive` true/false
(a restore may carry a new `name`); the answer echoes `changes` fitted to the
response budget with `changes_omitted`; no delete tool, deleting is REST
only; write scope, decision 143)
Disclosure (#437, #613, decisions 91, 125): every tool that emits a payee,
narrative or single amount takes `withhold`, one that emits external
identifiers takes `include`, and a response names what it withheld in
`withheld`. The budget tools withhold a budget's name and notes with
`description`, and with `amount` a line's own figures (its target and what
derives from it, and what its schedules still expect) and a suggestion's
scheduled and suggested amounts; actuals, history facts and totals are
aggregates and stay (the REST budget reads declare the same fields, §3.8); `present`
(`transaction_ids`, `note`) returns a link that shows the user rows in full
detail without the values passing through the model.
Needs attention (decision 148): `needs_attention(account, kind, limit)`
returns what the Dashboard's "Needs attention" card shows, assembled by
`purser/attention.py` from the reads the card makes — late bills (expected
rows past their date with no proposed match), the suggestions inbox by kind
oldest first, what schedules' rules confirmed automatically this week, and
the transactions that need review — in the card's order, with its titles,
its exact counts and its item order; nothing new is detected. Each group
names the existing call that pages the rest (`more`). Every item carries
`url`, an absolute `PURSER_PUBLIC_URL` link carrying ids only
(`/?attention=<group>&card=<id>` opens the Dashboard with the group
expanded and the card in view; `/?attention=review&account=<id>&transaction=<id>`
forwards to that register filtered to the rows that need review, because a
browser loading `/accounts/<id>` directly reaches the REST route of that
path), and `actions`: `{label, tool, arguments,
needs?}`, each a complete call of an existing tool, decided by one function
(`attention.actions_for`). Labels are a fixed set, the admin UI's button
words, and the actions sit under an `Emits.skip` path, so `withhold`
changes neither a label nor an argument. A decision no MCP tool can carry
out (undo, activating a draft rule, sending an automatic confirm back to
review, editing a draft first) is left to `url`; a suggestion kind with no
entry lists its items with headline and `url` and no actions.
`structuredContent` is fitted to 6,000 characters of compact JSON a round at
a time (every group's first item before any group's second), `truncated`
when an item `limit` would list was left out, counts always exact.
Meta: `describe` — data model, conventions, category tree, account list in one
compact call; a fresh agent session orients in one round-trip. From 0.14.x it
also carries three small keys pointing at the surfaces above: `rules`
(active/draft counts), `review` (how many transactions need review, by
reason, decision 141), and `memories` (active
count plus the pinned few, §3.6). From #723 it lists the served skills
(`skills`: name and description) and states the sync limit.

Skills (decision 152): step-by-step how-tos for whole jobs are agent
skills in `purser/skills/<name>/SKILL.md` (Agent Skills format), served
through the MCP Skills extension (`skills/list`, `skills/get`,
`resources/read` of `skill://<name>/SKILL.md`), the `read_skill` tool and
`describe`'s `skills` list (name and description only). The installable
`skills/purser/` is generated from the same files by
`scripts/export_skills.py`; what every session needs stays in the server
`instructions` and `describe`.

Every tool declares its required scope on the decorator that registers it
(§9, issue #188), together with what it emits that a call can withhold
(#437, #613).

**Titles and behaviour hints** (issue #718, decision 147). Every tool
publishes a `title` and all four MCP annotations, `readOnlyHint`,
`destructiveHint`, `idempotentHint` and `openWorldHint` (the protocol's
defaults for a missing hint are the worst case), from one table,
`purser/mcp/toolmeta.py`, keyed by tool name. `audited_tool` looks the tool
up when it registers it: a tool with no entry fails at import with a message
naming the tool, its file and the entry to add, and an entry with no tool
fails a test. `readOnlyHint` is never written: it is the tool's audit `kind`
(`read` writes nothing but its audit call row, proven per tool against a
seeded instance), and a read-only tool is published not destructive and
idempotent. A write entry states the other three: destructive when a call can
remove, void, reverse, replace or overwrite something already recorded (a
purely additive write is not); idempotent only when a repeat with the same
arguments changes nothing more beyond the audit log (a refused repeat counts;
a repeat that appends an event, refreshes a suggestion or archives another
fetch does not; proven per tool by calling it twice); open world only when
the call itself reaches a system outside Purser (the SimpleFIN fetch of
`trigger_sync` and `refetch_feed`; events reach webhooks later, through the
worker). The title is also sent as `annotations.title` for handshake-era
clients whose protocol predates the top-level field. `tools/list` is sorted
by name, so its order does not depend on the import graph (the 2026-07-28
specification asks for a deterministic order, for client and prompt caches).
`serverInfo` carries the title `Purser`, Purser's version and the app's icon
as small `data:` URIs (SVG and a 32-pixel PNG), never an external fetch.

Doc strategy: the `llms.txt` / tool guide is generated from the same source as
`describe`. OpenAPI descriptions are written for agents (when/why, not just
what). Every tool response shape gets a token-budget review; target < 500
tokens for typical answers. That figure is a target, not a ceiling: a tool
whose complete answer is a short table of computed rows may exceed it up to
a bound this section names for that tool (`budget_status`, 3400 characters;
`needs_attention`, 6,000), and still truncates honestly beyond it. The docs *site* (`docs/`, issue #156) is the
user/agent-facing layer above this: Starlight, with its own llms.txt /
llms-full.txt, per-page raw markdown (`.md.txt`), and the OpenAPI spec
published at `/openapi.json`; the MCP catalog page is generated from the live
registry by `scripts/export_mcp_catalog.py` and drift-gated in CI. In-band
doc search is `search_docs` over a checked-in build-time index
(`purser/mcp/docs_index.json`, decision 41); `PURSER_DOCS_URL` decorates
result links.

**MCP Events** (issue #721, decision 150). Besides tools, the server offers
the Events extension (`io.modelcontextprotocol/events`, SEP-3415) as a
FastMCP `ServerExtension` (`purser/mcp/events.py`): `events/list`,
`events/poll`, `events/subscribe`, `events/unsubscribe`; no push stream.
These are protocol methods an agent runtime calls, not tools, so they are not
in the toolset or the catalog. The catalog of event types
(`purser/event_catalog.py`) is one declaration per type: description, payload
JSON Schema, filters applied before delivery, the payload keys that are single
amounts, and a projection from the stored event. Payloads are triage
projections built when the event is served (ids, paths, dates, codes,
amounts), never names, descriptions or bank messages; the stored payload and
`GET /events` are unchanged. Every method needs the read scope. Poll is
stateless over an opaque `(at, id)` cursor, bounded by `maxAgeMs` and a 30-day
replay ceiling (`truncated`), and reads only behind a **barrier**: the start
of the oldest transaction still open on the database, so an event whose
transaction began earlier but commits later is never skipped. Webhook
subscriptions (`event_subscriptions`) follow the Final specification's
webhook mode: the client's `whsec_` secret, Standard Webhooks signatures,
`X-MCP-Subscription-Id`, a verification handshake per (token, URL) (limited
per token and run on a capacity limiter of its own, decision 150), a lease
the client renews (5 minutes to 7 days, never unlimited), the derived
idempotent `id`, a safe-watermark cursor, `terminated` envelopes on
revocation and removal. Destinations: `https` only, and only origins listed
in `PURSER_EVENT_CALLBACK_ORIGINS` (empty by default, so webhook delivery is
off until an admin allows one; §9). The webhook profile some platforms ship
(a top-level `capabilities.events`, `initialize`-era clients, the draft's
`-32015` for a callback failure) is accepted alongside. Deliveries share
`webhook_deliveries` and the `webhooks.delivery` job with admin webhooks, in
a bounded pass of their own that runs after the admin work has committed and
cannot fail it, taking deliveries in turn across tokens and their
subscriptions (decision 150).

**Every tool result carries at least one text block** (issue #391). A
bare-list tool that finds nothing answers with the text `[]` beside
`structuredContent` `{"result": []}`, the same shape FastMCP gives a
non-empty list; a `CallToolResult` with structured content but no content
blocks gains that content's JSON as text. `audited_tool` applies both after
its output-schema check. FastMCP alone sends an empty list as zero blocks,
and ContextForge rebuilds a result from its blocks, so it then dropped
`structuredContent` too and schema-validating clients failed whenever the
honest answer was "none".

### Presentation layer (0.2.0, issue #72)

Viz-worthy tools (`forecast_balance`, `net_worth`, `spending_summary`,
`list_recurring`, `whats_new`, `budget_status`, `needs_attention`) answer in three tiers: a one-sentence text
headline, compact `structuredContent` (declared TypedDict contracts in
`purser/mcp/toolschemas.py`, validated per call), and
`_meta.ui.resourceUri` naming a self-contained HTML widget served as an MCP
resource (`ui://purser/<name>`, mime `text/html;profile=mcp-app`) per the
MCP Apps extension (SEP-1865). Shipped widgets: `forecast`, `recurring`,
`net-worth`, `spending`, `digest`, `balance-history` (0.15.0 — period pills,
biggest-mover drill-through, a faint full-resolution underlay from the
`purser://` resource under a `postings` line, decision 129, and an optional dashed forecast tail fetched CLIENT-side
through `callServerTool` so the two payload shapes never merge), `budget`
(#706 — one bar row per line: the budget as the track, the actual as the
fill in the destructive token when over, scheduled-remaining as a lighter
segment, a tick at the period's elapsed share while the period holds today,
a yearly line paced on its year; drawn from the compact inline rows, and
when they were truncated the complete table behind `status_uri` is read in
the background and redrawn ("Show all lines" stays as the fallback); a month
stepper re-calls `budget_status`; reads only), `attention` (#720, decision
149 — the first widget that acts: the `needs_attention` groups and cards,
one button per entry in an item's `actions`, a click calling exactly that
tool with those arguments through `callServerTool`; a `category` in `needs`
opens a picker fed by `list_categories`, any other need opens the item's
`url` through `ui/open-link`; a decided card stays in place, marked, with
Undo only where an existing tool undoes it (a category set in the widget,
by `update_transaction` back to the row's category); after each decision
`ui/update-model-context` tells the model the group, id and label of every
decision so far, never a payee, description or amount; full screen through
`ui/request-display-mode` when the host offers it; when the tool was
called with `withhold`, the withheld fields are read for the person through
`attention_details`, a read-scope tool declared `_meta.ui.visibility
["app"]`). Their shared
chart chrome — scales, gridlines, axis labels, per-segment below-zero shading,
the dashed reference and the line, and the estimate range band (`band`:
`[x, low, high]` drawn in the line's shape behind it, filled with the
`--chart-band` token that `theme.css` defines for light and dark, decision
85) — lives in `frontend/widgets/lib/chart.ts`; each widget still draws its
own markers, whose placement rules are widget-specific. The forecast widget
redraws with the band once it has read the daily series (its `low`/`high`),
names an event's basis and range in its tooltip, and warns when only the
band crosses the floor; the SPA Schedules page shades the same band from
REST `days[].low/high`. A `WIDGETS` entry with no `frontend/widgets/<name>/index.html`
is a test failure (the bundle fixture stubs files and the build auto-discovers
directories, so nothing else tied the two together). Widgets are built at image
build time from `frontend/widgets/` and carry no account data — Apps hosts feed them the
tool's structuredContent and proxy their actions back through
`callServerTool`, so widget interactions inherit the token scope model.
Full-resolution series stay out of structuredContent behind `purser://`
resources (`purser://forecast/{account}/{horizon}`,
`purser://net-worth/daily`, `purser://balance-history/{account}/{period}`,
and for budgets `purser://budget-status/{budget}/{period}[/{category}]` (the
complete status table; `period` is `YYYY-MM`, `YYYY` or `START_END`),
`purser://budget-history/{budget}/{months}` (`12m`: monthly budget against
actual) and `purser://budget-suggestions/{lookback}[/{category}]`),
which share the /mcp Bearer auth and are exempt from the token budget. The
read-scoped **`read_series(uri)`** tool serves the same bodies byte for byte
(FastMCP's own `read_resource`, a single text content, no
`structuredContent`) to clients and gateways that forward tools but not
resources; it accepts `purser://` URIs only, shares the exemption, and
refuses a body over 200,000 characters with a hint to narrow the window.
Widgets read a series through `resources/read` and fall back to
`read_series` (decision 77). Inside the budget, `forecast_balance`'s events
are fitted to 1,900 characters of JSON rather than capped by count: the
low's event first, then the largest by |amount| (ties by date), in date
order, with `truncated` only when the budget dropped a qualifying event and
`omitted {count, net}` whenever any event is unlisted, so `start_balance +
Σ events + omitted.net = end_balance`. The budget tools fit their rows to the
same 1,900 characters: `budget_status` ranks over lines (largest overage
first), then projected-over ones, then the rest by size, across its monthly
and yearly groups, and its totals and `counts` always cover every line;
`suggest_budget` keeps the largest categories and `list_budgets` the active
budget first; each sets `truncated` when a row was left out and hands out
the URI of the complete table. A `daily_uri` it hands out always
resolves: the tool and the resource share one horizon check. A
`series_uri` a tool hands out always resolves: a balance history's `period`
is a named window ending today (`30d`/`90d`/`1y`/`all`) or the explicit
`START_END` window `balance_history` was called with, and the tool and the
resource validate those bounds with the same function, so the resource
accepts exactly the windows the tool does (issue #289). Both resolve a named
period with one function too, so the URI serves the very window the tool
summarized: `all` runs from the ledger's earliest activity with no clamp, and
the one bound every window shares is the resource's 5,000-point cap, oldest
first, flagged `truncated` (issue #322). `net_worth`'s `all` and
`purser://net-worth/daily` likewise share one window function, but keep a
ten-year bound on both sides (`networth.SERIES_CAP_DAYS`), because each
net-worth day is a full valuation computed live when it is not stored; on
both, `all` never starts after today (issue #343). A
balance history's full resolution is per-CHANGE rather than per-day: that is
the stored grain, it is what the register shows, and each point carries a
`transaction_id` drill target. Hosts without Apps support get a complete answer from
tiers 1–2 alone.

## 11. Optional AI capabilities (BYO)

Purser ships several model-driven capabilities behind **one gate**:
`ai_provider != "none"` in the Config registry (§9). Each capability beneath
that gate carries its own switch and is **off by default**, so turning a
provider on grants nothing by itself.

- Providers (decision 133): `local`, a model the user runs behind an
  OpenAI-compatible API (Ollama, LM Studio, vLLM, a llama.cpp server, a
  LiteLLM gateway), and `openai`, a hosted OpenAI-compatible service (OpenAI,
  OpenRouter), share one code path; plus native Anthropic. Off by default.
  `local` never uses the hosted default URL and its key is optional; every
  provider request waits at most `ai_timeout_seconds`. Admins check a setup
  with `POST /config/ai/models` and `POST /config/ai/test`. What each
  capability sends is stated in `ai_providers.DISCLOSURES`, shown on the
  settings card and pinned to the prompt builders by a test. The one gate
  governs every capability below, so `local` is chosen once.

**Shared rules — every capability obeys all five** (decision 49):

1. **Off by default**, twice over: the provider gate plus the capability's own
   switch.
2. **Model output is always auditable.** Provenance — source, model, provider,
   confidence, and the memory ids that informed it (§3.6) — lands in the audit
   row for the action it produced.
3. **Every action is reversible**, because model output travels the same paths
   a human correction does: pending rows edit in place, posted rows get the
   standard reversal + replacement pair.
4. **A failing provider degrades to the deterministic path and never breaks a
   sync.** `categorize.run`'s `provider_down` latch is the pattern: stop
   calling, finish the pass, leave the rest untouched.
5. **Model output never calls `confirm_transfer`.** A model *may* identify a
   transfer by setting a row's category to `[account]` — a **one-sided**
   conversion naming a counterparty account, not a merge of two rows. That
   conversion may be reconciled against an existing counterpart by the same
   deterministic pairing `auto_link_pass` already applies (rows of the
   transfer pool, posted rows only, exact opposite amount, inside the date
   window, unlink and rejection suppression respected — and an answer whose
   only counterpart is a pair a person said is not a transfer is no answer
   at all, §5). *Which* rows pair stays deterministic; the model only names the
   account. §5's tiers keep sole ownership of collapsing two feed rows.

The asymmetry in rule 5 is a detectability argument, not caution about model
judgment. A wrong transfer *categorization* posts into the counterparty
account and moves its ledger balance, so §7.3's post-sync drift check catches
it. A wrong *merge* is balance-neutral: every balance stays correct while two
unrelated rows are silently one, and nothing detects it. The capability being
granted is the one Purser can already find a mistake in.

### 11.1 Categorize (0.5.0; transfers 0.14.0, issue #183)

- Deterministic pass first (payee→category memory learned from accepted
  history); model only for misses. The deterministic pass also runs **at
  import time** (0.5.0): rows are *born* categorized when history knows the
  payee — no correction ever needed.
- The prompt lists the allowed categories as `path — description` lines
  (§3.2's curated descriptions are written for exactly this consumer), plus
  **real accounts rendered as `[path]`** — the transfer sugar of §3.3, minus
  the row's own account, hidden and closed accounts. The reply is constrained
  to that list: a category from the tree, or a bracket account. Never a new
  category.
- Relevant **memories** ride along as prompt context (§3.6): pinned/global
  memories plus those linked to the row's account or payee. Category-linked
  memories cannot reach this consumer — at categorization time the category is
  the unknown being decided.
- **A confidence floor (decision 141).** `ai_min_confidence` (env
  `PURSER_AI_MIN_CONFIDENCE`, runtime override, 0..1, default 0.7): a model
  answer below it is not applied — the row stays uncategorized, counts
  `unresolved` and is logged (`categorize.below_min_confidence`) — so a
  bank-sync row a model is unsure of needs review (§4) instead of carrying a
  guess nobody checks.
- **Bracket answers clear a higher confidence bar than ordinary categories:**
  `max(BRACKET_MIN_CONFIDENCE = 0.85, ai_min_confidence)` — the operator's
  floor raises the bar, never lowers it. A transfer categorization
  restructures the row and moves a second account's balance, where an
  ordinary category error is one field and one inline edit. Below the bar the
  row stays uncategorized and needs review (§4). This threshold is what rule
  5's reconciliation leans on.
- **Auto-apply (0.5.0, owner decision):** categorization applies directly —
  pending rows edit in place; POSTED rows get the standard
  reversal+replacement correction with replacement `origin = rule`
  (system-actor scheduled pass after every sync, or write scope for manual
  runs). A bracket answer routes through
  the `[account]` transfer sugar rather than swapping the virtual leg — a
  transfer conversion has no virtual leg to swap. Provenance (source, model,
  provider, confidence, memory ids) lands in the audit row; the register
  surfaces it via `?with_category_provenance=true` → `category_source`, and
  every value is one inline edit away from correction. Accept/correct history
  accumulates in the audit log (future local-model fine-tuning corpus).
- The classifier and payee memory never offer a system account: their lists
  are category types only. "Securities trade" reaches a row only through a
  person's mark or a rule scoped to feed-holdings brokerage accounts
  (decision 119).
- Precedence, with deterministic rules (decision 46) ahead of everything:
  **rule > payee memory > AI classifier > uncategorized.** A rule must be able
  to beat a wrong payee memory — that is the "I keep correcting this, graduate
  it into a rule" path.

### 11.2 Review (removed)

The server-side review pass (`ai_review`, 0.14.0) was removed by decision
141: with nothing left to mark, there is nothing for a model to clear.

### 11.3 Memory curate / suggest / dream (0.14.x, issue #176)

`ai_memory_assist: off | curate | suggest | dream` — one escalating tier
rather than three booleans, because the capabilities nest by how much autonomy
they take and there is no coherent combination the ladder cannot express.

- **curate** — tidy what exists: propose merges for semantic near-duplicates,
  propose archiving memories whose links are all stale. Always a proposal,
  never a direct edit to an active memory.
- **suggest** — the deterministic hint triggers of §3.6 with the model writing
  the prose. The trigger stays SQL and countable ("recategorized WHOLEFDS →
  Groceries 4 times"), so every AI-suggested memory still carries a reason you
  can inspect.
- **dream** — open-ended synthesis over recent activity, no deterministic
  trigger. Highest risk, top of the ladder, opt-in on its own.

Containment is structural, not policy: an AI-authored memory lands
`state='draft'`, and **a draft is never served as context**. For AI-written
text to influence a later pass a human must activate it, so the
self-reinforcement loop requires human approval at every hop. A per-run
proposal cap keeps a single pass from consuming the 25-draft budget and
starving the agent path.

The agent path stays **primary**. A server-side pass sees only rows; a
connected agent has the conversation and is the better author of the same
text. The two are not competitors — the server pass is the fallback for a user
with no connected agent, or for nuances that surface between sessions.

## 12. Decision log

| # | Decision | Rationale |
|---|----------|-----------|
| 1 | Build new (Purser) rather than extend Firefly III / Actual / Beancount | Agent-first tool surface and trust model are the product; no incumbent designed for an agent operator. Raw-feed layer keeps the ledger re-derivable. |
| 2 | Hybrid ledger: double-entry inside, flat API outside | Zero-sum invariant + correct transfers without imposing accounting semantics on agents. Retrofitting double-entry later is a migration nightmare. |
| 3 | PostgreSQL only; raw feed as JSONB in the same DB | One backup story, transactional atomicity between raw insert and import bookkeeping, queryable archive. No second datastore. |
| 4 | Currency structure from day 1, USD-only behavior in v1 | Multi-currency later = add fx_rates + reporting conversion, not a migration. |
| 5 | Posted = reversal-only | Strongest agent-trust guarantee: information can be added, never destroyed. API absorbs the ergonomics (atomic reversal pairs). |
| 6 | Matching engine is central; posted amount wins; variance recorded | Reconciliation is the job. Variance is signal (estimates improve, alerts fire). |
| 7 | Categories as virtual accounts (ltree) | One hierarchy mechanism; rollups are one indexed query. |
| 8 | Investments as snapshots; lots deferred (nullable lot_id hedge) — *amended by decision 107: hand-tracked positions may track lots in `lots`; the `holdings_snapshots.lot_id` hedge stays NULL* | SimpleFIN provides snapshots, not lots; lot import is where migrations die; agent questions are answerable from snapshots. |
| 9 | Bills: no provider exists for self-hosters (FDX/1033 enjoined & aggregator-gated) → manual + detected + agent-parsed email via MCP | The agent stack IS the bill provider; server stays clean of email parsing. Provider plugin seam reserved. |
| 10 | Python / FastAPI; one image, role commands (serve/worker/migrate) | Single-process simplicity for Mac self-hosters; 12-factor seam for compose/k8s splits without image proliferation. |
| 11 | React (Vite/TS/shadcn/Tailwind) static SPA served by FastAPI; same public API as agents | Design potential + agent-assisted development velocity; no Node at runtime; UI dogfoods the API. |
| 12 | Durable events table + webhooks (not LISTEN/NOTIFY only) | Agents replay missed events; alert primitives in app, alert judgment in agent. |
| 13 | Docker Compose is the supported release path: app + Postgres, amd64 Linux and arm64 containers on Apple Silicon (#426). Native macOS packaging is retired; Helm remains experimental. | One installation and recovery model across supported hosts; each architecture requires native qualification evidence. |
| 14 | Grafana over in-app viz; read views as a public contract | Audience already runs Grafana; keeps UI administrative. |
| 15 | *(superseded by 23)* Direct-to-Bank as a second `provider='direct'` feed path ingesting by POST, not a new feed client | Preserves every downstream invariant; Direct is a new *entry* into the raw-first pipeline, not a new pipeline. |
| 16 | *(superseded by 23)* Direct ingest is feed-authority (propose token + per-connection binding, imports `token=None` → posted) | Mirrors the SimpleFIN sync precedent; the token/binding/signed-skill gate the submission, the rows carry the bank's status. |
| 17 | *(superseded by 23)* Skills emit one canonical `purser.direct.v1` envelope; per-bank logic lives in the skill | Purser needs one direct importer mapping, not one per bank. |
| 18 | *(superseded by 23)* Learned maps are structure-only, allowlist-scrubbed, stored append-only (`learned_maps` guard) | Makes the privacy claim true, not aspirational; the map is a reusable description, never the user's data. |
| 19 | *(superseded by 23)* Skills are Ed25519-signed; verified at cache time, cached in Postgres (`skill_cache`) | One datastore, transactional with the connection's `skill_ref`; a compromised registry can't inject a credential-stealing skill without breaking signatures. |
| 20 | *(superseded by 23)* Credentialing incl. OTP is the user's choice (OpenClaw/their vault); Purser never owns or automates it | OTP is an ordinary user secret; `unattended_capable` is a session-reliability flag, not an MFA-dodge. |
| 21 | MCP Apps widgets as ui:// resources from the same process; three-tier tool responses; vanilla-TS single-file bundles | Rendered experience in any Apps host with zero new infra; text+structuredContent keep text-only agents first-class; self-contained bundles survive host CSPs and stay auditable. |
| 22 | *(revised by 36)* Encryption at rest required for all installs; raw envelopes encrypted, ledger + readmodel deliberately plaintext | The archive holds verbatim bank data (the crown jewel); an optional key means most installs never set it. Readmodel views are a public SQL contract that app-side Fernet can't serve — plaintext there is a documented choice, not an oversight. |
| 23 | Direct-to-Bank removed entirely (0.3.0, migration 0008, issue #97) — learner, skills, registry/builder, `/v1/ingest/direct`, billing stub | Product pivot: SimpleFIN is the primary ingest path and manual bank download is the QIF importer, not a Purser-driven flow. The skill pipeline's maintenance surface (signing, registry, scrubber, wizard) wasn't justified by it. Rows 15–20 record the removed design; historical `provider='direct'` rows stay disabled as provenance. |
| 24 | Token `kind` column (migration 0009, issue #99) replaces the `session:` name-prefix as the human-vs-agent discriminator; token rows are never deleted while referenced — lifecycle hygiene is idle expiry + filtered listing + the `sessions.cleanup` job, not GC | The name prefix was client-spoofable (an API token named `session:x` produced HUMAN-origin writes). Rows anchor `audit_log.actor_token_id` / `transactions.created_by` / `matches.decided_by`, so deleting them would sever ledger attribution; only dead sessions with no references (pure login/logout bookkeeping) are hard-deleted. |
| 25 | Retired `provider='direct'` rows and their captures purged outright (migration 0010, issue #101) — an owner-decided one-off exception to the raw_fetches append-only invariant, guard triggers disabled and re-enabled within one transaction | The disabled rows were D2B test-era artifacts still surfacing in the admin panel; provenance retention (row 23) was no longer justified for them. Any ledger rows they produced survive with `source_fetch_id` NULLed; accounts survive unlinked. The invariant itself is unchanged — no application code path may mutate raw_fetches. |
| 26 | Runtime config as env-default + DB-override (`app_settings`, migration 0011, issue #102): curated key registry, admin-scope `/config` API, write-only Fernet secrets, audited changes, sync schedule as presets with a live in-process reschedule | Self-hosters shouldn't need a redeploy to change a sync cadence or plug in an AI key, but free-form runtime config breeds drift: the registry keeps infra settings (DB URL, encryption key, bind, OIDC, `log_level`) env-only, and presets (not raw cron) keep the schedule inside Bridge budget and ahead of the 06:45 matching job. |
| 27 | OIDC (issuer / client id / client secret) moved from the env-only list into the Config registry (issue #105, 0.4.1); `public_url` stays env | Row 26 grouped OIDC with infra by default; it is actually an application integration that reads config per request (`OidcClient` built in each auth route) with password login as an independent fallback — so live edits are safe, misconfiguration is recoverable from the UI, and a null override doubles as an SSO kill switch. The redirect-URI base (`public_url`) is genuinely deployment-bound and stays env-only. |
| 28 | Transfers auto-link deterministically at import when amount+window agreement is joined by a name signal (keyword token or counterparty account name); amount-only pairs stay confirm-first; late counterparts are absorbed into unbacked transfer legs (issue #108, 0.5.0) | SimpleFIN rows are authoritative and the remaining human work is categorize + link; a deterministic, evented, one-click-reversible auto-link does the linking by default without weakening auditability. "Never silent" becomes "never unlogged" — the event stream, register badges, and unlink replace the mandatory confirm. `transfer_auto_link` config kill switch preserves the old behavior. |
| 29 | Bracket-category transfer conversion (`category='[account]'` on update) + unlink that MOVES each original's `content_hash` onto its resurrected clone (issue #109, 0.5.0) | One field carries categorization AND transfer identity in the flat view (the Quicken convention users already know), so agents and the register UI need no second mechanism. On unlink, hash duplication is impossible (global unique index) and a hashless clone would break feed idempotency and the pending lifecycle — moving the hash makes the clone *be* the bank line while the void row keeps the forensic lineage. |
| 30 | Categories are a curated, finite, described set: `accounts.description` + shipped default hierarchy adapted from Plaid PFC (transfers/tracked-loan-payments excluded), seeded once by migration 0012 skip-existing (issue #110, 0.5.0) | A finite tree with classifier-oriented descriptions is what makes auto-categorization trustworthy: the model picks from a closed list whose entries say what belongs and what doesn't, and the same text serves humans in the Config tab. Migration-time seeding (not startup ensure) means user deletions stick; skip-existing means installs with their own trees merge additively. Plaid's taxonomy is the industry standard for exactly this classification job. |
| 31 | Audit covers every authenticated READ as call rows (`kind` read/write/change + `request_id` + `detail`, migration 0013, issue #122); retention is uniform and finite (`audit_retention_days`, default 90d, floor 7d, nightly prune) | Owner decision (2026-07-12): an agent-operated ledger needs "who saw what, when" — not just mutations — grouped Session → call → data to be usable. One table keeps the hierarchy queryable; the `change` kind (not plain read|write) keeps write-call counts honest since a single call emits N entity rows. Finite retention trades forever-audit for bounded growth; the `events` table stays the durable transfer log, and provenance badges/session anchors age out gracefully. |
| 32 | Historical backfill pages ≤90-day windows *backward* from the first sync's start, tracked by a `backfill_cursor`/`backfill_complete` pair on `connections` (migration 0014) rather than derived from the archive; imports with `window_start=None`; ProposeToken parity with sync; a `qif_overlap` warning (never a skip) flags manual-QIF rows in range (issue #126) | `raw_fetches` archives payloads but not the request *params*, so "how far back have we asked" is not reconstructable — a cursor column is the honest place for it, and `last_fetch_at` must stay reserved for the forward window (reusing it would corrupt incremental sync). `window_start=None` is mandatory: an old, pending-free backfill payload must never drive vanished-pending reconciliation or it voids every live pending. Backfill is agent-triggerable at the same propose scope as sync (it only lands import rows through the same idempotent pipeline). Order-of-operations guidance: **backfill to exhaustion before QIF-importing older history**; QIF-then-backfill stays a documented duplicate risk that content-hash dedup catches for identical rows and the overlap warning surfaces for near-duplicates. |
| 33 | Account lifecycle timestamps are real-accounts-only (`hidden_at`/`closed_at`, CHECK-enforced, migration 0015, issue #124, 0.6.0); close = precondition-gated void-of-expecteds + a **guided balancing adjustment posted as an ordinary transaction** + unmap-on-close + exact-zero check, with read-only enforced at the single posting chokepoint and an INSERT-trigger backstop; hide is a **list-endpoint-only** filter | The ledger already has one balancing primitive (a posted transaction); reusing it for the closing adjustment means net worth, matching, and audit need no special case — a closed account is just one whose postings sum to zero and take no more entries. Enforcing at `_persist_transaction` (plus the DB trigger) covers every write path — edits, corrections, transfers, imports, transitions — in one place, so "closed" can't be proposed around. Hide stays cosmetic on purpose: filtering anywhere but the default listing would silently drop the account from net worth and sync, which is a data change masquerading as a view. Unmap-on-close keeps feed discovery honest (a closed account should not look mapped). |
| 34 | Duplicate-account removal is a **guarded admin CLI** (`purser admin delete-account`, dry-run default + `--yes`, one transaction with posted-guard triggers disabled/re-enabled inside it), never an API endpoint (issue #124, 0.6.0); hard delete FREES the `qif:`-namespaced content hashes so the rows can be re-imported onto the right account | Voiding a mis-imported account's rows would squat their content hashes forever (decision 29 hash semantics), so the correct QIF could never re-import — only a hard delete frees them. That is a destructive, irreversible operation with cross-row lineage (merge-transfer counterparts must be unlinked so the *other* account's bank line survives; match rows and `superseded_by`/`reverses_id` pointers must be cleared), so it belongs behind a deliberate, backed-up CLI with a pre-flight report — not a one-request API that an agent or a mis-click could fire. `raw_fetches` is never touched: the archive stays the source of truth. |
| 35 | QIF import v2 is mapping-first with per-account **cutoffs** + sign **invert** (issue #125, 0.5.x): a row imports only when *strictly older* than its account's cutoff; the preview *suggests* `default_cutoff` = earliest feed-sourced date − 3d but the **server never imposes an unrequested cutoff**; a *split* transfer (older one side, inside the other) degrades to a one-leg flat the §5 auto-link later claims | Manual QIF and the SimpleFIN feed share one account, so the import needs a clean rule for "history the file owns" vs "the window the feed owns." A deterministic per-account cutoff with a small posted-vs-transacted margin divides them without fuzzy cross-source de-dup, and keeping it caller-supplied (preview suggests, import obeys only what's sent) preserves wizard/agent back-compat and keeps the dry-run exact (preview counts == commit results). Degrading splits to one leg hands the overlap to the existing transfer auto-link instead of inventing a second reconciliation path; a flat-hash guard stops a later both-older re-import from re-materializing that leg as a duplicating 2-leg. Invert handles banks that export cards/loans sign-flipped — abs()-based transfer hashes stay inversion-neutral, but flat/opening hashes don't, so the preview surfaces the re-import-with-invert duplication footgun rather than hiding it. |
| 36 | *(amended by 91: a third wrapped DEK, `payee_ref`, keys agent payee references; rotation re-wraps three rows; amended by 135: search runs over an in-process decrypted text cache with one query grammar, and the token blind index escalation is withdrawn)* Narrative-layer encryption (issue #137, migration 0016, 0.7.0) — supersedes 22's ledger-plaintext stance. Encrypt the *identifying words* (payee names, descriptions, memos, schedule names, audit/event payloads) at rest under the existing Fernet key via ORM TypeDecorators; keep the *numeric skeleton* (amounts, dates, statuses, ltree paths, ids, content_hash) plaintext. Preserve equality/dedup with: a **blind index** `payees.name_bidx = HMAC(bidx_key, normalize_payee(name))` replacing `normalized_name`; plaintext **`events.dedup_key`** / **`audit_log.replacement_id`** lifted out of the encrypted payloads; and **`transactions.content_hash` composed into a keyed HMAC** `keyed_hash(sha256_identity)`. Both HMAC keys are **wrapped DEKs** in `encryption_keys`, not HKDF-from-primary. Readmodel `v1_transactions_flat` → **`v2`** (minus payee/description). Register substring search becomes decrypt-and-filter. | Decision 22 kept the ledger plaintext because the raw envelope was "the crown jewel" and readmodel is a public SQL contract; the owner now wants the narrative layer — which is *also* identifying — protected, while the skeleton every invariant/aggregate/view computes on stays plaintext (app-side Fernet can't decrypt in-database). Blind indexes keep payee identity resolvable by equality without leaking the name; wrapped DEKs (not derived from the primary) are the crux — deriving them would force a global rehash of every blind index AND content hash on each key rotation, breaking exactly the "idempotency provably unchanged" guarantee, whereas wrapping makes rotation re-encrypt ciphertext + re-wrap two rows and leaves every hash byte-identical. Composing content_hash into a keyed HMAC is a pure injective value map at migration time (no historical hash inputs to reconstruct — impossible for feed rows), preserving the partial-unique index and idempotency while hardening against a dictionary attack on a DB dump. The `v2` readmodel drops only the two encrypted columns (the other four v1 views hold none). Substring search is the accepted casualty (§1e): a decrypt-and-filter keeps exact totals + response schemas and even preserves substring-within-word matching (a token index wouldn't); measured ~0.9s at 10k narrowed rows, so a token blind index is a filed follow-up rather than a v1 requirement. |
| 37 | Point-in-time balances are **stored, chain-heads-only running balances** (`account_running_balances`, migration 0017, issue #146, 0.8.0): one row per (real account, chain-head pending\|posted transaction), total order `(date, created_at, transaction_id)`; the register's Balance column, `GET /accounts/{id}/balance?as_of` and MCP `account_balance` answer from the store; virtual accounts excluded; `net_worth_daily` unification deferred (§3.5) | Owner requirement: the register shows the balance at each transaction and any past date is answerable — recorded to the DB, never recomputed per request. The posted-immutability guards force a separate derived table (the `net_worth_daily` precedent). Heads-only accumulation is the only definition under which the on-screen invariant `balance[i] = balance[i-1] + amount[i]` can hold and the newest row provably equals `account_balances()` (reversal pairs cancel completely at end-of-time); the divergence vs `net_worth_at` strictly inside a date-edited correction window is documented and deliberate — the correction asserts what was always true. The id tiebreak resolves genuinely ambiguous `created_at` ties inside one import batch. |
| 38 | **One balance dirty-watermark, two consumers** (`balance_watermark`, migration 0017, issues #145/#146): every balance-affecting writer calls `balances.mark_dirty` (LEAST-update, colocated with its audit record; chokepoint inventory in §3.5 incl. the documented no-mark list); a sessionmaker `before_commit` hook consumes `running_dirty_from` synchronously inside the writing transaction; `networth.consume_watermark` consumes `networth_dirty_from` asynchronously (nightly + post-commit kicks + inline in scheduled sync / delete CLI) with claim-and-clear, per-day commits (per 92-day chunk since #610, each chunk one set-based pass), re-mark on failure; series readers treat stored rows past the cursor as absent; the nightly job heals leftovers and parity-probes (mismatch → rebuild) | Owner policy (#145): net worth recomputes whenever balances change — the 3-day nightly window silently served stale history after any backdated write (observed as a step artifact after the #143 import). Marking is O(1) and transactional with the write; recomputing is set-based (a 400-row historical import costs one window-function pass sync + one background day-loop async, not per-row work). The sync consumer means a register can never be observed stale; the async consumer never holds the watermark lock across its minutes-long loop; the staleness-guarded readers close the gap before any consumer runs. Expected↔void paths and hide are no-marks because expected rows are outside the balance set and hide is display-only (both pinned by tests). |
| 39 | **Post-sync balance drift is a dual-basis warning, never a gate** (issue #149, 0.9.0, §7.3): after every successful sync, each mapped/open cash-card account's feed-reported balance is compared against BOTH live postings bases (posted-only, pending-inclusive; clean if either matches; smaller-\|delta\| reported, tie → pending-inclusive — since decision 64 the reported basis is chosen per account from sync history, this rule being its fallback); emission is gated by a **strictly**-fresher `balance-date` (> last ledger activity, UTC dates) OR the same canonical delta on two consecutive syncs; the cross-sync memory is a `balance_drift` observation block on the existing `connection.sync` audit row (no schema change); dedup is **episode-scoped** via a carried `emitted` flag, with `events.dedup_key = "{account_id}:{delta}"` as the structural id; loan/property/brokerage/closed/unmapped excluded; the discovered/Config surface shows the same comparison ungated | Owner decision (2026-07-13): the manual reported-vs-ledger probe was the single most valuable check of the #146 round — automated, it catches missed transactions, duplicates, seam gaps and sign errors on every sync, but it must warn, never block or write. Banks disagree on pending inclusion, so single-basis comparison misreports; the either-basis rule plus the freshness/consecutive gate makes an in-flight transaction structurally unable to false-positive, and strict-> keeps a newly onboarded account quiet while its delta shrinks toward the bank as history lands. The audit row is datetime-granular, backfill-immune, and transactional with the sync, where an events-table memory cannot gate its own first emission and re-deriving from the previous raw fetch cannot distinguish backfill fetches (decision 32) and is unsound under pending→posted mutation. Episode-scoped dedup lets a resolved-then-reappeared drift alert again while a persistent one never spams; the ungated live UI line means suppression never hides state. |
| 40 | **Per-account feed source scoping** (issue #154, migration 0018, 0.10.0, §7.1): nullable `accounts.feed_start` — the importer skips feed rows dated *strictly before* it at the `_import_account` chokepoint (before `auto_link_pass`), counted as `skipped_before_feed_start` in sync AND backfill results; admin-set/cleared via the existing `PATCH /accounts/{id}` (field-conditional scope check); plus account-focused backfill (`BackfillRequest.accounts` → repeatable SimpleFIN `account` params, advisory; filtered empty streaks never latch `backfill_complete`). Import-time only — never deletes existing rows. | The 2026-07-14 incident: a latch-reset re-page re-fetched ranges whose feed rows had been purged after manual import, content-hash idempotency had nothing to match (`qif:` vs feed identities), 121 duplicates landed, and `auto_link_pass` — which runs inside every import — consumed some into `origin='system'` merges that are invisible to feed-row predicates. The guard therefore sits at the one chokepoint all three feed paths share (sync, backfill, map re-import), not on the backfill request: it covers every path including future ones, and acts before a duplicate can half-form a transfer. One persistent per-account date is the mirror of decision 35's per-request cutoff (`manual < boundary ≤ feed` — "strictly older" there, "on-or-after" here; gap-free, overlap-free); manual cutoffs stay caller-supplied per decision 35, while the feed side is persistent because the feed fetches unattended. Best-effort cross-source dedup was re-considered and re-rejected (owner, 2026-07-15): cross-source rows share no stable identity (source-namespaced hashes, posted/transacted skew; even same-source twins needed `dup N of M` memo disambiguation), and a fuzzy skip converts visible, cleanable duplicates into silent data loss — fuzzy signals stay warnings (decision 32's `qif_overlap`), deterministic rules decide what lands. Scope: `feed_start` is feed configuration, so it requires admin like connect/discovered/map even though it rides the write-scope account-update route. |
| 41 | **Docs system: Starlight site + bundled search index** (issue #156, 0.11.0): user/agent docs live in `docs/` (Astro Starlight; llms.txt/llms-full.txt, per-page `.md.txt`, Pagefind, REST reference rendered from the checked-in `frontend/openapi.json`, MCP catalog page generated by `scripts/export_mcp_catalog.py` — whose `--format json` mode also regenerates the tool-schema snapshot). `search_docs` answers from a **checked-in build-time index** (`purser/mcp/docs_index.json`, generated by `scripts/export_docs_index.py` from the docs markdown; ASCII-only headings enforced so Python anchors equal Starlight's). `PURSER_DOCS_URL` (env-only, like `public_url`) decorates result links; unset = site-relative. | Offline-first: package data ships in wheel AND image with zero build plumbing, so uvx and air-gapped installs get doc search; deterministic + CI-drift-gated exactly like `frontend/openapi.json`. Runtime fetch rejected (network dependency in a read tool, untestable); Docker-stage generation rejected (wheel installs would lack the index). The docs site and the app's runtime `/llms.txt` stay separate artifacts: one documents the product, the other orients a connected session. |
| 42 | **Valuation-aware account balances** (issue #169, 0.13.0; extended to brokerage by decision 50): every account surface — REST `GET /accounts` / single GET / PATCH / reopen responses / `GET /accounts/{id}/balance`, MCP `describe`/`list_accounts`/`account_balance`, and the UI headline — reports an open loan/property account's latest valuation ≤ as_of as its `balance` (`balance_method="valuation"`, `balance_as_of`), postings fallback when none; `postings_balance` rides alongside; overlay lives in `networth.valuation_balances`, and `ledger.account_balances()` / the running-balance store stay strictly postings-sums | Only the net-worth engine honored §8's valuation model, so a SimpleFIN-synced mortgage with a balance-only feed showed $0 and a loan with only payment-split postings showed a positive "balance" on every account surface while `/networth` disagreed — the observed mortgage/auto-loan confusion. Overlaying at the presentation chokepoints keeps the postings invariants (running-balance parity probe, close's balancing adjustment) byte-identical while making every surface agree with net worth. Closed accounts keep their postings answer: the close adjustment zeroed them, and a stale valuation must not resurrect the account (same cutoff as `net_worth_at`). |
| 43 | **Per-account feed sign inversion** (issue #170, migration 0019, 0.13.0, §7.1): `accounts.feed_invert` bool — `_import_account` negates the feed amount strictly AFTER content-hashing and dedup lookup; income/expense classification uses the corrected sign; admin-set via the same field-conditional `PATCH /accounts/{id}` gate as `feed_start`; real-accounts-only CHECK | Fidelity's SimpleFIN stream reports deposits negative on all three transaction-bearing accounts, corrupting postings balances and making both transfer legs same-signed — invisible to §5's outgoing↔incoming pairing. Hash-on-raw is the crux: identity is what the bank sent, so a flag flip (or purge+replay repair) never duplicates history, and `_current_pending_hashes` stays consistent with stored hashes. A persistent per-account flag mirrors decision 35's per-request QIF `invert` exactly as decision 40's `feed_start` mirrors its cutoffs: the feed fetches unattended, so its config is persistent. |
| 44 | **Masked-reference duplicate guard at feed import** (issue #171, 0.13.0, §7): on a content-hash miss, skip the incoming row when a same-account, same-date, same-amount feed-origin row (any status) has a description that is the incoming one under digit-masking — `core.masked_variant`: equal length, every position equal or mask-char (X/x/*) over digit, ≥1 masked position; counted `skipped_masked_duplicate` | Fidelity re-delivered the 2026-08-03 $750 transfer twice ~12h apart, once with the reference visible and once masked — different hash, duplicate row; with 6-hourly syncs and monthly recurring transfers the class recurs. Positional mask-equality is deterministic identity, not fuzzy matching, so decision 40's re-rejection of fuzzy dedup stands: distinct visible digits never match, length must agree, and the guard stays same-source/same-account. Skipping (not warning) is correct here because the row's identity is provably already in the ledger. |
| 45 | **Feed repair is a guarded CLI pair: `purge-feed-rows` + `replay-archive`** (issue #172, 0.13.0): purge hard-deletes an account's feed-origin rows (`origin='import' AND source_fetch_id IS NOT NULL`, any status, optional `--since`, merge-transfers unlinked first, dry-run default, one transaction with the posted-guard triggers disabled inside it, audited `account.purge_feed_rows`); replay re-imports a connection's `raw_fetches` oldest-first via `import_fetch(window_start=None, replay=True)`, committing per fetch, audited `connection.replay_archive`; `replay=True` re-derives ledger rows only — no balance valuation and no holdings snapshot, which describe the fetch moment the live sync already recorded (#328) | Extends decision 34's stance: destructive remediation is a deliberate, backed-up CLI, never an API. §7's "the ledger is a projection of the archive" becomes operational — `map_account` re-imports only the latest fetch and `backfill` re-fetches from the bridge, but a wrong-imported history (the Fidelity sign inversion, #170) needs the ARCHIVE re-derived: purge frees the squatted hashes, and because hashes are computed on the raw feed bytes (decision 43), replay re-lands the same identities with corrected signs — no SimpleFIN retention risk, no duplicate risk, safe to re-run. Feed-origin-only scoping protects QIF/manual/agent rows, whose identities the archive cannot re-derive. Valuations and holdings are not part of that projection: purge never removes them, and the valuation step compares a fetch's balance with the account's LATEST valuation, so replaying an old fetch inserted its old balance again as a redundant valuation dated that fetch's day, one per fetch per loan, which no path can delete (#328). |
| 46 | **Deterministic server-side rules** (issue #174, migration 0020, 0.14.0; a declared pair's date window is per rule since decision 66, and it may be payee-scoped since decision 67): `rules` with three types (`categorize` \| `rename` \| `transfer_link`), a **structured, regex-free** predicate (account scope · token-boundary match over `normalize_payee` · amount · direction · `effective_from`) ANDed over set fields, first match by `(priority, created_at, id)`; executed at `_import_account` (rename → categorize, after the masked-dup guard, before payee memory) and in the nightly `categorize.run` / `auto_link_pass`; precedence **rule > payee memory > AI > uncategorized** (§11); a `categorize` rule may name a **real** account and routes through the same `[account]` sugar decision 49 wires for the classifier; retroactive application is an explicit dry-run-first `apply-history`, except `transfer_link`, which is retroactive for free via the existing sweep and therefore requires an explicit confirm of the projected link count before activating. Retroactive `rename` **aliases the payee entity** (`payees.merged_into_id`), never re-points `transactions.payee_id` | The product needs automation that *decides*, and decisions 35/40 say only deterministic, user-declared boundaries may decide — so the predicate is structured rather than regex: it is explainable in an audit row and in §4's reviewer guidance, has no backtracking DoS at the import chokepoint, and cannot be written against raw bank bytes that `normalize_payee`/`feed_invert`/decision 44 move underneath. Priority beats most-specific-wins because a rule's effect must be explainable by pointing at one row, not at a hidden ranking function. Rules run **after** content hashing, so decision 43's hash-on-raw guarantee extends unchanged — activating, editing or deleting a rule can never re-import history. Rename targets the payee, never the description, because three deterministic identities read that string (`content_hash`, `masked_variant`, decision 45's replay). Payee aliasing is the only retroactive rename that works at all: migration 0005's allow-list makes `transactions.payee_id` immutable on posted rows, so re-pointing is structurally impossible on exactly the rows it targets; skipping guts the feature's own rationale (consolidation is what strengthens `payee_memory`, which counts posted rows per payee); and a reversal+replacement pair per row to change a label is register noise for zero ledger benefit. Aliasing touches no transaction, engages no guard, needs no reinterpretation of §4, and is reversible. The retroactive asymmetry restates the immutability rule: linking is additive, lineage-preserving and reversible (`unlink_transfer`), while recategorizing posted rows is a correction and corrections stay explicit. The activation confirm exists because a merge is balance-neutral — §7.3 cannot detect a bad one (decision 49). |
| 47 | *(superseded by 141: a row needs review only for a reason read from the row; marks, `transaction_reviews`, the aged sweep, the AI review pass, escalation and the checklist are gone)* **Review flags are an unreviewed *set* over the registers, stored in a side table** (issue #175, migration 0021, 0.14.0): `transaction_reviews(transaction_id PK, reviewed_at, reviewed_by, via, note_enc, escalated_at)`; scope = live (`pending`/`posted`, unsuperseded) chain heads with `origin IN ('system','rule')` or `origin='import' AND source_fetch_id IS NOT NULL` — so no `expected` row, schedule instances included, is ever in it — defined once in `purser/review.py` (`scope_clause` + `unreviewed_clause`) and evaluated, never restated, by every surface below; any token-bearing write marks a row reviewed (`update_transaction`, `transition_status`→posted, `confirm_transfer`, `confirm_match`/`manual_match` (the bank row), unlink); corrections inherit review state only from a system/rule actor; unlink copies it onto the clone with the content hash (both copies are whole and a pending's mark follows it to its posted successor — decision 82); migration backfills every existing row so the feature starts silent and only ever concerns rows arriving after it ships; an aged sweep auto-marks past `review_max_age_days` (default 90) as `via='aged'`, counted in `whats_new` because the sweep firing is itself the signal that review has lapsed; served as `GET /transactions?reviewed=false`, a server-computed `needs_review` on every `/transactions` row, list and detail (what the register badge renders, #248), `POST /transactions/mark-reviewed` (commit), and MCP `review_batch` / `mark_reviewed` | 0.5.0 replaced the queue with registers, so review must be a filter over them, not a second row source. Membership ships per row because the obvious client test — no `reviewed_at` — is wrong for every row outside the scope: it flagged schedule instances, manual, agent and QIF/CSV rows that no surface counted (#248). A `reviewed_at` **column is impossible**: `transactions_posted_guard` (0005) allow-lists only `status`/`superseded_by` via `to_jsonb`, so every future column is immutable on posted rows — exactly the rows needing marks — and carving out the guard would spend the property migration 0005 deliberately bought for an annotation that moves no money. `source_fetch_id` scoping reuses decision 45's feed-row definition so a 6,000-row manual Quicken import isn't 6,000 review items, and excluding `origin='agent'` avoids double-counting rows the propose/commit lifecycle already gates. The requirement is not *human* review but review **with the relevant context present** — so an AI mark clears a row fully (a second mandatory tier recreates the deleted queue), `review_batch` declares which context was actually available rather than degrading silently, and `escalated_at` lets a reviewer hand a row back without becoming that second tier. Automation that merely *touches* a row never marks it reviewed; automation that *reviews* it does, via `via='ai_review'` and only when the operator enabled the backend reviewer (decision 49) — `via` keeps the two distinguishable forever in the audit trail. |
| 48 | **Memories are non-executable, user-owned context under a hard serving budget** (issue #176, migration 0022, 0.14.x, §3.6): encrypted `memories.text` (≤500 chars, ≤100 active, ≤8 pinned, ≤25 drafts) with `memory_links` rows to accounts (categories included, §3.2) or payees; served as pinned-only in `describe()` (≤8 rows / 1,000 chars), on demand via `list_memories` (≤25 rows / 2,500 chars), to §4's reviewer and to the §11 classifier by **exact FK match**; the whole surface requires unredacted `read`; `propose` lands `draft` and a draft is never served; graduation to behavior is a #174 rule carrying `rules.memory_id` | The user's nuances are the context an agent can't derive from the ledger, but free-form text that *acts* would defeat the deterministic stance (35/40) — so memories inform and rules decide, and no code path ever parses the text. Serving is the real risk: 100 memories is ~12k tokens, so `describe()` carries only a count plus the pinned few and every wider read is budgeted and truncation-accounted (guardrail 6). The propose/commit gate is what keeps an agent — or Purser's own optional authoring tiers (decision 49) — from writing its own future context: a draft is never served, so the loop needs human approval at every hop. Requiring unredacted `read` for the whole surface rather than withholding only the text is the one option that decouples this from #14: serving links without bodies leaks the association (that two accounts are related) while losing the useful part, and a redacted principal is by definition one not trusted to reason over private context. Links go in a table because the motivating example spans two accounts, and categories are accounts, so one nullable pair covers all three link kinds. Archive-not-delete because user prose is not derivable from anything else in the system. |
| 49 | *(amended by 141: the review capability is removed; categorize applies no answer below `ai_min_confidence`, and a bracket answer needs `max(0.85, ai_min_confidence)`)* **Optional AI is a tier under one gate, with five shared rules** (issue #183, 0.14.0, §11): §11 widens from "AI categorization" to "Optional AI capabilities (BYO)" — one gate (`ai_provider != "none"`) with per-capability switches beneath it, all off by default (categorize · review · memory curate/suggest/dream). Shared rules: off by default; output always auditable with provenance; every action reversible; a failing provider degrades to the deterministic path and never breaks a sync; **model output never calls `confirm_transfer`**. The classifier's option list gains real accounts as `[path]`, `_parse_reply` accepts the bracket form, and `_apply_category` delegates to the `[account]` transfer sugar instead of swapping the virtual leg — with a **higher confidence bar for bracket answers** than for ordinary categories | Three capabilities behind one switch were about to restate the same posture three times, so it is stated once here and referenced by 46/47/48. The bullet this replaces ("model output never merges transfers — LLM transfer identification is suggest-only") conflated two operations and left the classifier structurally unable to give a right answer: §3.2 deliberately excludes transfer categories *because* the category field handles them via `[account]`, and the option list is virtual-accounts-only — so a transfer row's only legal outputs were wrong ones, and #176's memories ("the monthly $750 to Fidelity the child is a 529 contribution") could never pay off. Identifying a transfer is **one-sided** — name a counterparty account, produce an unbacked leg; merging is dedup across two feeds. A bracket conversion may still be reconciled against a live counterpart, but only by `auto_link_pass`'s own rules (posted-only, exact opposite amount, in-window, unlink-suppression respected), so the model names the account and the deterministic machinery picks the rows; `confirm_transfer`, which names two specific rows, is not granted. The split is a detectability argument, not caution about model judgment: a wrong transfer categorization moves the counterparty account's balance and §7.3's drift check finds it, whereas a wrong merge is balance-neutral and invisible — which is why the confidence bar on bracket answers is load-bearing rather than decorative, and why ambiguous pairs are escalated (§4) instead of guessed. |
| 50 | **Account surfaces value a brokerage account at market** (issue #196, 0.15.0, §8; amends 42): open brokerage accounts add their latest holdings market value ≤ as_of on top of the postings basis (`balance_method="postings+holdings"`, `balance_as_of` = snapshot date) on every account surface — `GET /accounts`, single GET, `/accounts/{id}/balance`, MCP `describe`/`list_accounts`/`account_balance`, and the forecast's opening balance. The overlay returns an **addend** (`networth.holdings_addends`), not a total, and `net_worth_at` delegates to it. Same closed-account cutoff as decision 42. | Decision 42 fixed loan/property and left brokerage reporting a bare postings sum, so `account_balance` under-reported the very same account `net_worth` valued correctly — the identical confusion 42 was written to end, one account type over. An addend rather than a total because the postings basis differs per surface: the listings and the register headline overlay the LIVE sum, the point-in-time surfaces overlay the STORED running balance at a date, and forcing one basis on both would silently change the other's answer. `net_worth_at` delegating to the same function is what makes "brokerage market value at T" have one implementation instead of two that drift. The forecast moves onto the overlay but KEEPS the live basis: a future-dated pending row is not an `expected` row, so the event loop never sees it, and taking it out of the opening balance too would erase it from the projection — the reason the opening balance matches the register headline rather than `/balance`. |
| 51 | **Per-account balance history is a sampled read over the stored running balances; no new storage** (issue #198, 0.15.0, §3.5; extremes made end-of-day by decision 63): `core.sampling.sample_dates` (shared with `networth.series_sampled`) picks dates at the coarsest density that fits, then `balances.balance_series` resolves each with one `unnest` + `LATERAL` last-row-≤-d seek on the existing index; `networth.account_balance_series` branches ONCE on account type (valuation / postings+holdings / postings) and applies the close cutoff per DATE; `change_points` is the full per-CHANGE resolution behind `GET /accounts/{id}/balance/series`, capped at 5,000 with an explicit `truncated`. | Decision 37 already records the whole series — the gap was a read shape, not a data gap, which is the strongest argument 37 was right. §3.5's deferral of a per-account daily rollup is untouched: this adds no table and no second watermark, and the cost is O(points × log n) on an index that already exists. Extremes are computed over ALL rows rather than the sampled subset, which is what makes publishing a downsampled series honest — "low 1,842.10 on Jul 19" stays true in a 31-point series that never contains the 19th. Full resolution is per-transaction, not per-day, because that is the stored grain, it is what the register shows, and each point carries a `transaction_id` drill target (`purser://forecast/…` is daily only because the forecaster is a day-loop). The type branch is once-per-series rather than per-date because an account does not change how it is valued mid-window; the close cutoff is per-date because history before a close keeps its overlay. |
| 52 | **Token minting is admin-only** (issue #207, 0.15.x, §9): `POST /tokens` requires the `admin` scope; the scope-subset rule ("never grant beyond your own") is retired as the minting gate, and unknown-scope validation lives solely in `admin/service.create_token` (422). Agents receive tokens from the admin UI or the wizard's connect-agent step; the OpenClaw-skill self-bootstrap flow is retired with it. | The subset rule alone made a leaked token's blast radius unbounded in time: any live token — including read-only service credentials — could mint unlimited non-expiring clones at its own scope, and revoking the parent left the clones alive with nothing tying them back for cleanup (no lineage column; audit rows are a record, not a revocation tree). With multiple service tokens now deployed, admin-only minting closes the hole at the chokepoint instead of adding lineage machinery: the Tokens UI already runs as an admin session, so the human flow is unchanged, and cascade revocation becomes unnecessary because non-admin tokens can no longer have descendants. |
| 53 | **Manual imports are raw-first** (issue #127, migration 0023, §7): `raw_fetches` becomes the archive for every payload — `connection_id` nullable, `source` discriminator (`simplefin`\|`qif`\|`csv`), CHECK tying the two; `import_qif` archives the verbatim upload before any ledger write, skipping when an identical prior archive exists; the `{fmt}.import` audit row carries the `raw_fetch_id`. Ledger rows from manual imports keep `source_fetch_id` NULL. | §7's preamble promised raw-first "for both paths" and the QIF path silently didn't deliver (the honest-drift note this decision retires) — and guardrail 3 already stated the rule this codifies. Keeping `source_fetch_id` NULL is the load-bearing half of the design: PR-7's cutoff queries and the #175 review scope both read a non-NULL `source_fetch_id` as "feed row", so a 6,081-row Quicken import must not become 6,081 review items nor flip cutoff semantics — the archive link is content hash + audit trail, never a transactions FK. The archive dedups on content hash so re-running an import stays a no-op end to end, mirroring the ledger's idempotency rather than inventing a second convention. |
| 54 | **Fan-out is cursor-driven** (issue #219, migration 0024): `webhook_subscriptions.cursor_at` is a watermark over `events.at` — each `fan_out` pass scans only `at >= cursor_at` per subscription, advances the cursor to the newest event scanned, and inserts deliveries with ON CONFLICT DO NOTHING on the `(subscription_id, event_id)` unique; a new subscription's cursor defaults to now(), so it receives no historical backlog; the migration backfills existing subscriptions to their newest delivered event's `at`. | The anti-join over the full events table grew without bound and re-ran per subscription per pass, and a fresh subscription drowned in the entire event history as deliveries — replay is what `GET /events` (decision 12) exists for, so fan-out re-serving history was duplicated responsibility. The `>=` boundary plus DO NOTHING is deliberate: `events.at` is transaction time, so same-timestamp ties on the boundary are re-scanned next pass and deduped by the constraint — which simultaneously closes the IntegrityError race between concurrent passes without any locking. |
| 55 | **Schedule instances belong to the user; the rule owns only what the user has not touched** (issue #231, migration 0025, §4/§6): `schedules.dtstart` is persisted and anchors every expansion (`FREQ` allow-listed to DAILY or coarser; RFC `UNTIL=…Z` accepted); `transactions.occurrence_date` is the rule slot and the idempotency key across every status; `transactions.schedule_pinned_at` marks a token-bearing edit; a user skip (void) keeps its slot, a rule resync (edit/pause/end) voids-and-releases it; estimated schedules refresh live un-pinned instances; `next_due` is a cache refreshed from the instance write paths; `status` gains terminal `ended` + `ended_at` | `dtstart` was validated then dropped (#221), so anchor-sensitive rules silently anchored to row creation and the phase drifted; persisting it (rather than deleting the parameter, the other way #221 could go) is what detection v2 needs to propose "every other Friday from the last observed payday". Idempotency keyed on `date` made an instance date edit free the slot for a duplicate, so the slot needed its own column — and once slots exist, skip vs resync is the crux: both are voids, but a skip must never come back while a rule edit undone must be able to re-fill exactly the slots it released, hence a released slot is `NULL` rather than a second status. Pinning is the invariant that lets estimate refresh exist at all without a rule silently overwriting "this Citi payment is 8,067.37"; it is a timestamp, not a flag, so the audit trail says when the user took the row. `next_due` stays a column because three list surfaces order by it; deriving it on read would put a subquery under each. |
| 56 | **Recurring transfers are schedules with a counterparty, and matching sees every row through the perspective leg** (issue #232, migration 0026, §5/§6): `schedules.counterparty_account_id` (CHECK-exclusive with `category_path`); instances are two-leg expected transfers created through `ledger.create_transfer`; `estimate_basis=counterparty_balance` reads the counterparty's reported balance; the matcher's candidate pool is `origin IN (import, system)` OR any live two-leg row, `MatchInput` carries the leg on the account being matched plus the other real account, a shared counterparty scores as payee agreement, a two-leg expected is tried from each side, `unmatch` clones any posting shape, and `manual_match` views both rows through their shared account; MCP `search_transactions` shows a transfer's perspective leg and `counterparty` instead of nulls | The 30-day drivers on a checking account are transfers — card payments, loan payments, 529/IRA contributions — and they were invisible twice: detection and matching both filtered to `origin='import'` with exactly one real leg, so a card-payment schedule could never be detected and, once the bank rows auto-linked into a merge, could never be matched: the expected stayed "overdue", landed today in the forecast on top of the posted outflow already in the opening balance, and the projection double-counted every card. Modelling the transfer as a two-leg expected (not a flat outflow to a `transfers` category, which §3.2 deliberately does not have) keeps §3.3's invariant that a transfer is two real legs everywhere, makes the instance show up on both accounts' forecasts for free, and lets the matcher supersede it with the merge exactly as it supersedes a flat expected with an import row. "Perspective leg" is the one idea that makes one-leg imports and two-leg merges comparable without special cases: an amount only means something from an account's point of view, which is also why `search_transactions` returned nulls for transfers — it had no perspective. Origin cannot define the pool because a human-confirmed merge carries the human's origin; two real legs can, and it is the same structural test `is_transfer_shaped` already uses. `counterparty_balance` is deliberately the *reported* balance, not a statement balance Purser does not have: it is honest as an estimate, refreshes nightly, and the user overrides (pins) the instance when the statement says otherwise. |
| 57 | **Suggestions are a first-class entity, and "proposed" is a suggestion, not a schedule status** (issue #233, migration 0027, §3.1/§6/§10; the first further kind, `transfer_link`, is decision 67): `suggestions(kind, status open\|accepted\|rejected, fingerprint UNIQUE, source, detector, confidence, subject/counterparty ids, encrypted typed draft + evidence, snooze_until, seen_count, decision fields, reject_scope, result entity)`; detection and propose-scoped `create_schedule` upsert by fingerprint; `decide(accept\|edit_then_accept\|reject\|snooze)` is write scope and accept applies the draft through `create_schedule`; legacy `proposed`/`rejected` schedule rows migrate into suggestions and `schedules.status` is CHECKed to `active\|paused\|ended`; `schedule.detected` retired for `suggestion.created`/`suggestion.decided` | Purser already ran four bespoke confirm paths and a "proposed" schedule was a row with no evidence, no confidence, no snooze, and rejection memory only by accident (the rejected row happened to block re-detection by payee). Each detector added would have grown that linearly. A suggestion carries state the target object must not: what convinced Purser, how sure it is, when to ask again, and what the user said last time — and the fingerprint is what makes "never re-propose what I rejected" a property rather than a hope. The draft is typed and accept is a pure apply so the audit trail says exactly what was created from exactly what was shown; a re-derivation at accept time could silently create something else. Snooze is a date on purpose: expiry that auto-accepted would be a second, hidden auto-activation path, and the whole design rests on nothing that moves the forecast activating without a commit decision. The universal-`status=proposed` alternative (no table, a cross-entity read view) was weighed and loses exactly the four things — evidence, confidence, snooze, rejection memory — that keep an inbox from becoming spam. Scope this round is schedules only; transfer candidates and proposed matches keep their paths and fold in as later kinds (proposed matches did in decision 86 and transfer candidates in decision 102, as cards — their paths stay). |
| 58 | **The MCP server is built on standalone FastMCP 4, not the SDK-bundled class** (issue #255, §10): `purser.mcp._registry` imports `fastmcp.FastMCP`; `audited_tool` derives each widget tool's `outputSchema` from its `Annotated[CallToolResult, <TypedDict>]` return and validates `structuredContent` against it server-side before the result leaves the tool; `mount.py` builds `mcp.http_app(path="/", stateless_http=True)` behind the Bearer wrapper with FastMCP's Host/Origin request guard carrying the same allowlist as before; the FastAPI lifespan enters the MCP app's lifespan. The wire surface is unchanged: `/mcp/`, stateless, 38 tools with the same names/parameters/defaults, `ui://` and `purser://` resources, three-tier results. Tests drive the server with the SDK v2 client (`streamable_http_client` over `httpx2`) so interop with a plain SDK client stays proven. | MCP Python SDK v2 removed `mcp.server.fastmcp` (the FastMCP 1.0 class bundled in v1), and `mcp>=1.28.1` had no upper bound — the first lock refresh would have broken the server at import. Standalone FastMCP is where that class's features live and are maintained; it serves the handshake-era protocol ContextForge speaks and the sessionless 2026-07-28 era from one process. The SDK's own `MCPServer` would have been a second rewrite of the same layer; a `<2` cap alone only deferred the break. Standalone FastMCP infers no outputSchema from `Annotated[CallToolResult, X]` and does not validate `structuredContent` server-side (SDK v2 clients validate it client-side), so both moved into `audited_tool` to keep decision 41's "drift fails loudly" guarantee at the server. Known wire deltas: tool `meta` gains a `fastmcp` namespace; input schemas drop property titles and declare `additionalProperties: false` (ContextForge now rejects unknown arguments it used to pass). |
| 59 | **Password sign-in throttling is in-memory and per process — no DB table** (issue #212, §9): `admin.throttle.LoginThrottle`, one per app on `app.state`, counts failed `POST /auth/login` attempts per casefolded email and per client address (the ASGI peer, IPv6 grouped by /64); at 5 / 20 failures the next attempt is refused with `429` and `Retry-After` (integer delta-seconds) **before any password check**, for 30 s doubling per further failure to a 900 s cap; a refused attempt neither counts nor extends the lockout; attempts are charged on admission and refunded when the password verifies; success clears the email's count, never the address's; a count is forgotten after 3600 s with no failure and no lockout in force (measured from the lockout's end); five env-only `PURSER_LOGIN_*` knobs, `0` switching a limit off; the app parses no forwarding header, so uvicorn's `FORWARDED_ALLOW_IPS` is the only proxy trust list; failed and throttled attempts write unattributed `auth.login_failed` / `auth.login_throttled` change rows carrying the email as entered and the address, never the password. | A throttle only has to take an online guesser's throughput away, and that survives losing its state: a restart hands back at most one fresh budget (5 guesses per email), and a restart loop is its own alarm. A DB table would make every failure — and, under a flood, every refused attempt — a counter write on the hottest unauthenticated path, and add a migration, a cleanup job and row-lock contention, all for state whose loss is harmless. The price is per-replica counts: under Helm with `api.replicas` > 1 each replica allows its own budget, so N replicas allow N times the guesses; the documented deployments run one API process, and a multi-replica default is the trigger to move the counts into shared storage. Charging on admission closes the check-then-act race: argon2 verification is slow by design, so counting only completed failures would let a burst as wide as the threadpool (40 by default) through at every lockout expiry — 40 times the cap's rate. Refusing before the password check is what makes a lockout real (no oracle while blocked) and sheds the argon2 cost of a flood; `Retry-After` in whole seconds is the RFC 9110 form browsers and agents honour directly. Success leaves the address count alone so one valid credential cannot launder a spray across other accounts, and the quiet period runs from the lockout's end so a capped lockout is never forgotten the moment it lapses. The app trusts no forwarding header of its own: uvicorn's proxy-header middleware already rewrites the ASGI client for trusted peers only, and a second parser would either duplicate that list or believe a header any client can forge — so behind a proxy uvicorn does not trust, the per-address limit degrades to instance-wide (documented) instead of becoming bypassable. The audit rows are change rows beside the existing `auth.login` rather than call rows, so the middleware's no-principal-no-row rule stays exact and the rows age out with the rest of the trail. |
| 60 | **Manual imports honour the file's cleared flag, and Quicken reminders are not history** (issue #249, §4/§7.2): a Quicken CSV row whose `Scheduled` column is marked is filtered before hashing into `skipped_scheduled` — never imported, never half a transfer, outside the dedup identity, counted identically by preview and commit; the cleared flag (QIF `C`: `*`/`c` cleared, `X`/`R` reconciled; the CSV `Clr`/`Cleared` column) is honoured **per file account**, an account with no marks at all reading as all-cleared; cleared rows land `posted`, uncleared rows land **`expected`** (origin `import`, no schedule, counted `uncleared`); a two-leg transfer is expected only when no leg the file carries is cleared, a split one-leg flat follows its own leg, and opening balances always post; status stays out of the content hash, so re-import remains a no-op; a later file that **marks** such a row cleared posts it in place (#310: audited `transaction.posted` with reason `cleared_in_file`, counted `promoted` in preview and commit — a bucket, per leg for a transfer, creation's transfer rule) unless it is a schedule instance or a feed row or touches a closed or feed-connected account; a CSV without a cleared column carries no marks. No migration and no matcher, reconcile, review-scope or balance change. | A Quicken register import landed future reminder rows and never-cleared rows as `posted`, and the post-sync drift check (§7.3) — posted/pending ledger vs the bank's reported balance — could only report the difference after the fact. Reminders are the register's view of the future, not history; turning them into suggestions (§6) is a separate decision, so this round skips them and keeps the count visible in the preview. `expected` is the only status that is true for an uncleared row: `posted` claims the bank has it (the bug), and `pending` collides with the feed's vanished-pending sweep (`feed/reconcile.py`), which voids every `origin='import'` pending dated in a sync window that the fetch no longer lists without asking which source the row came from — the next sync of a connected account would void every uncleared file row. As `expected` the row behaves exactly like a schedule instance: outside the balances (so drift compares like with like), in the forecast (an outstanding check is money already committed; overdue lands on day 0), aged by `bill.late`, and superseded by the matcher when the posted bank row arrives — and manual expected rows without a schedule were already a supported shape, which is why no consumer had to change. The per-account no-marks rule exists because an absent mark is ambiguous: bank-generated files never mark rows and Quicken leaves never-reconciled accounts (cash) unmarked, so reading blank literally would turn those accounts' whole history into forecast items. A transfer posts when any leg is cleared because the alternative strands the cleared side — before the feed's start there is no bank row to match, so that balance would stay short for good — whereas a posted transfer only runs ahead on the uncleared side until its bank row is absorbed (§5). Promotion (#310) closes what the first cut left as a residual: status is not identity, so a later export in which a row had since cleared deduped against the expected row, and on an account without a feed nothing ever settled it — the user had to post or void it by hand. The identity match is exact and the newer file is the evidence, so the row is posted in place, never duplicated. Only an explicit mark counts: an unmarked account is cleared by convention, and a narrow export holding only an account's still-uncleared rows reads as unmarked, so taking the convention as evidence would post the very rows #249 kept out of the balance. Feed-connected accounts are left to the matcher because the bank's own row arrives there: the matcher supersedes the expected row with it, and a promoted row would sit beside it as a second posted copy of one bank line. |
| 61 | *(amended by 141: the adjustment needs review until it is recategorized or split away from `expenses.reconciliation_adjustments`, or accepted — `adjustment_accepted_at`/`_by`, migration 0065)* **Account reconciliation is an audited claim whose marker is re-checked on every read** (issue #268, migration 0028, §3.7): `account_reconciliations(account_id, as_of, basis posted\|pending_inclusive, target_balance, adjustment, adjustment_tx_id NULL iff adjustment = 0)`, UNIQUE `(account_id, as_of)`, plus `accounts.reconciled_through`; input `statement_balance` in statement convention (liabilities negated into ledger sign); one system-origin adjustment to `expenses.reconciliation_adjustments` (none when the ledger already matches — the clean reconcile is recorded too), in the review set and excluded from the matcher's pool; `dry_run` is the same code path stopping before writes; future dates 422; the account row is locked `FOR NO KEY UPDATE`; every read that serves the marker re-checks the latest claim live (`in_balance`, `difference`); repeating a claim is `created: false` while it holds and 409 `reconciliation_moved` once the ledger has moved; `account.reconciled` event | The first cut (#252, PR #253) posted the plug and advanced a marker that nothing read again, so a backdated import, edit or purge-and-replay moved a reconciled balance with no trace, and an exact retry answered 200 — the one moment the drift was in front of the caller, it was hidden. Storing the target and recomputing on read is what makes the marker honest without a trigger on every ledger write: the check is one batched sum over the same chain heads the register uses, so it cannot disagree with the balance a person sees, and nothing is rewritten behind their back. The first cut also refused the most common case — a statement that already matches — only because `adjustment_tx_id` was `NOT NULL UNIQUE`; a nullable column with a shape CHECK records it. It compared a pending-inclusive balance against statements that usually report posted (a −30 hold plus a 100.00 statement posted a +30 plug), hence an explicit basis per claim, the two bases §7.3 already distinguishes. It took a ledger-signed figure, so a card statement's positive amount owed committed a ~2x plug outside the review set, hence statement convention, a dry run and a system origin. One claim per date rather than per (date, basis): a second basis's adjustment is a posted row that moves the first claim's balance too, and "the latest reconciliation" must be unambiguous for the read check. The lock is `FOR NO KEY UPDATE` because a `FOR UPDATE` row lock conflicts with the `KEY SHARE` lock every posting insert's FK check takes, which deadlocks a sync holding the balance watermark against a reconcile waiting for it. Future dates are refused because the marker only moves forward: a far-future claim would block every real statement date before it. |
| 62 | **A split loan payment is one transaction: the exact cash leg, the exact principal leg, and one balancing interest/fee posting — and a row is a transfer only when its postings are a shape Purser creates** (issue #269, §3.3/§5): `confirm_transfer` (REST + MCP, write scope) takes an optional `remainder_category`; with it, unequal bank legs merge through `ledger.create_split_transfer` / `core.expand_split_transfer` into three postings whose category leg is `−(cash + principal)`; bounds `0 < principal < \|cash\|` are strict (equal → ordinary transfer, larger → refused, both 422); the category must be a `category_expense` other than the uncategorized placeholder; explicit-only (a token-less caller is refused, no automatic path produces one); audit and `transfer.confirmed` carry `remainder` / `remainder_category` on splits only; unlink restores both originals and the account purge unlinks splits first; `core.transfer_shape` (PLAIN \| SPLIT \| none) is the one classifier behind `is_transfer`, MCP `counterparty`, unlink, conversions and the purge; the flat view adds `remainder_amount`, MCP rows `remainder`, and the register shows the remainder under the counterparty | A loan payment's bank legs never cancel — checking pays principal plus interest, the loan shows principal — so an opposite-amounts-only confirm left both rows unlinkable, and the obvious repair (post the full payment to the loan, then book interest out of it) writes a liability number no bank reported, so the loan register stops mirroring its bank line for line. Keeping both bank legs exact and letting the category absorb the difference is the only shape where every real-account posting is something a bank said, and zero-sum then holds by construction rather than by a check. Bounds are the whole safety story: without them a −50.00 leg against +650.12 booked −600.12 of "interest", and because a merge is balance-neutral on the bank accounts, §7.3's drift check cannot catch a wrong one — hence explicit-only and write scope, as for every merge a human names (decision 49). Classification moves from leg counts to shapes because #245's multi-posting templates will write rows with two real accounts and several categories: "two real legs" would call a paycheck a transfer and hide its deductions behind `[account]`, so only the shapes Purser itself writes qualify, and everything else is shown as what it is. The matcher keeps its structural "two real legs" pool (decision 56) on purpose: a loan-payment schedule must settle against the split through the cash leg. |
| 63 | *(amended by 129: a brokerage or loan account ranks its reported balance, over its snapshot or valuation days too)* **Balance-history extremes are end-of-day; intra-day ordering never creates one** (issue #272, §3.5/§10; amends 51): `balances.window_extremes` ranks the END-OF-DAY balance of every date with activity in the window — the date's last stored row in decision 37's total order (`DISTINCT ON (date)` over the in-effect order), which is exactly the value `balance_series` reports for that date — and returns the min and max, earliest date on a tie, null only when the window holds no activity. That is what MCP `balance_history` reports as `low`/`high`, and so the low its headline names and the balance-history widget marks. The per-change resolution (`change_points` behind `GET /accounts/{id}/balance/series` and `purser://balance-history/…`) keeps every intra-day row unchanged. | Within one day the store orders rows by when they were recorded (`created_at`, then the id), not by when the bank processed them, so ranking per-transaction balances reported bookkeeping order as history: a paycheck imported as a gross pay line ahead of its same-day withholding and deductions showed a high the account never closed at, and a duplicate charge ahead of its same-day reversal showed a low it never closed at either. End-of-day is the grain the sampled series already speaks — every point is a date's closing balance — and the grain `forecast_balance` already uses for its projected low, so an extreme is now always a value the daily line actually passes through and history and forecast agree on what a low is. Decision 51's guarantee is kept: every active day is ranked, not only the sampled ones, so downsampling still cannot hide an extreme. The intra-day steps stay where they are honest — the full per-change series, where each point carries its own drill target. |
| 64 | **The drift basis is a per-account property learned from sync history, not a per-sync smaller-\|delta\| pick** (issue #283, §7.3): over the account's last 20 observations (this sync plus the newest 19 `connection.sync` rows), the basis whose delta (reported minus that ledger sum, recomputed from the stored `reported`/`posted`/`pending`) changed on fewer consecutive-sync steps wins; equal counts keep the previous observation's `basis`; none recorded → smaller \|delta\|, tie → pending-inclusive; the choice is recorded as `basis` on every observation block (no schema change); cleanliness stays either-basis; the event's `mode`, `whats_new` drift lines (`basis`, present only when recorded) and `GET /connections/{id}/discovered` (`drift_basis`) report it; a per-account pin is deferred (it needs an `accounts` column; added by decision 83) | Found in the #208 investigation: a card issuer whose balance leaves pendings out held a constant posted-only gap across hundreds of syncs, but the per-sync rule picked pending-inclusive whenever the pending total made that delta smaller, so the reported delta moved with every pending charge and opened a new `balance.drift` episode each time. Whether a bank counts pendings is a property of the bank, so it belongs to the account and is learned from history the audit memory already keeps — decided on the first sync after upgrade, no migration. Stability is counted in changes, not distinct values, because changes are what open episodes (a recurring hold that comes and goes has two values but a change every sync). Ties defer to the previous basis so the label never flips without evidence; either-basis cleanliness means a basis guess can never manufacture a drift on an account whose other basis matches. |
| 65 | **A transfer schedule's instance is a pair signal, and a settlement follows its bank line into a merge** (issue #270, §4/§5/§6; amends 56): an instance of an active schedule with a `counterparty_account_id` **covers** a pair when it names the same two accounts in the same direction, exactly the pair's amount, and both legs sit inside the ±3-day transfer window of its date; it then replaces the name-signal test in the standard stage's pair phase of `transfers.plan_auto_links` like a `transfer_link` rule (absorption and decision 66's widened stage unchanged), vouching while open or for a pair holding the row that settles it; `transfer.auto_linked` and its audit row carry `signal` — `rule:<id>`, `name` or `schedule:<schedule_id>`, the first that applies, so a covering declaration is credited first as in the absorb phase and the projected count — and a merge an open instance covers, in either stage, settles it at once through the ordinary matcher. A one-sided bank row whose live match (proposed or confirmed) is to a plain expected transfer, on one of its sides in the same direction, is **held**: it stays in the one pairing pool (`matching.transfer_pool` — both pair phases of the plan and so `project_links`, transfer candidates, and the conversion counterpart) but pairs only with a row on that expected's other account and never with another held row (`MatchInput.pair_account_id`, checked inside `detect_transfer_pairs` beside decision 66's per-pair window), and it is never absorbed. `_merge_transfer_pair` carries the originals' matches on every path: a confirmed match the merge covers moves to it (`posted_id` and the expected's `superseded_by`, audited `match.carry`), a proposal is rescinded and its expected re-matched at once, any other confirmed match stays as decided. Unlink resurrects only merged/absorbed originals — never an expected the transfer settles — and releases what a voided merge settled (`matching.release_settlement`, the body of `unmatch`); `has_linked_originals` and the register's linked flag use the same test. `schedules.matched_actuals` reads one amount per settling row, from the schedule account's side. No schema change. | The nightly job matches before it links, so when the two bank legs of a scheduled transfer post on different days — about half of real linked transfers post 1–3 days apart — the first leg was proposed (exact amount and date alone score 0.55) or auto-matched against the two-leg instance, matched rows left the transfer pool, and the counterpart never linked: the review of #253 reproduced 6/20 + 6/21 legs → 0 links, 0 candidates, leaving the far side as income or spending. Making the matcher wait for both legs would need a clock and a guess about whether the far side has a feed at all (a 529 without one is settled by its single leg for good), so matching stays greedy — decision 56's "a one-leg import may settle a two-leg instance" — and pairing learns to see held legs instead; that is order-independent: whichever leg arrives first and whenever the matcher runs, the pair links once both are present. Moving a confirmed match rather than unmatch-and-rematch keeps one settlement per slot ("settled exactly once"), and once the merge is matched no second expected can claim it; a proposal is re-decided by the matcher rather than special-cased. The pair constraint lives inside the greedy loop for #173's reason — a post-filter silently loses the true counterpart. Unlike a `transfer_link` rule the schedule signal needs no activation gate: it cannot sweep history, because open instances exist only on the horizon or overdue, a settled one vouches only for the row that settled it, and each vouches once. Exact amount keeps estimated instances out (their bank amount differs); those link by name, by rule, or by confirm. The schedule signal keeps the ±3-day window; decision 66 widens declared pairs only. Unlinking a settled merge used to resurrect the instance as a posted transfer, a phantom second copy of the money that also defeated the pair's suppression; a void row settles nothing, so the instance is due again. And a merged settlement has two real legs: reading both fed an estimate an opposite pair per payment — `last` could flip a transfer's direction and a rolling average fell to zero, which stops materialization. |
| 66 | **A `transfer_link` rule sets the date window of the pair it declares — and only that pair — and a widened window acts in a second stage that never changes what the standard window decides** (issue #210, migration 0029, §3.1/§5/§10; amends 46): `rules.window_days` (INTEGER; NULL = the global ±3-day `TRANSFER_WINDOW_DAYS`, else 0–14 = `TRANSFER_WINDOW_MAX_DAYS`; `transfer_link` only — the service refuses anything else with a `RuleError`, 422 at REST (a strict integer) and an error at MCP, and the `rules_window_shape` CHECK stands behind both) is the most days apart the declared pair's two legs may post and still link; it composes with `amount_exact`/`effective_from`, and overlapping rules on one pair take the widest window. `auto_link_pass` executes one planner, `transfers.plan_auto_links`: the absorb and pair phases first run over ±3 days exactly as before (a declared pair links there without a name signal only when its rule's window covers the gap, so 0–2 narrows the pair), then a widened rule pairs its accounts farther apart among the rows the standard stage left without any partner, and absorbs only into open legs it left unclaimed; the pool is ordered (date, created_at, id). The activation confirm counts that same plan with the rule declared first — every merge and absorb it justifies — so the projected count is the linked count; `preview_rule` (`pair_accounts`) and `POST /rules/preview` (`pair_account_a`/`pair_account_b`) return that count and a sample before a rule exists. An active `transfer_link` rule's pairing scope (pair, `amount_exact`, `effective_from`, `window_days`) is frozen: an edit is refused until the rule is disabled, and re-activating re-confirms. The rule's audit rows carry its `window_days`. | Option 1 of #210, the preference of #174's implementation-input comment: a declared pair is a user-declared boundary — the argument that already dropped the signal requirement — and a window on it is as deterministic and auditable as the pair itself; the motivating monthly card autopay posted its legs four days apart, and a declaration that still leaves it unlinked reads as a broken rule. Option 2 (state the fixed window) kept the window as the bound on a false pairing, but that bound belongs with the declaration, which the activation confirm already guards. The cap is 14 days: two calendar weeks covers slow ACH and holiday settlement, and it is at most half the shortest month, so a monthly pair's leg can be in window of only one occurrence of its counterpart; past that, an exact-amount pairing no longer identifies a transfer and becomes a judgement call, which belongs to an explicit `confirm_transfer`. Two stages rather than one wider greedy pass: in a single pass a declared row up to 14 days away could take an out-row that the standard window links by name signal to a same-day counterpart, so the global window would no longer be unchanged for everything else; restricted to the rows a pass leaves without any partner, a widened window only adds links to that pass. Counting through the pass's own plan rather than a parallel re-implementation keeps preview = commit as the selection grows — decision 46's projection counted merges only, while a declared pair also absorbs. Freezing an active rule closes the route around the confirm (activate at 3 days, then widen to 14). |
| 67 | **A manual transfer confirm proposes a payee-scoped `transfer_link` rule in the suggestions inbox; Purser keeps no hidden memory of confirmed transfers** (issue #271, migration 0030, §3.1/§5/§6/§10; amends 46 and 57): an ordinary `confirm_transfer` (REST and MCP — a split proposes nothing) upserts ONE suggestion of the new kind `transfer_link` (`source = confirm`, no confidence), fingerprinted on the unordered account pair plus the scope payee — the outgoing row's payee, else the incoming one's, resolved through its aliases; no payee, no suggestion — so repeat confirms refresh one open row (`seen_count`; evidence = the confirmed pairs) and the confirm response carries its `suggestion_id`. Its typed `TransferLinkDraft` is the rule: the pair, `payee_id`, and `amount_exact`/`window_days`/`effective_from` unset unless edited (the only editable fields). `rules.payee_scope_id` (`transfer_link` only, CHECK `rules_payee_scope_shape`) narrows a declared pair to rows where either leg's payee is in the scope payee's **alias group**, resolved when the rule loads; it is part of the frozen pairing scope, the activation projection and the rule's audit shape, and `RuleOut`/`list_rules` show it as `payee_scope`. `suggestions.decide` dispatches on `kind` with a typed draft per kind (`ScheduleDraft`, `TransferLinkDraft`): a `transfer_link` accept creates the rule as a **draft** through `rules.create` and returns `project_links` for it — it activates only through `rules.set_state` with that count confirmed. Rejection is remembered (`exact` = the pair and payee group, `counterparty` = the pair, any payee), compared by alias group so a later rename cannot reopen it; a `transfer_link` rule on the pair covering that payee group (draft, active or disabled; archived is deleted) suppresses a proposal; snooze is a date. Unlink touches neither suggestion nor rule. The deprecated schedule wrappers decide schedule suggestions only; forecast coverage and `list_recurring` count schedule suggestions only. | Review D of #253: the hidden `transfer_payee_memory` learned from one confirm, applied retroactively through the nightly sweep without decision 46's projected-count gate (which exists because a merge is balance-neutral and §7.3 cannot see a bad one), was never unlearned on unlink, and stopped matching once a rename changed the payee. A suggestion is visible, reversible and gated: nothing links until a human accepts the draft and confirms its projected count, a rejection is durable, and an unlink has nothing to unlearn. Rules stay the only automatic mapping (decision 46) — the inbox only proposes one. The scope is a payee id matched by alias group, not a text predicate: payee identity is already the blind-indexed entity that rename aliasing consolidates, and a predicate on the raw descriptor stops matching rows a rename rewrote. Its reach is aliasing's: a payee is merged only by a rename's apply-history, which sees live rows, so a payee found only on merged transfer originals, or renamed only going forward, keeps its own group — a confirm under the new name then proposes a rule for it (§14). One payee rather than both legs' keeps the fingerprint a single identity, and either leg may carry it. A whole-pair rule from one confirm would be the broad claim the review objected to, so a payee-less pair proposes nothing; an unordered fingerprint follows the unordered rule it drafts. `amount_exact` starts unset because one confirm says who a transfer is with, not how much it will be. Proposed matches are cards since decision 86, and transfer candidates since decision 102 (#246 phase 2). |
| 68 | **Identical rows in one payload are distinct identities: an occurrence ordinal joins the content hash** (issue #275, §7.1/§7.2): within one payload — one account's rows in a SimpleFIN fetch, one QIF/CSV file — the n-th row whose occurrence-1 hash equals an earlier row's is occurrence n, hashed with `#n` appended to the canonical string (`core.occurrence_part`; the abs()-based transfer hash takes the same suffix); occurrence 1 appends nothing, so no stored hash changes and nothing is migrated; rows are numbered in the order the importers already claimed hashes — the feed per account in payload order, pending or not; files with flat rows and opening balances on one count, each file account's k-th leg of one transfer identity joining transfer k, and a leg's flat hash counted among its own transfer's legs only; the feed's import loop and its vanished-pending sweep read one per-payload hash list; the masked-reference guard (decision 44) is unchanged. No new count, field or migration. | Two identical same-day charges from one merchant are ordinary (two coffees, two fares), and content identity merged them: the #208 investigation found live card accounts short by exactly such charges, and a replay could not bring them back because it re-imports with the same hashes. An ordinal keeps identity content-derived — SimpleFIN ids are unstable (§7.1) — and numbering within a payload is what keeps overlapping windows idempotent: identical rows share a date, so a fetch carries all of them or, cut mid-day, a prefix whose ordinals already exist, and per identity the ledger converges on the largest count any one payload carried. Occurrence 1 hashing exactly as before is the compatibility contract: the first sync after upgrade re-fetches its 7-day overlap and must land on the stored hashes, so the only change it makes is the dropped twins inside that window. Older dropped twins are not recovered automatically: a replay of the archive would land them, but it would land old fetches' pending twins as well, and a replay never sweeps pendings (`window_start=None`), so that recovery stays a deliberate per-account fix (#208). Numbering follows the old claim order so the row that already holds the unqualified hash keeps it. That is also why a leg's flat hash is not counted across transfers: which transfer claimed the unqualified hash depended on file layout and on which transfers split, so a wider count could renumber a leg whose one-leg row already exists. A same-day round trip between two accounts becomes two transfers for the same reason two coffees become two rows — the transfer hash ignores direction to stay inversion-neutral (decision 35), so the way back used to merge into the way there. Residual: when identical rows in one fetch differ in pending status and the bank reorders them between fetches, the sweep can void the pending early, superseded by its posted twin (same balance); a pending that posts under an unchanged identity is #282's. |
| 69 | **A settlement follows its bank row through the pending lifecycle, and an estimate learns only from posted chain heads** (issue #273, §4/§5/§6; no schema change): the reconciler captures the live match on a pending BEFORE voiding it (`reconcile.void_pending`), then `matching.settle_voided_pending` carries a confirmed match to the posted successor when no other confirmed match holds it (`matches.posted_id` and the expected's `superseded_by`, `match.carry` with reason `pending_posted`; a proposal on the successor yields and is re-decided at once), rescinds a proposal (`match.rescind`, re-decided at once when the pending posted), or releases the confirmed match through decision 65's `release_settlement` (`match.unmatch` with reason `pending_vanished`/`successor_matched`; `keep_pin` carries the instance's pin onto the clone); `matched_actuals` follows each confirmed match's bank row to its lineage head (`superseded_by`, then the `reverses_id` correction chain, walked set-wise), counts only a `posted` head, reads it as one amount from the schedule account's side (decision 65) and counts a head two matches reach once; the estimate probe brackets the carry, so `recurring.price_changed` fires when the posted amount lands, and it brackets a manual pending → posted transition the same way (#330) and a transfer absorb — `transfers._absorb_row`, shared by the auto-link pass and an explicit conversion, probes the transfer and the absorbed row together (#343); a manual void of a matched pending (`transition_status` pending → void) settles its match the same way with no successor — a proposal rescinded and not re-decided, a confirmed match released with `keep_pin` — with reason `pending_voided` and the voiding token as actor (`settle_voided_pending(actor_token_id=, reason=)`, #343) | The matcher pairs expecteds with pending rows, but the reconciler voided a vanished pending without looking at its match: the instance stayed void, "settled" by a dead row, so the bill never came back, never went late and stayed out of every forecast — a dropped payment read as a paid bill. `matched_actuals` meanwhile summed whatever row a match named, whatever its status: a voided pending still fed the estimate, a pending's provisional amount moved it, and a superseded or corrected row was read instead of its successor or replacement. Carrying keeps a settled bill settled with no human step when the bank merely rehashed the row — the same rule decision 65 applies when a merge consumes a matched row; releasing rather than resurrecting keeps void terminal and lets the next matching pass find the real posting (a tip, a different amount) through the normal tiers, and the release goes through the one `release_settlement` that unmatch and unlink share. The pin is kept on these paths because nothing the user decided about the instance changed: the feed's release is automatic, and a manual void is a decision about the bank row — refusing it until the match is undone would make the person do by hand what the feed does on its own. An absorb moves a head exactly as a manual post does, so it takes the same probe. Following lineage rather than filtering on the named row matters because post-sync categorization corrects every posted feed row that lands uncategorized (a reversal plus a replacement): a filter would have dropped each of those actuals. |
| 70 | **Every open pending is re-checked on every sync, and the bank posting a pending under its own identity supersedes it** (issue #282, §4/§7.1; no schema change): the live fetch starts at min(resync overlap, oldest open import pending on the connection's accounts − `PENDING_MATCH_WINDOW_DAYS`; postings-balance accounts only since decision 74), never before `today − BRIDGE_MAX_RANGE_DAYS` (an older pending widens nothing and is left as it is); the reconciler pairs a vanished pending with its posted successor (same account, exact amount, ±7 days) where only another feed pending's `superseded_by` counts as a claim; a posted payload row whose identity — the occurrence-qualified hash `_row_hashes` gives it (decision 68) — an open import pending on the same account holds moves the hash to a new posted row and supersedes the pending via the same `void_pending` path (audit `identity_moved`, match follows per decision 69) on every import path; `pending.vanished` feeds a `whats_new` section `pendings_vanished` (count, material lines largest first, cap 3); a vanished void is never revived | Found in the #208 investigation: the feed re-fetched only the last 7 days, so a pending older than that was never looked at again — card accounts carried pendings for weeks after the bank had posted or dropped them, double-counting against their posted rows. Some posted rows never landed at all: one dated before the overlap was never fetched, and one whose date, amount and description equalled its pending's was skipped as a duplicate of that pending — which the reconciler then voided as vanished, losing a refund. Widening the one live fetch is budget-neutral (a second fetch would break the hourly preset's 24/day), lasts only while an old pending is open on a postings-balance account, and is bounded so a pending the bridge can no longer serve cannot make every sync maximal. The account scope is decision 74's: a brokerage feed that lists every fund purchase as pending forever made the widening permanent, so every sync archived a maximal payload and re-fetched a 90-day tail in which a re-described posted row landed as a duplicate. Moving the identity instead of promoting the pending in place keeps ONE pending→posted shape (a new posted row with the bank's values, the pending superseded) whatever the hash does, so posted amount wins and matches re-point the same way. The claim check was over-broad: a bill matched to the posted row also points `superseded_by` at it, and that hid the successor of a pending the bank had in fact posted. Reviving a vanished void on a later sighting was rejected: void is terminal, and a revival would race the manual repairs of already-lost rows; the digest line is how such a row is noticed. |
| 71 | **A valuation is stored in ledger sign, and a positive figure on a liability is refused, never guessed** (issue #276, §8): `networth.record_valuation` — the one write path for manual valuations (REST `POST /accounts/{id}/valuations`, and MCP `record_valuation` since decision 73) — takes `convention` = `ledger` (default) \| `statement`; `statement` is the figure as printed, converted by reconciliation's own `to_ledger_sign` over its `LIABILITY_TYPES` (`credit_card`, `loan` negated, every other type unchanged); in `ledger`, a positive value on a liability is 422 with a hint naming both corrections (the negative figure, or the same figure with `convention: "statement"`); zero and every asset figure pass unchanged; the stored row, the response, the audit row and the `valuation.recorded` event carry the ledger-sign figure. The SimpleFIN path is unchanged: it stores the feed's reported balance, already in ledger sign (§7.3). | Every reader of `valuations.value` — `net_worth_at`, the decision-42 overlay on every account surface, the per-account balance series, and the pay-in-full schedule basis, which counts only a negative balance as owed — assumes ledger sign, so `+250000` on a mortgage silently made it an asset and stopped its pay-in-full instances. Reconciliation (decision 61) takes statement convention as its only input because a statement figure is all it ever receives; this endpoint shipped in ledger sign and callers already send negative liability figures, so switching its default to the statement convention would flip each of them into the same bug in reverse, silently. Refusing only the ambiguous case — a positive liability figure with no convention named — keeps those callers working, gives a statement figure an explicit path converted by the very function reconciliation uses (so one statement means one ledger figure everywhere), and never guesses a sign. A negative statement figure on a liability is a credit balance and is stored positive, exactly as a reconciliation reads it. |
| 72 | **Retired-origin rows are purged by creation batch, and a real account moves with its subtree** (issue #284, §3.4/§7; extends decisions 34/45): `purser admin purge-retired-rows <account>` lists the account's `origin='import'` rows with no `source_fetch_id` grouped by `created_at`, each batch labelled with the change-audit actions recorded at that instant; `--batch <created_at>` (repeatable) previews counts and a sample; `--apply` voids `expected`/`pending` rows through `transition_status` (system actor), hard-deletes `posted` rows through the shared guarded delete and leaves `void` rows; a live match or a live transfer holding a batch row refuses unless `--unlink` (proposals rejected, confirmed matches unmatched, transfers unlinked and the resurrected clone purged by the content hash that moved to it); corrected rows, rows posting to another real account and corrected transfers always refuse; preview, plan and executed counts must agree or nothing commits; audited `account.purge_retired_rows`, evented `account.retired_rows_purged`. The shared guarded delete (delete-account, purge-feed-rows, this command) removes a deleted row's review marks first. `PATCH /accounts/{id}` takes `path`: validated by `validate_path` (#214), the subtree re-rooted through a staging root with relative paths kept and `parent_id` re-derived, 409 when any account outside the subtree sits at or under the destination, 422 for a destination under a category root, a move under itself or a subtree holding a category; open suggestion drafts re-pointed; write scope; audited `account.move`, evented `account.moved`; no balance mark. | **Batches.** `origin='import'` with a NULL source matches every QIF/CSV row too (decision 53 keeps theirs NULL on purpose), and the Direct rows carry no other marker — 0010 purged the captures that would have named them. A transaction timestamp is the one structural identity a batch has: every row an import committed shares it and no other import does. Listing batches with their audit actions makes "which rows are these" an operator decision taken against evidence, not a heuristic deciding for them (decision 40's stance). **Removal follows the ledger's rules:** a pending row is freely editable, so the normal void path suffices and keeps lineage; a posted row has no void path (§4), and a duplicate that must go is decision 34's case for the guarded delete; a void row already moves no money. **Links are undone explicitly or not at all** — the unlink-first precedent of decisions 34/45: a match or a merge records a decision about the row, and undoing it has a defined result (the bill is expected again; the counterpart's bank line returns to its account). A correction cannot be undone that way: its reversal negates the original, so deleting the original alone would leave a standalone reversal unbalancing the account, and whether the replacement is also a duplicate is a judgement the tool must not make — so it refuses and names the rows. **Review marks:** migration 0021 backfilled a mark onto every row that existed and the foreign key has no cascade, so the guarded delete failed on every reviewed row — every row older than 0.14 among them; a mark is an annotation about a row (decision 47) and goes with it. **Moves.** A path is a label in a tree while the ledger stores ids, so a move is a relabel: no history or balance changes, hence no mark. The one semantic boundary in the tree is the category roots — `<@` reads there (category rollups, the register's category filter; spending summaries already filter `is_virtual`) would count a real account's postings as category totals. Real roots carry none: net worth classifies by sign and behaviour keys off `type`, so `assets` ↔ `liabilities` is allowed — it is exactly #284's repair, a card at the ltree root moving under `liabilities.`. An occupied destination is a state conflict (409, like decision 61's); requiring an empty destination subtree means a move never silently adopts other accounts as children. Categories stay fixed because schedule templates store their paths (§3.2). The staging root exists because `accounts_path_uniq` is checked row by row. Open suggestion drafts are the one place a real account's path is stored as live input; without the re-point an accept would miss the account or land on whatever later took the old path. |
| 73 | **Agents record valuations through MCP `record_valuation`, on the one write path** (issue #323, §8/§10; amends 71's "no MCP tool writes valuations"): a write-scoped tool (`audited_tool(scope="commit")`, so a call row `mcp.record_valuation` joins the service's `valuation.create` change row and `valuation.recorded` event under one request id) taking `account` (UUID or path), `as_of` (ISO date), `value` (decimal string) and `convention` = `ledger` (default) \| `statement`; it calls `networth.record_valuation` with `source='manual'`, so decision 71's sign rule and its refusal reach the agent word for word; the service now also refuses a value with more than 4 decimal places or outside NUMERIC(20,4) (`value has more than 4 decimal places`, `value is out of range`), which REST's request model already refused before it; the answer carries the stored ledger-sign figure; no `source` parameter and no net-worth watermark kick. The reconcile how-to's loan advice, and reconciliation's own refusal of a loan or property account, name the tool. | `how-to/reconcile-an-account.md` tells agents that loan and property balances are valuations, which reconciliation cannot set, and to record a valuation instead, but only REST could, so an agent following its own guide had no move left except a balance-adjusting transaction, which a loan's valuation overlay hides (decision 42). A tool on the existing write path, rather than rewording the how-to into "ask a human", keeps the advice true for agents and humans alike, and adds no second implementation of the sign rule. Commit, not propose: a valuation has no pending state or review queue — it replaces the account's balance on every surface and in net worth the moment it lands — so a propose-scoped write would have nowhere safe to land, exactly like `reconcile_account`. `statement` exists because agents read figures off statements, and reusing decision 71's conversion means one statement figure becomes one ledger figure whether it is reconciled or valued. The checks moved into the service because MCP takes a decimal string with no request model: Postgres would have rounded a fifth decimal place away silently (guardrail 1) and overflowed into a raw SQL error. `source` stays `manual`: `api` is the feed's, and a `source='statement'` parameter beside `convention='statement'` invites confusing provenance with sign. No watermark kick, like every MCP write: stored net-worth rows at or after the dirty cursor are never served, so readers compute live until the nightly job re-materializes (§8). |
| 74 | **Only postings-balance accounts widen a sync, and the widened tail skips re-described copies of rows the ledger holds** (issue #331, §4/§7.1/§7.3; amends decision 70; no schema change): `_open_pendings_start` counts only open import pendings on checking, savings, cash and credit-card accounts (`drift.ELIGIBLE_TYPES`, the drift check's postings-balance set); `import_fetch(tail_before=…)` starts a payload's tail: the sync passes the start its resync overlap would have had, to the live fetch and its gap windows, and every other import of a fetch (backfill, map re-import, replay) takes `fetched_at − RESYNC_OVERLAP_DAYS`; a posted tail row on a hash miss is skipped when its account holds, from an earlier fetch, a posted feed row on that date for the exact ledger amount whose `normalize_payee` description differs and which the payload lists neither under its own identity nor as a masked re-delivery (decision 44), one skip per such original, unless an open import pending the payload no longer lists may take the row as its successor (same amount, ±`PENDING_MATCH_WINDOW_DAYS`); counted `skipped_redescribed` in the sync and backfill results (`SyncOut`, `BackfillOut`) and the replay summary; the `connection.sync` audit row records `overlap_start` and, under `redescribed`, each skip's account, date, amount and `original_id` | Found the day decision 70 deployed. One brokerage feed (a 401(k)) lists every fund purchase as pending forever, so an open pending always sat near the edge of the bridge's 90-day range and every sync fetched the maximum. Each sync re-fetched a 90-day tail, and a card credit the bank had re-described weeks after it posted landed as a duplicate, because the description is part of the identity. **Scope:** a pending on an account valued by holdings or valuations moves no balance, so re-checking it is not worth a permanent maximal fetch; it is still settled whenever the window covers it. **Guard:** it keys on what a re-description leaves behind, the original's identity gone from a payload that covers its date and a new identity on that date for that amount, not on how alike the two descriptions are (decision 40 keeps fuzzy matching out). A late-posted row has no such original, a second purchase posting late beside one the bank still lists is kept, and a masked re-delivery still lists its original. One original per skip keeps a re-described row and a distinct late row on one day from cancelling each other. Rows inside the overlap are left as they were: that is where fresh same-day rows arrive (decision 44's distinct transfer), and this issue is about what only the widening reaches. A row a vanishing pending may take is kept because #282's successor pairing must see it; the cost is the occasional duplicate where a re-described row and a same-amount pending meet in one sync. **Every path:** a guard only the sync applied would let map re-import and replay land exactly the copies the sync skipped, breaking guardrail 3 across paths. A boundary derived from the fetch is never earlier than the sync's own, so any re-import skips at least what the sync skipped. Residual: a line the ledger holds only inside a merged transfer has void leg rows, which are no neighbour, so its re-described copy imports as before. |
| 75 | **A token revokes itself; a session token manages its own user's tokens; admin scope manages any; agent tokens see and revoke only themselves** (issue #355, §9; no schema change): `DELETE /tokens/{id}` passes when the target is the caller, when the caller holds `admin`, or when the caller is a `session` token of the target's user (`admin/service.may_manage_token`); `GET /tokens` lists the caller's whole user for a session or admin-scoped token and only the caller's own row for any other token (`manages_user_tokens`); a refused id gets the same `404 token not found` as an unknown one. The admin listing is otherwise unchanged — still the caller's own user, with no cross-user list parameter. | Every agent token is minted under the admin's own user (decision 52), so the old same-user rule let any token — a read-only one included — enumerate and revoke the admin's browser session and every sibling agent: no escalation, but a write performed by a read-scoped token, and one leaked credential could lock out every agent and the admin's sign-in. Keying the user-wide right on `kind` rather than on a scope keeps the Tokens page working for non-admin household members, whose sessions carry no `admin`: a person signed in owns their user's tokens, an agent acting under that user does not. `kind` is server-controlled (only the login paths mint `session`), so a client cannot claim it. Self-revocation stays open to every token so an agent can always retire its own credential, and the identical 404 means a refused probe cannot confirm that a token id exists. |
| 76 | **An open match proposal settles its instance pending confirmation: the forecast leaves it out and counts it, and `match` confirms a same-pair proposal** (issue #352, §5/§6/§10; no schema change): `matching.proposed_settlements(session, account_id, expected_ids)` maps each expected with a live `matches.state = proposed` row to its bank row when that row is pending or posted with `superseded_by IS NULL` and, given an account, posts to it and the account's opening balance is built from postings (a valuation account settles nothing; `account_id = None` accepts any live bank row); `forecast_account` leaves those instances out of the items — overdue and due-within-the-window alike, so the line is what confirming would produce — and reports `coverage.matches_pending` (always) and `matches_pending_net` (a Decimal, present only when nonzero, serialized as a decimal string by MCP and the resource and as `Decimal | null` by REST), with a headline clause pointing at `list_unmatched`, whose expected rows (MCP, and REST `UnmatchedOut`) carry `proposed_posted_id` — the open proposal's bank row, the posted id `match` takes, not the match id; MCP omits the key when unset; the digest's upcoming list applies the same helper; `manual_match` (REST `/matching/match`, MCP `match`) confirms the bank row's live proposal when it names the same expected and refuses one for a different expected with an error naming it; projected slots are unaffected (the instance still fills its slot); the `matches` row is the source of truth, never the suggestions inbox; no auto-confirm is added (the AUTO tier already confirms at ≥ 0.80) | The opening balance already sums every live pending and posted row, and a proposal's bank row is exactly such a row, so forecasting its expected too subtracted the money twice (a connected agent observed an understated forecast, and the nightly shortfall scan read the same line). Leaving the instance out rather than keeping a zero-amount event keeps the events array the chart; counting it keeps the omission honest. Agents had no way to decide a proposal over MCP, so the same-pair `match` is what makes the coverage hint actionable. A rejected pair could be proposed again by the next nightly pass until #246 added rejection memory (decision 86). |
| 77 | **Series are readable as a tool, forecast events are fitted to the budget, and one function bounds the horizon** (issue #354, §6/§10; no schema change): a read-scoped MCP tool `read_series(uri)` (`audited_tool(kind="read", entity="series")`, defined in `purser/mcp/resources.py` beside the resources it mirrors) accepts `purser://` URIs only — `ui://` and every other scheme are refused — reads them through FastMCP's own `read_resource`, and returns the resource body byte for byte as the single text content of a `CallToolResult` with no `structuredContent`; like the resources it is exempt from the response budget, bounded by their caps plus a hard ceiling of 200,000 characters (`_READ_SERIES_MAX_CHARS`), above which it refuses with a hint to narrow the window; `forecast_balance` replaces its ten-event cap with `_fit_events`: the low's event first, then qualifying events (`materiality`, a decimal string: \|amount\| ≥ it) by \|amount\| descending, ties by date, added while the serialized payload stays within 1,900 characters (`_FORECAST_BUDGET_CHARS`) and presented in date order; `truncated` is true only when the budget left out a qualifying event; `omitted {count, net}` is present whenever an event is not listed, for either reason, and `end_balance` always, so `start_balance + Σ events.amount + omitted.net = end_balance`; the headline names the omitted count and net and points at `read_series(daily_uri)`; `schedules.validate_horizon` (1..`FORECAST_MAX_DAYS` = 365) is the one horizon check — the tool, the `purser://forecast` resource (which used to accept 366) and `forecast_account` call it and REST bounds `days` by the same constant — so every `daily_uri` the tool hands out resolves; the resource also carries `end_balance` and `low`; widgets read a series through `resources/read` and fall back to `read_series` | Gateways that forward tools but not resources (the ContextForge proxy) left `daily_uri`, `series_uri` and the widgets' underlays unreachable, and a count cap hid a 2,123.52 card payment behind ten larger moves while saying nothing about what it dropped. A separate tool rather than an inline series keeps the widget contract inside the budget — Apps hosts hand `structuredContent` to the widget and the model alike — reuses the resources' serializers so the two cannot drift, fixes all three series URIs at once, and keeps the budget exemption in one documented place. The fitter measures what the budget actually limits, characters, so long names cost events instead of overflowing, and `omitted`/`end_balance` make what is not itemized explicit. "One call" becomes two (`forecast_balance`, then `read_series(daily_uri)`) by design. An unvalidated `days` crashed below 1 and handed out unresolvable URIs above 366. |
| 78 | *(amended by 141: no review mark is written)* **An expected or pending transfer takes an amount edit in place, from a chosen leg, with its direction fixed; bank-backed, split and posted transfers are refused** (issue #350, §3.3/§4/§6; amends 56; no schema change): `ledger.update_transaction` dispatches an amount edit of a transfer to `transfers.set_amount_in_place` — `amount` is the leg of the side `account` names (`TransactionUpdate.account`, its second meaning), else for a schedule instance its schedule's `account_id`, else the edit is refused ("name the side whose leg amount is"); that leg takes `core.quantize(amount)` (nonzero) and the other leg its negation; a sign that differs from the current leg is refused, quoting the leg, and nothing changes; every check runs before a posting, date or label moves; a SPLIT transfer ("unlink it and confirm again"), a transfer with linked originals ("unlink it first") and any edit of a POSTED transfer (`transfers.posted_edit_refusal`: unlink when it carries bank rows, else convert it back to a category) are refused with messages that say so; pin, review mark, `balances.mark_dirty` for a pending row and the `transaction.update` audit (both legs, before and after) are unchanged. MCP `override_instance` reads its amount as the schedule account's leg and returns `amount`; the SPA's override forms send only the fields that changed, the register adding `account` = its own account. | Decision 56 and §6 promise that the statement case is an override of the instance, but `_flat_legs` assumed one real leg plus one category leg, so every amount edit of a two-leg instance failed with "transfers cannot be recategorized" — and the SPA prefilled and always sent the amount, so even a date-only override of a card payment failed there. An amount means nothing without a perspective (decision 56), hence the chosen leg; a schedule's own account is the perspective its instances are listed and estimated in, so it is the default. Refusing a direction flip rather than taking the absolute value keeps a typo from silently becoming its opposite: the error quotes the leg, and a real reversal is a different transfer. Bank-backed and split transfers keep their bank amounts by construction (a split's legs are deliberately unequal), so the honest correction is an unlink, as for recategorizing them (§3.3); a pending transfer with no bank rows (a propose-scoped manual transfer) is as freely editable as a flat pending row. Overriding to the statement amount is also what lets the instance vouch for its bank pair, because decision 65 needs the exact amount. |
| 79 | **Instance labels follow the rule; only amount, date and category edits pin; `reset_instance` hands an instance back** (issue #353, §4/§6/§10; amends 55; no schema change): `update_schedule` runs `_relabel_instances` after its resync whenever the name or the rule payee (`_rule_payee_name`: the schedule's payee, else a flat schedule's name, none for a transfer) actually changes, whatever the status — every live instance, pinned ones included, whose description equals the old name takes the new one, and a flat instance whose payee normalizes to the old rule payee is re-pointed to the new one; it never touches the pin, amounts, dates or slots, writes one `schedule.relabel` row (before `{name, payee}`, after `{name, payee, instances}`) and nothing when no instance changed; MCP `update_schedule` returns `relabeled`. `ledger.update_transaction` pins a schedule instance only for an amount, date or category edit — description and payee are labels. `schedules.reset_instance` (REST `POST /transactions/{id}/reset-instance`, MCP `reset_instance`, both write scope; a Reset button on pinned rows in the Schedules page) takes a live instance of an active schedule, clears the pin and sets the date to `occurrence_date`, the description to the name, the payee to the rule payee, a flat instance's category to the rule's and the amount to `instance_amount` through `_set_instance_amount` (both legs of a transfer); a slot outside `_rule_slots` or a zero estimate voids and releases the instance (`_void_and_release(reason="reset")`), and an instance whose legs no longer have the rule's shape (a pinned survivor of a reshape) is released and its slot re-materialized; audited `schedule.instance_reset`. | Decision 55's "the rule never touches it again" made a schedule rename stop at the instances: they kept the old name in `forecast_balance` for the materialized ~60 days (projected slots already used the live name), and a payee-less bill kept it in `whats_new`, which labels by payee first. Relabelling by hand made it worse, because every token-bearing edit pinned, so the relabelled instances stopped re-estimating, and nothing could ever clear a pin. A label is not an override — it changes no amount, date or slot the rule's refresh would undo — so labels follow the rule, and pinned instances too, or every amount-overridden card payment would keep the old name; comparing with the old value is what tells the rule's label from one the user chose, without a new column. Reset is the remedy for instances already pinned by label edits and the general undo of an override; it re-derives everything from the rule rather than keeping a pre-override copy, so it is right even after the rule itself changed. |
| 80 | *(amended by 141: no review mark is written)* **A card statement balance is recorded on the payment instance it is due on, with its provenance, and every forecast event says where its amount comes from** (issue #351, migration 0031, §3.1/§6/§10; amends 56): `instance_statements(transaction_id PK → transactions ON DELETE CASCADE, statement_balance > 0 as printed, statement_date, source human|agent, recorded_by, recorded_at)`; `schedules.record_statement_balance` (REST `POST /schedules/statement-balance`, MCP `record_statement_balance(statement_balance, account, due_date, statement_date?)`, both write scope) takes the instance by `transaction_id` (REST only) or by a credit card plus the statement's due date — the live expected instance of a transfer schedule whose leg on that card is positive, nearest the due date within `STATEMENT_DUE_WINDOW_DAYS` = 14, an equally near pair refused with their dates — and refuses a non-card account, a flat instance, a loan payment, a matched or void row, a balance ≤ 0 (pointing at `skip_instance`) or with more than 4 decimal places, and a `statement_date` in the future or after the instance's date; it sets the amount through `ledger.update_transaction` with the card as the perspective leg (decision 78: both legs, pin, review mark, `transaction.update`), upserts the row and audits `schedule.statement_balance` (before = the prior row, after = `{statement_balance, statement_date, source, previous_amount, amount}`, amounts the schedule account's leg). `reset_instance` deletes the row (and records it in its audit `before`); `matching.release_settlement` copies it onto every clone (amended by decision 108). `schedules.instance_basis(schedule, tx, statement)` is the one basis helper: `statement` when a leg equals the recorded balance, else `override` when pinned, else `fixed` (also a non-schedule expected row) or the schedule's estimate basis; `ExpectedItem`/`ForecastEvent` carry it, REST `ForecastEventOut.basis` and the `purser://forecast` resource always, MCP forecast events only for `statement`/`override`; REST `InstanceOut` adds `basis`, `statement_balance`, `statement_date`, `statement_source`. No `estimate_basis = statement_balance`, no feed source. | `counterparty_balance` is the card's current balance — pendings and charges since the close included — while the payment is the statement balance, so a card payment ran high every cycle (8,441.34 forecast against an 8,347 statement), and the override decision 56 pointed to left no trace of why the amount changed. SimpleFIN's account object has no statement balance or closing date, so the figure has to come from the user or the agent reading the statement email; keyed by card and due date, that is one call, with no id lookup first. Per instance rather than per account and cycle: an account-level record would need an engine to decide which instance a statement belongs to (an overdue previous-cycle payment would take the new statement), and the instance is what the forecast and the matcher already read. A separate `statement_balance` basis would add nothing — `counterparty_balance` plus a recorded statement already is "statement, else current balance". Recording goes through the transfer edit so the exact amount also lets the instance vouch for its bank pair (decision 65). MCP names only the supplied bases because the agent must explain those amounts and the fitted event list pays for every key; an estimate's basis is the schedule's. Write scope: the figure pins the payment the forecast and the shortfall scan rely on. |
| 81 | **Valuations are refused off loan and property accounts, brokerage included** (issue #343, §8; amends 71 and 73; no schema change): `networth.record_valuation`, the one write path for manual valuations (REST `POST /accounts/{id}/valuations`, MCP `record_valuation`), refuses an account whose type is outside `networth.VALUATION_TYPES` (`loan`, `property`) right after the virtual-account check and before decision 71's sign rule, with a message naming the two types and where that account's balance comes from (its transactions, and for a checking, savings, cash or credit-card account `reconcile_account` to bring it to a statement; its latest holdings snapshot as well for brokerage); nothing is stored, audited or emitted; the feed's balance valuation uses the same set instead of its own literal; valuation rows already stored on other types stay and are never read; REST's field descriptions no longer describe credit-card valuations | Every reader of `valuations.value` (`net_worth_at`, the decision-42 overlay, the per-account balance series) filters on `VALUATION_TYPES`, and an account's type can never change, so a valuation on any other type was stored, audited and announced as `valuation.recorded`, then silently ignored. Decision 71 and its docs even described credit-card valuations, which encouraged the dead write. Refusing beats documenting it: there is no reader to document. Brokerage is refused too, because its balance is postings plus holdings market value (decision 50), and a valuation would neither replace nor add to either. A credit card is refused for its type before the sign rule runs, so the caller is pointed at reconciliation rather than at a sign it should not be choosing. Stored rows are left alone rather than deleted: they are inert, and deleting user data needs a reason beyond tidiness. |
| 82 | *(superseded by 141; its review clauses — all of it — removed)* **A pending's review mark followed it to its posted successor** (issue #342, migration 0032, §4): decision 141 reads whether a row needs review from the row itself, so there is no mark to carry; `transaction_reviews.carried_from` went with the table (migration 0065). | The problem 82 solved — a pending someone looked at coming back as unreviewed once the bank posted it — cannot arise when the flag is a fact about the row: the posted row needs review exactly when it has no category, which is also what 82's equal-category guard re-surfaced. |
| 83 | **An admin can pin an account's drift basis; the learned rule keeps running under the pin** (issue #307, migration 0033, §3.1/§7.1/§7.3; ends 64's deferral): nullable `accounts.drift_basis_override` in the drift vocabulary (`posted_only` \| `pending_inclusive`, not reconciliation's `posted`), CHECKed to those values and NULL on categories; set and cleared through `PATCH /accounts/{id}` (admin scope, field-conditional like `feed_start`; explicit null clears; 422 off checking/savings/cash/credit-card), audited in `account.update`. `compare_with_history(pinned_basis=)` always computes the learned basis and reports the pin when set; cleanliness stays either-basis; pinned observations add `pinned: true` and `learned`, and the tie-break reads `learned` on them; the event adds `basis_pinned: true` and `whats_new` drift lines `pinned: true` (both only when pinned); discovered adds `drift_basis_pinned`/`drift_basis_learned`; the SimpleFIN Feed accounts table gets a per-row select. No MCP tool | Decision 64 learned the basis but left no recourse when history is short (a new account) or misleading. Admin scope because it is feed configuration, like `feed_start`/`feed_invert`, and its only viewing surface (discovered) is admin. The pin chooses only which delta is reported, so decision 64's guarantee holds: a wrong pin can never create drift on an account whose other basis matches. Recording `learned` beside the pin keeps the history rule's tie-break on evidence rather than on the pin, so clearing it is exactly as if it had never been set. One vocabulary with the reported basis means the stored pin equals what every surface prints. |
| 84 | **QIF investment sections are skipped and counted, and an unmapped investment account is left out** (issue #274 part S, §7.2; no schema change): the parser flags every dated record of a `!Type:Invst` section (`QifTransaction.investment`, lenient amount, no category or transfer, never raises), maps Invst/Port/401(k)/403(b)/Mutual to `brokerage` and lists `QifFile.investment_accounts`; the planner filters flagged rows first into `skipped_investment` (`ImportCounts`/`ImportResult`), and an investment account absent from `account_map` joins the skip set, so commit needs no mapping for it and bank legs into it degrade to one-leg flats; mapped, bank legs still form two-leg transfers | Before, Invst records were parsed as bank rows: an unsigned `T` turned Buy, Sell and Div into deposits categorized as income, XIn/XOut transfer direction depended on leg order, and the XIn mirror of a split's `S[Brokerage]` line booked a second Checking-to-Brokerage transfer on top of Checking's own net row. Investment lot history stays out of scope (issue #8). Leaving an unmapped investment account out by default, rather than requiring a mapping, keeps net worth honest: a brokerage balance is postings plus holdings (§8, decision 50), so historical contributions imported as postings would be counted again in the holdings. |
| 85 | **An estimated forecast amount carries a range band: min/max of its newest six settled amounts together with the point, and the forecast runs a pessimistic and an optimistic pass beside the point line** (issue #247, §6/§10; closes the §14 "estimate range band" item; no schema change): `core.forecasting.estimate_range(actuals, amount)` = min/max of the newest `ESTIMATE_RANGE_WINDOW` = 6 actuals plus the event's own amount (so the point is always inside), `None` with fewer than `ESTIMATE_RANGE_MIN_ACTUALS` = 2 or no spread; `schedules.schedule_estimate(session, schedule) -> ScheduleEstimate(amount, basis, actuals)` replaces the body of `instance_amount` (which delegates), and `forecast_account`/`_projected_items` share one estimate per schedule; a band is computed only when `instance_basis` is an estimate basis (`last`, `rolling_avg_3`, `rolling_avg_12`, `counterparty_balance`) — never for `fixed`, `override` or `statement` — from the schedule account's leg, negated with its ends swapped on a transfer's counterparty side; `ExpectedItem`/`ForecastEvent.range`, `ForecastDay.low`/`high` (the pessimistic/optimistic running balances, each ranged item at its signed min/max, `None` when nothing in the horizon is ranged), `Forecast.pessimistic_low`/`optimistic_low` (`ForecastPoint`); REST `ForecastEventOut.range`, `ForecastDayOut.low`/`high`, `ForecastOut.pessimistic_low`/`optimistic_low` (nullable); the `purser://forecast` resource carries `range` on every event (null when unranged) and per-day `low`/`high` only when the forecast has a band; MCP events carry `range: {low, high}` only when ranged, `low.range` is `{low, high, low_date}` (the pessimistic and optimistic minimums), and the headline adds "It could dip to X on D if <event> comes in high|low." when the pessimistic low is below the floor and the point low is not, naming the ranged event on or before D with the largest adverse spread (`amount − range.low`); `forecast.shortfall` and `first_shortfall` stay on the point series. | A point estimate is a false certainty for a bill that varies, and the chat in #235 asked for the range. Min/max of history is deterministic and explainable (§13): the band is the bill's own recent extremes, not a model. Including the point keeps it inside the band, so pessimistic ≤ point ≤ optimistic holds by construction (a property test pins it). A card payment's `counterparty_balance` band uses its past payments together with the current balance rather than the balance's recent low and high, which swing from about zero to the peak every cycle and would make a meaningless band. Known amounts — fixed, overridden, stated — have no spread to show. Two actuals are the least that can disagree, and six cover half a year of a monthly bill without dragging in last year. Alerts stay on the point line so a wide band cannot raise a shortfall the expected amounts do not; the headline and `low.range` make the risk visible instead. MCP carries `range` only when set because #354's fitter pays for every key in events. |
| 86 | *(amended by 141: confirming a match writes no review mark)* **A match proposal has a mirror card in the suggestions inbox, a system-closed card is withdrawn, and a rejection is remembered** (issue #246 phase 1, migration 0034, §3.1/§5/§6/§10; amends 57 and 67's "proposed matches stay out of the inbox"; no change to `matches`): `suggestions.kind` gains `match` and `suggestions.status` gains `withdrawn`; a `MatchDraft` (`expected_id`, `posted_id`, `account`, `label`, each row's date and amount on that account, `variance`), the match score as confidence, nothing editable; fingerprint `match:slot:<schedule_id>:<occurrence_date>:<posted_id>` for a schedule instance (an unmatch clone keeps its slot) and `match:tx:<expected_id>:<posted_id>` otherwise, in plain text; `suggestions.upsert_match_suggestion` at the proposal insert in `_match_expected`, and `sync_match_suggestions` at the end of `run_matching` creates missing cards (the backfill, so no data migration) and withdraws open cards whose proposal is gone or not actionable; a bank row held for an expected transfer (`_hold_target`) gets no card within `TRANSFER_WINDOW_DAYS` of its date; one hook, `suggestions.on_proposal_closed`, at the six places a match leaves `proposed` (`_execute_match`'s sibling rescind and its confirm, `reject_match`, `_rescind`, `_carry_settlements`, `transfers._release_settlements_of`): a token's confirm → `accepted` (`result_entity_type = match`), a token's reject → `rejected` exact (created rejected when there was no card), any system action → `withdrawn` (`suggestion.withdraw`); `decide` passes `via_suggestion` so the hook skips the card being decided; `decide`: accept → `confirm_match` (the bank row reviewed `via='match'`, decision 47), reject → `reject_match` (`reject_scope` must be `exact`), snooze hides the card only, `edit_then_accept` is refused, and a card whose proposal is gone is withdrawn and answers 422 (the withdrawal is committed); rejection memory: `_best_for_expected` drops a bank row rejected for the expected's slot and the row that superseded it, in both the auto and the proposed tier, while an explicit `match` can still pair them; a re-proposal re-opens a withdrawn or accepted card; REST `SuggestionKind` gains `match`, the list's status filter `withdrawn`, `DecisionOut.match`, `UnmatchedOut.proposal_id`; MCP `list_unmatched` adds `proposal_id` when set and `decide_suggestion` returns `match{id,state,variance}`; the Dashboard renders a `MatchCard` and its Late bills leave out a bill with a proposal; `match.proposed` is still emitted; nothing retires | A rejected proposal came back every night: `reject_match` set the match rejected, but the matcher only looked at live matches, so the 06:45 pass proposed the same pair again and fired `match.proposed` again — and agents could not decide a proposal at all over MCP. The inbox already had what a proposal lacked (snooze, rejection memory, confidence, one decision surface for the UI and agents), but a proposal is a lock the ledger relies on — the one-live-match indexes, the candidate pool, the transfer holds, the carries, the pending lifecycle — so the card can only mirror it: the `matches` row stays the truth, and the forecast reads `matches`, never the inbox, so a snoozed card moves nothing. Closing cards at the six choke points rather than in the sweep keeps the inbox right between passes (a manual void, decision 69, withdraws its card at once); the sweep is the backfill and the safety net for paths with no hook (guarded deletes). A system-closed card is `withdrawn`, not deleted, so the inbox keeps its history and a re-proposal re-opens the same row. The slot fingerprint makes a rejection outlive an unmatch clone, and the one hop to the superseding row makes it outlive the bank posting the pending. A held transfer leg is left out because the merge usually settles it within days and the card would vanish. `match` and `confirm_transfer` do not retire: `match` is "mark paid" against any row, and the REST routes are the ledger operations the card calls. |
| 87 | **A split transaction is one real leg plus N category legs, and a QIF split's transfer lines are carved out as ordinary transfers (decomposition, model B)** (issue #274 part L, migration 0035, §3.3/§7.2; amends §3.3's #245 sentence): `core.expand_split`/`SplitLine` and `ledger.create_split_transaction` build the shape (two or more nonzero lines summing to the amount; not a transfer); split rows are read-only in v1 (`_flat_legs` says "split rows are read-only"; the categorize pass, a categorize rule's apply-history — `skipped_splits`, a row predicate — and the transfer pool leave them out); `TransactionOut.split_lines`, MCP `split: n`, the register's read-only "Split (n)", and `v2_transactions_flat.category_path` NULL. The QIF parser keeps `S`/`E`/`$` lines (`QifSplit`) and ignores `L` when they exist; the planner turns each `S[X]` line into an ordinary transfer leg (sub-count `split_transfers`), the category lines (blank and unexplained remainder on the placeholder, sub-count `split_remainders`) into the row's split or flat category part, identified by the row's flat hash over `T` | Reading the split lines fixes three things at once: `--Split--` no longer becomes an `expenses.split` (or `income.split`) category the UI can never remap; categories land per line; and a transfer line stops debiting checking twice. The faithful alternative (A) — one row with several real legs, the mirror row consumed — needs several import identities per transaction (a side table) and per-line cutoff rules, and contradicts the one-real-leg principle #245's templates are designed around; (B) reuses the transfer machinery whole, and the transfer hash stored on the transfer keeps it idempotent across files. Identity over `T` keeps files imported before this release deduping rather than doubling. Read-only because editing a split is #245's instance editing, and every existing editor assumes one category leg. |
| 88 | **A brokerage account's holdings come from ONE source — the feed, or positions tracked by hand — and manual snapshots are a regenerable projection of the positions' events** (issue #390 phase 1a, migration 0036, §3.1/§7.1/§8/§10; amends 8 and 50 as far as manual snapshots go): `accounts.holdings_source` (`feed` default \| `manual`), brokerage only (CHECK), switched through `PATCH /accounts/{id}` (admin scope, field-conditional like `feed_start`, audited in `account.update` with what the switch did); the importer stores no feed snapshot for a manual account (`holdings_skipped_manual`) and still imports its cash. `positions` (one open per account and symbol) and append-only `position_events` (`set_quantity` \| `buy` \| `sell`; a BEFORE UPDATE trigger refuses every edit; a correction is a reversal row; `created_at` is `clock_timestamp()`; `actor_token_id` is a session-hygiene attribution anchor) hold the history. Every write locks the account (FOR NO KEY UPDATE, ids in order, before the watermark) and then reads the position again (`lock_position`: a close committed meanwhile refuses it), checks the whole timeline (no date below zero, the 422 naming the first such date; no share count or cost basis beyond its column, a 422 rather than a database error), refuses a date after today and, after every event (recorded or reversed), any day the position would occupy that another position in the symbol occupies (409: positions never overlap; `core.occupied_span` is the held span plus the sell-out day), audits (`position.create` / `record` / `reverse` / `update` / `close`), emits `position.updated` (a rename too, `change='renamed'`; a name is stripped once at entry and the same name is no change), and re-projects in the same transaction. `holdings.projection.project_account` derives the `source='manual'` rows over each manual period (#402, `projection.manual_spans`): the dates after the feed's last run, and every earlier gap between runs that holds manual rows (a feed run: dates carrying feed rows with no manual-only date between them), each from the first effective event to today or the close date, one projection per period so each starts with a full set; so after manual → feed → manual a correction dated in the first period reaches its rows, while a feed account switched to manual never gains rows before its feed history: a set on every event date and every price date of a held symbol, every held position on every set, a zero tombstone on a sell-out date, the first set listing known positions at zero, `market_value` NULL without a price; only rows that differ are rewritten and `networth_dirty_from` drops to the first changed date. Switching manual → feed needs a feed mapping (422 without one), touches no row and records the moment on the database clock (`accounts.holdings_source_changed_at`) and that a manual period is open (`accounts.manual_period_open`): the hand-tracked set stays in effect, with no dip, until the first fetch taken after that moment (`raw_fetches.fetched_at`) ends the period in the importer, once (`end_manual_period`, audited `account.manual_period_end` with the rows deleted, the tombstones and the fetch, counted in the sync result): the manual rows dated on or after the fetch's date go, a MANUAL zero row (a tombstone, `position_id` set) dated that day ends each hand-tracked position the fetch does not report — a cash-only feed ends them all — and its set imports; a later fetch that day reporting such a symbol replaces its tombstone. The tombstones are manual rows, so they never move the feed floor: switched to manual again, the projection re-derives the hand-tracked history from the old floor with no hole. A fetch taken before the switch, re-imported later (the map path does), is inside the manual period, judged by the set in effect on its date (`networth.holdings_set_on`), and adds nothing. An account whose period is still open and whose feed mapping goes (unmapped, closed) ends it that day, with tombstones for every position; one remapped onto another feed account stays mapped, so its new mapping's first fetch ends it (#422). A period still open `price_stale_days` after the switch back (no fetch of the account arrives: the connection fails, or the bank stopped listing it) is reported once per account and switch by the daily price job, `holding.period_open` (dedup key: account and switch moment) and the `whats_new` `open_manual_periods` lines; the frozen set keeps counting until a fetch ends it, never ended by time alone (#422). At most one row per (account, date, symbol) everywhere; positions stay read-only. The importer locks the fetch's mapped accounts (FOR NO KEY UPDATE, id order) before its first watermark mark, and reads `holdings_source` and the period under that lock; the switch, `map_account`, `close_account` and the delete-account path take the account before the watermark too (#413, #403). Average-cost basis. Write scope everywhere: REST `/accounts/{id}/positions`, `/positions/{id}`, `/positions/{id}/events`, `/position-events/{id}/reverse`; MCP `record_position`; `list_holdings` becomes a three-tier tool fitted to the response budget, and one named account pages in symbol order (`cursor` / `next_cursor`, every page inside the budget; a page never repeats a position, but each reads the newest set when called, so a position added meanwhile below the cursor is not listed and the daily job can move later pages to a newer set, #422). The delete-account CLI removes positions and events with the account. | Some brokerages send an account's cash but no holdings — a cash-sweep brokerage: no snapshot at all, so net worth left the position out, and decision 81 rightly refuses a valuation on brokerage. One source per account keeps the read path byte-identical: every reader takes all rows at the newest `as_of`, so a date mixing sources would drop symbols. A projection into the same table, rather than a second read path, is what lets balances, net worth, `balance_history` and Grafana pick the value up unchanged (decision 50's overlay reads it as it reads feed sets). Rewriting only the rows that differ makes the nightly self-heal free when nothing changed and makes "regenerating twice yields identical rows" a tested property. Tombstones because without a zero row the previous set would stay newest and resurrect the shares, in net worth and in `v1_holdings_latest`. The lock order is reconciliation's (§3.7): a sync holds the watermark while its posting inserts take KEY SHARE on the same account rows, so a FOR UPDATE here would deadlock it. Admin scope because the switch changes what the importer writes, like `feed_start`/`feed_invert`/`drift_basis_override`. Commit, never propose: a position has no pending state and moves net worth the moment it lands (decision 73's reasoning), so a propose token gets a tool error, not a draft. No future dates: the projection runs to today, so a future event would only take effect if some later projection happened to cover its date. Decision 8 stands for everything else: these are share counts with a total basis; lot accounting stays a non-goal (§13). |
| 89 | **A security's close resolves newest date first, the source only breaks a same-date tie, feed-implied closes are computed on read, and the provider key is Purser's own write-only secret** (issue #390 phase 1a, migration 0036, §3.1/§8): `security_prices (symbol, price_date, source)`, `source` `manual` \| `tiingo` (CHECK, widened with each provider that lands); a manual close is an upsert of its date (`price.record`, before/after audited; REST `POST /prices`, MCP `record_price`, write scope), a provider close is insert-if-absent. `record_price` re-projects every manual account holding the symbol, and takes the symbol first (`pg_advisory_xact_lock(PRICE_LOCK, hashtext(symbol))`, #415) so that set is complete: a write that makes a manual account start holding a symbol (a new position, a switch back to manual) takes the same key shared, under its account lock, before it projects — it waits for a close being recorded and then reads it, or the close waits for it and then sees the account; a writer only takes the key on an account that does not hold the symbol yet, so neither waits on what the other holds. `core.holdings.PriceBook`: the newest close dated on or before the day wins; manual, then a provider, then feed-implied only on the same date (a feed-implied close also yields to a current manual or provider close and keeps its first day while unchanged: decision 94); a feed-implied close is market value / quantity of that day's feed snapshot of the symbol holding the most shares, never stored. `price_provider` (`none` default \| `tiingo`) and `price_stale_days` (7) are env + runtime settings (`PURSER_PRICE_PROVIDER`, `PURSER_PRICE_STALE_DAYS`); `price_api_key` is a standalone secret key in `app_settings` (Fernet at rest, write-only, masked in audit), with no env default. Tiingo: `GET /tiingo/daily/{ticker}/prices` (`.` spelled `-`), the unadjusted `close`, parsed with `json.loads(parse_float=Decimal)`, rounded in a local decimal context and range-checked after (an absurd close is dropped, counted and reported; the rest of the answer is stored; every close is checked again where it enters valuation, feed-implied ones included, and a value that does not fit an amount keeps its close with a NULL value and is reported as `value_out_of_range` — on `PositionOut`, in `list_holdings` and `record_position`, logged once when written — whose remedy is the share count, never `record_price`), the key only in the Authorization header — `PUT /config` refuses a key that is not printable ASCII without spaces (422, never echoing it); failures carry the symbol, the status and a fixed reason phrase (or an exception's class name) only, never the key or a provider message. `prices.fetch_daily` at 06:40 UTC, and an admin's `POST /prices/fetch`: for every symbol a position on a manual account has held (closed positions and closed accounts included), the dates its positions need — each position's held span (effective events, up to a closed account's close date) from a week before its first day — less the ranges the provider answered for good, a `datemultirange` per (symbol, source) in `price_answered` (an answer final for dates at least 3 days old and up to the newest close it returned; an empty answer or a not-found for such dates counts), newest window first, each inside its own try (`core.needed_ranges`, `core.fetch_windows`); a failing window — any exception from its provider call or its store — records `price.fetch_failed` (once per symbol, kind and day, with a `reason`; closes dropped as absurd are reported beside any other failure of the symbol, in `failed[]`, the audit row and `/prices/status` too) and blocks nothing; then every manual account is re-projected, each in its own transaction; then `price.stale` once per symbol per stale close (dedup key `symbol:close date`, `none` when there is no close); the run is audited `price.fetch`, and the provider closes it stored are audited `price.closes` (per symbol: how many, first and last date) in the very transaction that stores them, so a run that dies before its summary leaves no close unaudited (#405). Stale = the close in effect today is older than `price_stale_days`. Surfaces: `GET /prices/status`, `whats_new` `stale_prices`, `list_holdings` `stale_price` / `no_price`. | Applied literally, "manual > provider > feed-implied" lets one old manual close pin a symbol forever once daily closes arrive; newest-first with a same-date tie-break keeps a manual correction authoritative for its own day and no longer. Computing feed-implied closes on read keeps the feed rows the single record of what the bank reported, with nothing to keep in sync. Purser is the party that sends the key, so it is Purser's secret: stored like `ai_api_key` (encrypted, write-only), and deliberately not an env setting, so it never sits in a compose file or a process environment. The enum ships with what is implemented, so no config value has no code behind it. 06:40 lands after the 06:30 sync (fresh feed snapshots) and before the 07:30 materialization (which consumes the watermark the re-projections lower); re-projecting every manual account there also picks up feed-implied prices without a cross-account hook in the importer, and heals any account a missed trigger left behind. Answered ranges rather than one covered span, because a span joins an island of old closes to a never-asked gap. Unadjusted closes because the event history records quantities as they were held: a pre-split count times that day's close is that day's value. One stale event per (symbol, close date) is §7.3's episode rule: a new stale close is a new episode, an unchanged one never repeats. |
| 90 | **The agent is the user's own: writes are one `write` scope, and proposing is the agent's choice per call** (issue #436, migration 0037, §1/§4/§9/§10; no other schema change): `propose` and `commit` collapse into `write`, which grants everything `commit` did, and every token holding either was converted to `write` with a `token.scopes_migrate` audit row. `effective_status` is gone — a write principal's requested status is honoured, so `pending` means only "the bank has not posted it". The inbox and drafts stay for an agent acting on its own initiative: `propose_rule(activate=false)` and `propose_memory(activate=false)` default to drafts, and `create_schedule(propose=true)` lands a suggestion. The memory default stays draft because an active memory is context for every future session and bank text is merchant-controlled. The safety net is undo, not pre-approval: immutable posted rows, reversal pairs and the attributed audit. Landed before the public release so outside users never see the old scopes. | Owner decision 2026-10-24. Treating the user's own agent as untrusted made 15 tools unavailable to it and every write a proposal the user had to approve; server-side AI writes already worked this way (§11 rule 3). |
| 91 | *(amended by 125: the settings are gone; privacy is the agent's per-call `withhold`)* **Minimal disclosure to agents: privatized defaults the agent overrides per call, references, `present`; `read:redacted` retired** (issue #437, migration 0038, §3.1/§9/§10): two settings, off by default, withhold payees (as `HMAC(payee_ref DEK, payee id)` references, stable across rotate-key) plus descriptions/memos/narrative names, and single amounts; aggregates stay exact; every omission is named in `withheld`; `include` returns a field whatever the defaults and stamps `audit_log.disclosed`; references are inputs everywhere a payee is named and refused in free text; `present` hands the user a link instead of the values; `audited_tool` requires an `emits` declaration and scrubs centrally before serialization, errors included, enforced by a canary test over the whole toolset. `read:redacted` becomes `read` (its effect, external ids omitted, is the default for agents). | Owner decisions 2026-10-24: the agent may see anything (#436), but what it reads lands in its vendor's context, so the default should let it work without disclosing — like using a password-manager secret without pasting it. A setting is a default, not a ceiling, and there is no reveal flow. Exact-or-omitted because a fake number is something an agent may reason from or repeat as true. Names are scrubbed by value because they surface outside their own keys (group keys, headlines, rule text, errors); the canary test, not reading each builder, is what proves no tier leaks. |
| 92 | **A feed row with no value (0 or NULL) while it holds shares is valued on read from stored prices; with none it is unpriced, never a silent 0** (issue #392, migration 0039, §3.1/§8; extends 89, no stored row changes): a FEED `holdings_snapshots` row with `quantity > 0` and `market_value` 0 or NULL is worth `quantity × close` on read — the `security_prices` close of its normalized symbol (stripped, upper case; a symbol that is no ticker is `unpriceable`, never sent to `record_price`) in effect on the row's own `as_of` by decision 89's resolution (newest date first, manual over a provider on the same date; feed-implied closes excluded: a zero row implies none), every close range-checked as at valuation, the product quantized like `core.market_value`, and a value that does not fit keeps the close with no value (`value_out_of_range`, decision 89; not unpriced) (`core.feed_value` through `holdings.overlay.Valuer`; in SQL `overlay.FEED_VALUE_SQL` and the 0039 view, pinned by parity tests). Applied by every reader of a feed row's value: `latest_holdings` (`list_holdings`, `GET /holdings`: `price`, `price_as_of`, `price_source`, stale after `price_stale_days`), `holdings_addends` (account surfaces, `net_worth_at`, `net_worth_daily`, attribution), the balance series, and `readmodel.v1_holdings_latest` (the same overlay in SQL with half-to-even rounding). Unpriced rows read as `market_value` null and `no_price`; the daily price job emits `holding.unpriced` once per (account, symbol) on the transition (dedup key with the newest stored close on or before the row, so it re-arms; `events.emit_once`, an advisory-lock check-then-insert, #405) and `whats_new` lists `unpriced_holdings`. `record_price` marks net worth dirty from its date when a zero-valued feed row of the symbol is dated then or later (`feed_accounts_revalued` in its audit row and answer); a stored provider close does the same. | A 401(k) feed reports its plan-only fund PLANX at 0.0000 in every snapshot since July while the share count grows, so net worth left out a large part of its cost basis. No provider prices a collective trust, so the price can only be recorded by hand, and the feed's rows must stay as the bank sent them (`raw_fetches` provenance, decision 50's overlays are read-side too). Valuing on read keeps every surface consistent from one rule — the same resolution decision 89 gives manual positions — and lets a backdated price heal history through the watermark instead of a rewrite. The row's own date bounds the close so a price recorded later never re-values an older set behind the user's back. 0 or NULL: a feed value of 0 for shares held is the feed's signal that it has none, and the importer stores a numeric 0 or a missing value as NULL; any non-zero value stays the feed's. Unpriced instead of 0 so the gap is visible (`no_price`, one digest line per transition). |
| 93 | **A correction recorded with `replaces` takes the reversed event's place in its day** (issue #401, migration 0040, §3.1/§8; amends 88's event order): `position_events.replaces_id` names a reversed event of the same position and date (the service refuses another position, another date, an event not yet reversed, a reversal, or one already replaced; a reversal row carries none, CHECK; one replacement per event, partial unique index); `core.holdings.effective_events` orders live events by `(occurred_on, slot, created_at, id)`, where `slot` is `created_at` or, for a replacement, the slot of the event it replaces (through a chain of replacements, so a corrected correction keeps the first slot). REST `POST /positions/{id}/events` takes `replaces`; `PositionEventOut.replaces_id`; the `position.record` audit row carries `replaces_id`. Without `replaces` a new event still goes after the day's live events. | The documented correction, reverse and record again, put the corrected event after every other event of that day, so fixing an opening count recorded before a same-day buy applied the count last and silently dropped the buy (110 shares became 100). Inheriting the slot fixes the correction without guessing intent: a plain re-record keeps its meaning (an event recorded later in the day), and a correction says what it corrects. Ordering by the replaced event's `created_at` rather than writing a new one keeps `created_at` true (insertion time) and the table append-only. Same date only: a correction that moves an event to another day has no slot there to inherit. |
| 94 | **A feed-implied close ranks below a current manual or provider close, and an unchanged one keeps the day it first appeared** (issue #406, §8; amends 89; no schema change): `core.holdings.PriceBook` still resolves the newest date first with the source breaking a same-date tie, but a feed-implied winner yields to the newest manual or provider close at or before the day when that close is at most `FEED_DEFER_DAYS` (7) older; and a feed-implied close equal to the symbol's previous feed-implied close is dropped, so it stays dated the day it first appeared. Every surface that resolves a close (projection, `position_states`, the #392 overlay's readers) goes through the book. | A feed-implied close is dated by the UTC fetch day of the 06:30 sync, not the session it prices, so the newest-date rule let it outrank the provider's and the user's close for the latest session, and a bank whose value lagged or froze was never stale. Dating it to the previous trading session needs an exchange calendar and the bank's own timing, which Purser does not know; ranking it lower while a real close is current, and dating an unchanged value by its first day, uses only what Purser stores and invents no value: a worthless asset stays at the value the bank reports, and a frozen one ages into `stale`. The window is the staleness default rather than the runtime setting so the book stays pure; a feed-only symbol (no provider, no manual close) keeps its feed-implied close exactly as before. |
| 95 | **SSO links are (issuer, subject); a verified email relinks only across providers; an admin can unlink; `__Host-` state cookie on https; emails case-insensitive** (issue #429 D1–D4, migration 0041, §3.1/§9): `users.oidc_issuer` joins `oidc_subject` and uniqueness moves to the pair (a NULL-issuer legacy link keeps subject-only uniqueness). The migration backfills every existing link with the configured issuer (the `app_settings` override, JSON null meaning none, else `PURSER_OIDC_ISSUER`), audited `user.oidc_issuer_backfill`; with none it leaves NULL, and the configured provider's next sign-in with that subject claims it. A new subject of the linked provider asserting the account's verified email is refused and audited; a different provider's is relinked (the migration path); `DELETE /users/{id}/oidc` is the admin's way out. On https the state cookie is `__Host-` + name at `Path=/`. Email comparison is `lower() = lower()` everywhere with a unique index on `lower(email)`; the migration stops, naming them, on case-only duplicates and never merges. | Owner decision 2026-10-27 on the #456 review. A subject is unique only at its issuer, so after a provider switch a colliding subject signed in as someone else (D1); relinking any new subject by email let a second identity at the same provider take a linked account over, while refusing every relink would have stranded OIDC-only users after a provider change (D2). `__Host-` needs `Path=/`, so the path scoping is kept only where the prefix cannot be used (D3). Case-sensitive matching left a provider's differently cased email unlinked and, with auto-provisioning, created a second account (D4). |
| 96 | **An account's floor is an editable, write-scope setting, limited to cash accounts and cards** (issue #466, §3.4/§6/§10; no schema change): `min_balance` joins `PATCH /accounts/{id}` (explicit null clears) and MCP `update_account` (`""` clears) and the register header; create and update share one validator — finite, NUMERIC(20,4), any sign, and only `checking`/`savings`/`cash`/`credit_card` (clearing always allowed). Audited `account.update` before/after; reversed by restoring `before`, like every account edit. | Owner decision 2026-10-30. A floor was settable only at creation, so an account created without one could never join the shortfall scan. It only governs warnings, so the agent may set it ("warn me if checking goes under $500") with the user's authority (decision 90) rather than admin. Brokerage, property and loan forecasts open from a market value or stated valuation that moves on its own, so a floor there would warn on price, not cash; refusing it keeps the scan meaningful. |
| 97 | **The feed asks for SimpleFIN v2 and reads v1 and v2 through one parser; status follows issue codes; an id two logins share is never imported** (issue #479, §7.1; no schema change): `fetch_accounts` sends `version=2`; `purser.feed.envelope` is the only reader of `errors` / `errlist` / `org` / `connections`, so archived v1 fetches replay unchanged and a server that answers v1 still works. `warning` on `con.*`, `act.*` or `gen.auth`; `gen.api` and naked `gen.` are listed only; any v1 error string still flags. `issues` (code, msg, conn_id, account_id) and `protocol_version` join the sync result, `GET /connections` and the `connection.sync` audit row; `/discovered` gains `conn_id` and `ambiguous`. An account id that appears twice in one payload is skipped by the importer and the drift check (`skipped_ambiguous_accounts`). | Verified against the live Bridge on 2026-11-08: it serves v2 on request though `/info` still advertises `["1.0"]`, and a v2 reply drops `errors` and `org`, so a server-side default change would have left Purser reporting no errors and no bank names with no visible failure. One parser keeps the archive's v1 payloads and v2 equal by construction (account ids match across versions, and no identity input changes). The Bridge puts its own usage warnings ("date range exceeds recommended range") in `errlist` as `gen.api`; flagging the connection for them would hide real bank problems in noise. v2 scopes an account id to its connection while Purser maps by id alone; real Bridge ids are globally unique, so the guard costs nothing today, and skipping beats silently merging two banks' rows if a server ever reuses one. |
| 98 | **Feed problems are tracked per bank login and per account and surfaced as episode events plus a standing digest block** (issue #480, §7.1; no schema change; new app setting `feed_stale_days`, default 4, env `PURSER_FEED_STALE_DAYS`): the `connection.sync` audit row's `feed_health` block is the cross-sync memory; `feed.auth_required` / `feed.account_failed` (2-sync streak) / `feed.stale` (once per frozen `balance-date`) / `feed.recovered`; `whats_new.feed` lists what is open now from the latest block. | A fetch succeeds while a bank behind it has stopped updating or needs a new login, and the connection-level status recalculated per fetch hid both: on the owner's instance a bank's balance date froze for 72 days and two logins reported "Auth required" on hundreds of fetches with nothing raised. The balance date is the one signal every account carries, so staleness needs no guess about the bank. Events give webhooks one line per episode; the digest block keeps naming the problem every morning until it is fixed, which a once-only event cannot. The drift check's audit-block memory (decision 39) needs no schema and ignores backfill by construction. Four days: a balance dated Friday is still fresh on Tuesday after a long weekend; the 72-day freeze would have been raised on day five. A two-sync streak for `act.*` because the spec says "try again later" and one-off failures clear on their own. |
| 99 | **A sync re-fetches what a bank outage left behind; a range can be re-fetched on demand** (issue #481, §7.1; no schema change): repairs are owed when an account's balance date jumps forward from before the sync's window, carried in the `feed_health` block until run; one focused gap-window fetch per sync; `POST /connections/{id}/refetch` / MCP `refetch_feed` for manual ranges (≤ 90 days). | On the owner's instance a bank froze for 72 days; on recovery the next sync asked for the last 7 days and about two months of checking and loan rows were never requested, leaving a large drift and missing loan payments. The balance date is the only per-account signal that the bank's data was stale, and a forward jump past the window is exactly the case the resync overlap cannot cover. Focused (`account=`) requests have their own Bridge quota and keep the payload small; gap-window semantics (no pending reconciliation, re-description check) are the backfill's proven path. Carrying an owed repair instead of dropping it keeps a full budget from losing the rows for good; the manual endpoint covers gaps that happened before the block existed or beyond what the detector sees. |
| 100 | **Agents get a read-only feed inventory, identifiers and account numbers withheld** (issue #482, §7.1; no schema change): `GET /connections/inventory` + MCP `feed_status`, built from each connection's latest sync fetch; ids and `(1234)`-style suffixes removed for non-admin API tokens; no bank balances. | The only view of every delivered account, connected or not, was the admin-only discovery page, so an agent could not say whether a newly opened account had reached Purser or which bank needed a new login. Discovery stays admin (it maps accounts and shows bank balances beside ledger drift); the inventory answers connectivity only. Names keep enough to recognise an account ("New Card"), while the masked digits banks append are the one identifier an agent never needs. `feed_status` lists healthy accounts as counts so a typical answer stays inside the token budget. |
| 101 | **Sync runs are jittered 0–10 minutes; discovery shows a meaningful available balance** (issue #483, §7.1; no schema change). | The Bridge's developer guide asks apps to fetch at a random minute, and its traffic peaks on round minutes; APScheduler jitter only delays, so the :30 presets keep landing before matching at 06:45. The available balance is the one useful extra field the Bridge sends for cards (credit left) and checking (holds), but it reads `0.00` on most brokerages and loans, where showing it would mislead. Not taken: an account open date (not in the spec, never delivered) and MCC (sent by one institution only). |
| 102 | **A transfer candidate is a `transfer_pair` card in the suggestions inbox, the candidate list is a pure read, and "not a transfer" is memory the automatic link paths honour** (issue #386, #246 phase 2, migration 0042, §3.1/§5/§6/§10; amends 57 and 67): `suggestions.kind` gains `transfer_pair` (`withdrawn` exists since 0034); a `TransferPairDraft` (`outgoing_id`, `incoming_id`, `from_account`, `to_account`, the `amount` moved, both dates, `date_gap_days`, both bank texts), no confidence, nothing editable; fingerprint `transfer_pair:<low id>:<high id>` in plain text, the candidate's pair key over the first rows of its correction chains (`matching.card_keys`; the plain pair key for rows never corrected); `transfers.sync_candidate_suggestions` runs after every `auto_link_pass` (`feed.importer.import_fetch`, `qif_import.import_qif`, `matching.run_matching_job`): for each candidate whose rows are both posted (posted rows pair first, as in the plan; pending rows only from what is left) and whose newer leg is within `TRANSFER_PAIR_LOOKBACK_DAYS` = 60 days it emits `transfer.candidate` once per pair of bank lines (keyed like the card; quiet when an earlier event named rows of the same two lineages, so a pair that already had one stays quiet) and upserts the card (`suggestion.created`; a withdrawn card re-opens, keeping its snooze), and it withdraws (`suggestion.withdraw`) an open card whose pair is no longer a candidate, while a card that only ages past the window stays; `_merge_transfer_pair` accepts the merged pair's open card only for an explicit `confirm_transfer` (`result_entity_type = transaction`; `accepts_card`) and withdraws it on any other merge — the auto-linker, a machine conversion even under a token, an `[account]` edit (reason `transfer.convert` for a conversion) — and withdraws any other open card naming either original; `decide` acts on the rows that carry the card's bank lines now: accept → `confirm_transfer_and_propose` (passing the card; `DecisionOut.transfer` = `merged_transaction_id` + the chained `transfer_link` `suggestion_id`), reject → `rejected` exact, snooze hides it, `edit_then_accept` is refused, and a card whose rows no longer pair (`matching.live_transfer_pair`) is withdrawn with a 422; `GET /matching/transfer-candidates` emits and commits nothing, takes `lookback_days` (0 to 36500, `CANDIDATE_LOOKBACK_MAX_DAYS`; omitted = the whole history), leaves out suppressed pairs and adds `suggestion_id`; `POST /matching/transfer-candidates/reject` (write scope) rejects any candidate pair, writing the row rejected when it had no card (`suggestion.created` + `suggestion.decided`, as decision 86's register reject), and is idempotent; rows pair only in one currency (also in the plan, where a mixed pair made `create_transfer` fail the pass); the pool is the live head of each import lineage (`matching.bank_line_head_clause`: an import row, or a replacement whose correction chain starts at one, written by automation or still uncategorized), matched or held through its correction ancestors (the explicit counterpart too), so a corrected bank line pairs through its replacement and the corrected original never merges — nor on the explicit paths (confirm, reject and a card's decision follow stale ids along `lineage.current_rows`, through corrections and later sightings but never into a merge; every merge, absorb, conversion and correction locks its rows first, `ledger.lock_rows`, and `ledger.refuse_corrected` refuses a corrected row); an unlinked original points at its clone, which carries its bank line on; `matching.trade_cash_clause` is the one term #390's trade-cash rows are kept out by; a transfer's side is backed by a child still merged into it that is a bank line, or by the converted bank row itself (`transfers._converted_bank_lines`; a pending converted in place by the account its `transfer.converted` event records); `transfers._suppressed_pairs` = unlinked ∪ rejected (`suggestions.rejected_transfer_pair_rows`), remembered by lineage (`matching.LineagePairs`: each side's root back through correction chains, a pending's posted successor and an unlinked original's clone, plus an open pending's successor in waiting — the posted row a gap-window import brought before any reconcile step, `lineage.open_pending_successors`, #407), acts inside the greedy pairing (`matching.detect_transfer_pairs_for(suppressed=…)`: the pair window rules the key out, so a suppressed pair never consumes its rows) in both stages of `plan_auto_links` — so `rules.project_links` too — and in the candidate list, and filters `_counterpart_in` and both absorb paths (`_plan_absorbs`, an automatic conversion's `_absorb_target_for_convert`: no absorb into a transfer converted from the other side of a suppressed pair), and an automatic `[account]` answer whose only counterpart is a suppressed pair's other side is no answer (`transfers.machine_answer_refused`; apply-history `skipped_not_a_transfer`), while explicit confirm and convert ignore it; on the machine path the counterpart comes from the transfer pool only; the Dashboard drops its "possible transfer pairs" count and renders a `TransferPairCard`, and shows every open kind under its own total (`GET /suggestions/counts`; MCP `list_suggestions` `open_by_kind`), each kind's cards paged with `limit` and `offset` — unscored kinds sorted last in one mixed page, out of sight — and is never "All clear" while one waits; the register's ✗ rejects through the card when `suggestion_id` is set and through the endpoint otherwise; MCP `list_suggestions` lists the kind and `decide_suggestion` returns `transfer{merged_transaction_id, suggestion_id}`; nothing retires | Candidates were never stored: they were recomputed over the whole pool on every GET, `transfer.candidate` was emitted — and committed — as a side effect of a read-scope GET, so it fired only when someone opened a register, a candidate could not be rejected, and an unlinked pair came back as a candidate because the list ignored the unlink suppression. The inbox already had what a candidate lacked (snooze, rejection memory, one decision surface for the UI and agents). Unlike a match proposal, a candidate holds no rows, so the card is its only stored state and the list can stay a recomputation; a pure-read GET moves the event to the pass that produces candidates. A rejection has to bind the AUTO paths too, or a `transfer_link` rule activated later — or a pending pair's keyword once it posts — would link the very pair a person said was not a transfer; it binds both stages of the plan so the confirmed count is still the linked count (decision 66). The 60-day window bounds the inbox, not the decision: the first pass over an imported history would otherwise turn years of amount-only coincidences into cards, while the register keeps the whole-history list and "not a transfer" works for any pair. A card stays until its pair stops being a candidate rather than being withdrawn at day 60, so a person mid-decision is not overruled by a clock. Pool, memory and cards follow the bank line's lineage because the categorize pass corrects nearly every posted row that lands uncategorized: keyed on raw rows, a correction cut the bank line out of pairing for good and made every rejected pair new (#386 review round 2); a pending's posted successor is the same bank line, as in decision 86. The successor in waiting exists because gap-window imports became routine with the outage repair (#481): their pass runs before any reconcile, and keying the memory on content hashes would not help there, since the posted row's hash differs from its pending's whenever the bank changes the date or the text; reusing the reconcile step's own pick keeps the two answers to "which posted row is this pending" from drifting apart (#407). `match` and `confirm_transfer` stay: `confirm_transfer` is the only path for a split loan payment, whose unequal legs are never candidates. |
| 103 | *(amended by 141: `review_batch` no longer flags trade cash or carries `locked` and guidance; trade cash never needs review)* **A sale's proceeds and a funded buy's cost move the account's cash against the system account `equity.securities`, never counted twice; a manual brokerage account can opt into the drift check of its feed balance as cash** — *amended by decision 119: a person, an agent or a rule may mark a row on a feed-holdings brokerage account a securities trade, and the post-sync balance true-up books there too; a row a recorded trade holds stays read-only* (issue #390 phase 1b, migration 0043, §3.1/§3.2/§7.3/§8; amends 8 and 50 as far as sale cash goes): a new account type `equity` (system virtual, not a category; `accounts_type_check` widened, `accounts_equity_virtual`), seeded `equity.securities` (recreated if it is ever missing by `ledger.securities_account`, an `INSERT ... ON CONFLICT (path) DO NOTHING` then a read, so two writers recreating it at once agree); `position_events` gains `proceeds_to` (sells: `cash` default \| `none`), `funded_from` (buys: `none` default \| `cash`), `settle_on` (when the cash posts: the trade date unless a later day is given) and `transaction_id` (one trade per cash row; every event naming one is indexed, reversals included: `position_events_transaction`). A trade on an account whose currency is not `equity.securities`' (USD; v1 is single-currency) moves no cash: one that would is refused (422) before any probe or link, so a link only ever sees rows in USD (every write path posts a leg in its account's currency). A cash-moving trade posts its net (`quantity × price ∓ fees`, rounded once, half up, to the cent) as one flat transaction, posted, `origin='system'`, dated the trade date (or `settle_on`), against `equity.securities` (`create_flat_transaction(system_leg=True)`, audited by the existing path), after a probe for the account's own copy of that cash (`cash.probe`: a pending or posted chain head with exactly two legs, that amount, same sign and to the cent, on the account and a category on the other; correlated `NOT EXISTS` for the head test) dated in [trade, settlement + 5 days] (settlement: `settle_on`, else the next business day): one found refuses the write (`CashAlreadyRecorded`, REST 409 `cash_already_recorded` with its id, the message naming the ways out: a pending copy is linked once it posts) unless `force_cash=true` — the explicit override, recorded on the trade's `position.record` audit row as `force_cash` and `cash_probe_overridden` (the row's id), refused with a link or a trade that moves no cash — posts the cash anyway; `transaction_id` links the row instead by re-booking it to `equity.securities` (`position.link_cash`, the reversal-pair correction) — only a posted flat row on the account of the trade's sign and exact net to the cent (a cash-moving trade always needs its price), dated in [trade, next business day + 5 days] — a link's window comes from the trade alone, `settle_on` never widens it — and with no live match on any row of its correction chain (the matcher pools the import original, so a bill can be settled through a row since corrected; the refusal and the 409 name the match and its remedy: reject a proposal, unmatch a confirmed one); any other row, an unknown id included, is a 422. Reversing the trade undoes the cash through the reversal pair: Purser's own row is corrected to a replacement whose two legs are zero (`position.undo_cash`), a linked one back to its category (`position.unlink_cash`); a cash row that is no longer a posted chain head is refused rather than undone. Over MCP, `record_sale(account, symbol, quantity, price, trade_date, settle_date, fees, proceeds_to, transaction_id, note, dry_run, force_cash)` (write scope) makes the same `record_event` `sell` call — the same validation, refusal (its message led by `cash_already_recorded` and the row's id), link and audit row; `dry_run=true` runs it inside a savepoint that is rolled back, with balance marks suspended (`balances.suspend_marks`: no lock on the global watermark, no recompute at commit, for writes that never happen), answering with the shares before and after, the cash and its settlement date, and the row the probe found (`already_recorded`), writing nothing; with `force_cash` the call and its dry run both name the row the cash posts over (`cash_probe_overridden`). Every trade checks its shares first (`_check_timeline` with the new event, before `trade_cash.plan`), so an oversell is the same 422 naming its date in the call and in its dry run. `reverse_position_event(event_id, note)` and `reopen_position(position_id)` (write scope, audited like their REST twins) are the REST reverse route and reopen, so an agent that recorded a wrong sale undoes it, shares and cash; a closed position reopens first (`PATCH /positions/{id}` `closed: false`, audited `position.reopen`, `position.updated` `change='reopened'`, refused with 409 while another position in the symbol is open or a later one exists), because a final sale's position is closed and reversing needs an open one. `review_batch` marks every row of a trade-cash lineage `securities_trade` (read once per batch, so a bank row escalated before a trade linked it is marked too) with `locked: {event_id, position_id}` naming the trade, and the batch's guidance (dropped with `include_guidance=false`) says what that means: mark it reviewed, or reverse the trade (reopening its position first), since the loop's usual fixes — `update_transaction`, `confirm_transfer` — are refused or wrong for it. A trade's cash row is locked (`_flat_legs`), out of rule candidates and schedule detection; it and the bank row a trade linked, with the correction chain between them (`ledger.trade_cash_lineage_ids`: a row with a system leg, or one whose chain's live head has one — one recursive walk back from those heads, reusable by a pool of chain heads as the single clause "the head has no system leg"), are out of the matcher's candidates, `list_unmatched(direction='posted')`, the register's Mark-paid picker, the transfer pool, schedule detection's history (`_history_rows`: a linked monthly sale is not a recurring deposit) and a conversion's merge (`transfers._counterpart_in`), and refused (422) by every explicit path that would part them from their trade — `_merge_transfer_pair` (REST confirm-transfer, MCP `confirm_transfer`, the auto-linker), `convert_to_transfer` (before its absorb, merge or in-place branch) and `_execute_match` (`match`, Mark paid, a confirmed proposal); the reconciler's pending-to-posted carry never moves a bill's confirmed match onto a successor a trade claims — the bill is released, pin kept (`match.unmatch` reason `successor_trade_cash`); `purge-feed-rows` refuses a feed row a live trade holds (`feed_repair._trade_links`, its dry run counting them as `trade_links`, the refusal naming each trade and the six steps that work: reopen the position if closed, switch a feed-sourced account to manual, reverse the trade, purge with `--include-corrections`, replay, record the trade again linking the re-imported row): purging the row would NULL its chain's lineage, so the trade could never be reversed; and it refuses any corrected feed row (a reversal names it: a recategorization, a rule, a reversed trade's link) unless `--include-corrections`, which purges the row's whole correction chain (one recursive walk forward; refused for a chain with a leg on another real account; the dry run counts the chains and lists those a person or an agent corrected, whose choice is lost), because purging the original alone NULLed its reversal's lineage and left the replacement a live head beside the replayed row, counted twice; the shared guarded delete NULLs `position_events.transaction_id` on surviving events that name a deleted row, the append-only trigger disabled for it like the posted guards (only a reversed trade's events can name one); every category-choosing path refuses a system account, and nothing is created at or under `equity` (`refuse_system_path`: `create_account` by path or `parent_id`, `ensure_category_path`, a close adjustment, a move), while the path-selected reports (`category_rollup`, `spending_summary` / `spending_baseline` with a subtree) read category types only (§3.2). `accounts.feed_balance_is_cash` (admin, `PATCH /accounts/{id}`, CHECKed to brokerage with `holdings_source='manual'` and validated under the account lock the source switch takes, so a switch to the feed committed meanwhile refuses it with a 422 rather than failing the CHECK; cleared with a basis pin when the account goes back to the feed or the flag is turned off) makes `drift._eligible` admit the account, so its feed balance is compared with its postings through the unchanged §7.3 machinery (live compare, emission gate, basis history and pin, discovered fields, `whats_new`); reconciliation and the pending re-check widening stay on the postings-balance types. | Phase 1a alone left the motivating account short: its postings held only the disbursements out, so its cash stayed negative until the sales that funded them were recorded — and a sale needs no lot machinery to move cash, only a price. A new non-category type rather than `income.opening_balances`' precedent because the reports filter on the category types, so trade cash is out of spending and income by construction instead of every sale counting as income. One flat posted row is the ledger's ordinary shape (balances marked, audit and events by the existing funnel), and `origin='system'` puts each one in front of a person, like a reconciliation adjustment. The cash posts on the trade date by default because the projection moves the shares on the trade date: posted at T+1, it left net worth short by the sale's value until settlement; the probe still looks to five days after T+1, where a broker books the cash. A *linked* sale keeps the bank's date, and a later `settle_on` posts Purser's cash later: between the trade and that date the cash is in transit (decision 104), so net worth stays whole. Cents, because the probe compares amounts exactly and a broker's cash (and the feed's copy of it) is in cents while fractional plan shares make `quantity × price` sub-cent. The probe takes only the shape a broker's cash row has because a wider one refused trades over rows a link cannot take (transfers, splits), leaving `proceeds_to='none'` — no cash at all — as the only way out; `force_cash` is the explicit, audited way past a true coincidence. The probe exists because many brokers already send "SOLD" cash rows: defaulting to `proceeds_to='cash'` there would book the proceeds twice, so the default is refused exactly when it would double count, and the link turns the existing bank row into the trade's cash without inventing a second one. The cash and the shares must move together or the account's cash and holdings disagree, hence the lock, the pool exclusions and reversal undoing both. The undo is a correction to zero because guardrail 3 makes a posted row's correction a reversal pair linked by `reverses_id` — an unlinked offsetting row would leave two live rows and no lineage — and because a reversal alone is a chain head while the row it reverses is not, so the heads-only running balances would show -X where every sum shows 0; with the zero replacement as the head, every reader of chain heads and every sum agree. The drift opt-in is opt-in because a brokerage feed's balance is usually the account's total value; for a cash sweep whose positions live in Purser it is the cash, the one figure the ledger can check, and the existing machinery checks it unchanged. `record_sale` exists because recording a plan's sales is an agent's job; it is the REST path itself, and its dry run is that path rolled back rather than a second computation, so the preview cannot disagree with the write. |
| 104 | **A broker's copy of trade cash Purser already posted takes it over at import; cash that lands after its trade is valued in transit, so a sale never dips net worth** (issues #408 and #421, migration 0043, §3.1/§7.1/§8; amends 103's "the probe runs when the trade is recorded" and its accepted dip; `position_events` stay append-only): (1) *the copy.* `importer._import_account`, on every import path, asks `cash.unclaimed_cash` for each new feed row on an account with trades: a standing trade whose cash Purser posted itself (live posted, origin `system`, no content hash, not a correction) of exactly the row's amount, with the row dated in [trade, `copy_window_end`] (five days after the later of `settle_on` and the next business day: the probe's window). A posted row is imported as usual, then linked as that trade's cash through 103's link (`position.link_cash`), and Purser's row is voided with `superseded_by` → the link's replacement, audited `position.feed_cash` (event, both rows, amount, fetch); the trade's event keeps naming Purser's row and every reader follows `superseded_by` (`cash.live_cash`: undo, review's `locked`, the purge's refusal, the projection). A pending copy is not stored (`skipped_trade_cash_pending`) while any standing trade's Purser-posted cash of that amount and window exists, taken over or not (`taken_too`), so the posted row takes over later and a re-import skips it again. Oldest trade first; one copy per trade; anything else is an ordinary row. Counts: `linked_trade_cash` (inside `imported`; sync, gap repair, refetch, backfill) and `skipped_trade_cash_pending` (sync). (2) *in transit.* `projection.in_transit` reads each trade event's live cash row and its date; when that date is after the trade, `core.projection_rows` adds the cash (account side: proceeds +, a funded buy's cost −) to the position's row from the trade date to the day before the cash date — the held row's market value, or a zero-share row worth only the cash once nothing is held — records it in `holdings_snapshots.in_transit` (NUMERIC(20,4), manual rows only, CHECK), makes the cash date a change date — in the account's current period even when it is after today, so the set that ends the transit is written ahead and the cash never counts twice on the day it posts (#498 review; every reader takes the newest set at or before its day, `holdings_set_on` defaulting to the ledger day and `readmodel.v1_holdings_latest` bounded by `readmodel.ledger_today()`, migration 0045) — and counts only effective events. A held row with no value stays without one. `latest_holdings` keeps a carrier row; `list_holdings` lines and `HoldingOut` carry `in_transit`, which `unrealized_gain` leaves out. | #408: a broker that sends "SOLD" rows delivers them a day or more after the trade, and an agent recording a sale from the broker's activity page often does so first, so the copy arriving later was the common case and the money was counted twice until someone noticed. Linking at import was the issue's preferred fix; an event-and-review alternative would leave the double count standing until a person acted. The copy is IMPORTED and then linked, rather than stored already booked to `equity.securities`, so the bank row's original never carries the system leg: when the trade is reversed the row gets back the category it was imported with and is an ordinary row again (free for a purge), exactly like a row linked by hand. Purser's row is voided through `superseded_by` because a posted row's only allowed mutation is that one (a transfer merge's), and because events are append-only the trade cannot be re-pointed: following `superseded_by`, the lineage pointer matches already follow (decision 69), keeps one source of truth. A pending copy is skipped rather than stored because a link takes only a posted row and a pending stored beside Purser's cash would double count until it posted; skipping it whenever such cash exists, taken over or not, is what keeps a re-import of the same payload from storing it later. #421: the issue offered moving a cash-moving trade's shares to its cash date (option 1) or a correction primitive that re-dates the cash (option 2, which changes the register and reconciliation, against the bank's dates). Option 1 was not taken because §8 counts shares on the trade date everywhere — the timeline, the oversell and overlap checks, `opened_on`, the price spans — and a share count recorded between the trade and the cash date (a re-count from the broker's holdings page, which already shows the sale) would then subtract the sale twice, silently: holding 412.5, selling 100 linked to a T+2 row and re-counting 312.5 on T+1 would leave 212.5. Valuing the cash in transit keeps both dates as they really are — the shares the broker shows on the trade date, the cash on the bank's date for reconciliation and the drift check — and is what a broker shows too (unsettled proceeds). It lives in the projection because every reader of holdings value (net worth, its daily series, account surfaces, Grafana's latest view) already reads the projected rows; a column, not a folded-in number alone, so an agent can tell cash from shares and the gain stays the shares'. |
| 105 | **One ledger day: the calendar date in the household time zone, default UTC; instants stay UTC** (issue #471, §2/§3.1/§7.1/§9; migration 0044): new setting `timezone` (IANA name; env `PURSER_TIMEZONE`, runtime override through `/config`, admin scope, audited `config.update`; an unknown zone is a 422, and an unknown env zone stops startup; `GET /clock`, read scope, returns `ledger_today` and `timezone` so a client that dates its own writes — the Positions forms — uses the server's day, #496 review). `purser.clock.ledger_today()` is the only source of "today" for calendar-day decisions across the package, `clock.ledger_date()` turns an instant into a day (an account's close date); the 63 former "today" call sites used `date.today()` (host-local: schedules, suggestions, matching, transfers, reporting, seed, lifecycle) or `datetime.now(UTC).date()` (UTC: digest, net worth, review, reconciliation, holdings, feed staleness, MCP/REST defaults), and 8 close-date and switch-date conversions took a UTC timestamp's UTC date. SQL: `readmodel.ledger_today()` reads the override, else `ledger_clock.env_timezone` (written by every startup), else UTC; `v1_forecast_daily` starts there. Unchanged on purpose: instants (`datetime.now(UTC)`), job times (UTC crons), the dates of imported rows (epoch → UTC date; a fetch's UTC day for its snapshots, decision 94), and the SimpleFIN window (bounds at UTC midnight, now explicit rather than host-local; the Bridge's 90-day reach counted from the UTC date). | Owner decision 2026-11-08. Two definitions of "today" agreed only on a UTC host: on any other host the evening hours put schedules a day behind the digest, and one surface could call a bill late that another still listed as coming. One setting the household chooses is the only definition that is right everywhere; UTC as the default keeps every existing install on the day it already had, since production containers run in UTC. Job times stay UTC because the train is ordered around the Bridge and the 06:45 matching job, not around the household's evening. Imported rows keep their UTC dating so a re-import stays idempotent and no stored row moves; the fetch window follows the rows' frame, so a window never misses a day of them and never asks the Bridge for more than it serves. |
| 106 | **Every multi-day SimpleFIN request pages at the Bridge's recommended 45 days** (issue #490, §7.1; amends decisions 32 and 70; no schema change): `BRIDGE_PAGE_DAYS` = 45; first sync 88 days in two pages; gap windows, backfill windows, outage repair and `refetch` page at 45 days; the pending widening reaches at most 44 days; sync counts sum every page. | The Bridge answers longer requests with "Requested date range exceeds recommended range of 45 days. In the future, this may be capped." Following upstream guidance before the cap lands means a cap never silently truncates a first sync, a backfill or an outage repair. 88 days for the first sync keeps three monthly occurrences for recurrence detection in two requests (90 would need three because pages overlap by a day). The pending widening shrinks from 90 to 44 days: a pending open for over six weeks on a cash or card account is rare, and widening for it would cost a second page on every sync. Backfill keeps its 180-day empty-history rule and a similar per-call reach by doubling its page counts; each page still counts against the 24-a-day budget. Summing counts across pages is the only truthful report once a first sync is paged: counting the final page alone reported a first sync's history as nothing imported. |
| 107 | **Hand-tracked positions may track tax lots, and accounts may hold equity awards, as a sub-ledger that never changes how shares, cash or net worth are counted; bulk captures are previewed, hash-bound, idempotent and never infer a sale** (issue #393, migration 0046, §3.1/§8/§10/§13; amends decision 8 and the §13 non-goal "lot-level investment accounting" for hand-tracked positions): new `lots` (opened by one event or adopted from one capture; encrypted reference and plan label with blind indexes; basis per share and total or unknown; identity immutable by trigger, never deleted), append-only `lot_dispositions` (tied to `sell`/`transfer_out` events, inert once reversed), append-only `holdings_captures` (as-of, captured-at, completeness, keyed request and content hashes, plan hash, raw payload in `raw_fetches` `source='capture'`), `awards` and `award_vests`; `position_events` gains `vest` (net shares, `gross_quantity`/`withheld_quantity`, fair market value as price) and `transfer_out` (no price, no cash). Invariants (`core.lots.check`, after every write through `_check_timeline`): no lot below zero, counted lots never above the position on any day (the rest is unallocated, derived), disposals only from live drawable lots, every disposal fully allocated once lots can be drawn on. Allocation: specific (lot id, broker reference or `unallocated`) or fifo/lifo/hifo (never reaching unallocated shares; hifo refused with an unknown basis). Exact basis conservation (the emptying disposal takes the remainder); proceeds are the sale's cash in cents, split by largest remainder (exact, never of the other sign); a given total basis is authoritative and derived figures must fit their columns; term long only after the anniversary; reversing a lot's opening event voids the lot, freeing its reference. A lot-tracked position's cost_basis is its lots' remaining basis (NULL with any unknown or unallocated share), in every reader and the projection. Captures: dry run returns the plan and a keyed `plan_hash` over request, plan and state digest; commit under the account lock recomputes and refuses a different hash (409 `preview_stale`) or conflicts (409 `capture_conflicts`, unless `skip_conflicts`, per symbol), archives raw first, records, applies; an exact retry is a no-op, a repeat observation records freshness only, captures are ordered by as_of then captured_at; decreases, increases, missing rows (complete), totals below the count, basis differences, ambiguous identities, partial captures beyond the unallocated shares and out-of-order captures are conflicts; a complete capture recounts only UP. Vests: event + lot, or a checked link to a held lot with no new shares, or (all withheld) neither; duplicate refused unless forced; identical retry no-op, different figures 409. One entitlement calculation (reported baseline kept when omitted and counting recorded vests up to its date, recorded vests after it, schedule, cancellations; unvested remaining, scheduled, unscheduled, or unknown) bounds every award path. Awards are never read by net worth. The migration's downgrade refuses while any lot, award, capture or new-kind event exists. References are external ids under decision 91. | Owner decision 2026-11-15 (Mike approved amending decision 8 / §13 and building the provider-neutral API; the broker side — logging in, reading pages, scheduling — stays with the agent). A broker's lot list is the only complete account of an equity-plan holding and its basis; average cost misstates both. A sub-ledger keeps every existing guarantee (the projection, cash, net worth, simple positions) unchanged and puts the new rules in one checked place every write path passes through. Captures come from an agent reading pages, so a missing or partial page must never become a sale or a deletion: anything the book cannot explain is a conflict a person or the agent resolves with an explicit, audited, reversible write. The hash binds a commit to the state its preview saw, so two writers or a change in between cannot apply a stale plan. Awards stay out of net worth because unvested units are not owned; linking a vest to an already captured lot is what keeps a vest from being counted twice. |
| 108 | *(amended by 142: a schedule's auto-confirm rule may settle an estimated occurrence; by 144: an accepted detected schedule is declared, not inferred)* **Certainty belongs to each occurrence and each dimension** (#512, migration 0047; amends 55, 65, 80 and 85): immutable original snapshots, encrypted evidence/history, independent confirmation, matched-actual provenance and variance; uncertain or ambiguous matches require review, and unmatch preserves confirmation. | A recurring rule and an amount edit cannot establish this occurrence's amount and date independently. Keeping evidence separate from posting preserves the immutable ledger and prevents double counting without losing the estimate that led to the payment. |

| 109 | **Projected certainty uses schedule plus recurrence date, independently of value calculation** (#518, migration 0048, §3/§6). Slot evidence is metadata-only, retains a first observed projection, and transfers to the instance with history on materialization. New instance evidence distinguishes value overrides from certainty-only annotations; existing classifications remain compatible. | A fixed planning amount need not be known, and distant projections have no transaction UUID. Preserve forecast values while making uncertainty and its evidence visible through REST, MCP and the UI. |
| 110 | **A scheduled transaction is entered as a payee and a memo; its name is derived** (issue #534, migration 0050, §3.2/§6; amends 79): `schedules.memo_enc` (encrypted narrative, nullable); `schedules.resolve_labels` derives the label `name` = memo, else payee, else (transfer) the counterparty account's name, and refuses a flat schedule with neither payee nor memo; create, update and suggestion drafts (`ScheduleDraft.memo`, optional, so stored drafts still parse) take `payee` and `memo`; `name` is still accepted and, sent without a memo, splits — a transfer's memo, a flat schedule's payee when none is sent, otherwise its memo unless it normalizes to the payee; on update `""` clears payee or memo and fields not sent keep their value; REST `ScheduleOut` and MCP `list_schedules` return `payee` and `memo` (memo is a description path and a privacy narrative); migration 0050 splits stored names by the same rule, finding or creating the payee by blind index, and leaves `name_enc` unchanged because the derived label equals the old name in every case. | Quicken-style scheduled transactions have a payee and a memo, and the admin form had a single "name" doing two jobs: the instance description and, for payee-less bills, the payee. The payee was accepted on write but never returned, so the form could not show or keep it. Deriving the label keeps every reader of `name` (instance descriptions, decision 79's relabel, the forecast, the digest, privacy scrubbing, suggestion fingerprints) working unchanged; keeping `name` as an accepted input keeps connected agents working without a breaking tool change. |
| 111 | **The daily sync time is a clock time in the household time zone** (issue #556, migration 0051; amends 105): `sync_schedule`'s daily `hour`/`minute` are read in the household `timezone`, and `feed.sync_daily`'s daily trigger runs in that zone, so it keeps its clock time across daylight-saving changes (a skipped time runs an hour later, a repeated one twice); the interval presets and every other job stay on UTC times; a `timezone` change (set or reset) reschedules the sync; migration 0051 converts a stored daily UTC time with the day's offset, and writes the default's 06:30 UTC as an explicit local time for a non-UTC household with no stored schedule, so no install's sync moves; the admin page shows and sends the stored time as is. | People set the sync for a time of their day ("before I wake up"), and a UTC time moved it by an hour twice a year. The rest of the job train is ordered relative to itself, not to the household's day, and keeping it in UTC keeps that order fixed; the sync was the one time a person picks. |
| 112 | **An admin can ignore an unmapped feed account; the mark changes reporting only** (issue #560, migration 0052, §7.1): `ignored_feed_accounts(connection_id, external_id)`; `POST /connections/{id}/ignore`; `/discovered`, the inventory and `feed_status` honour it; mapping clears it; the setup card asks for mapping only until the first account is mapped, and an account delivered later is raised by its own Dashboard notice until mapped or ignored. | A joint account arrives once per bank login that can see it. The second copy could only be mapped to a new account (double-counting it) or onto the first copy's account (moving the feed between logins), so it stayed "unmapped" for good, kept first-run setup open and was reported to agents as a new account on every check. Keyed by the feed's own id rather than a link to the account it duplicates, so it also covers accounts that are simply out of scope, and it stores nothing the archive does not already hold. It never gates import: unmapped accounts were not imported before either. |
| 113 | **A hand-valued asset is a ledger: a change in value is an entry against `equity.revaluation`, and "worth X on D" is reconciliation** (issue #566, migration 0054, §3.1/§3.7/§8/§10; amends 42, 71, 73 and 81 for property; owner-approved 2026-11-21): property leaves `VALUATION_TYPES` (loans stay); `assets.record_value_change` posts signed changes with an optional note and retry `reference` (`asset_value_changes`, UNIQUE per account); reconcile accepts property and posts its difference against `equity.revaluation`; `reverse_value_change` undoes either through the reversal pair; a feed-mapped asset's reported balance becomes a value change; 0054 converts stored property valuations into entries. MCP `record_value_change`, `reverse_value_change`; `reconcile_account` takes property and `note`; `record_valuation` refuses property. | The owner tracks a house as an asset ledger whose value moves by +/− amounts, the way a balance does, with a monthly estimate applied as a reconciliation. The snapshot model could not express that: a retried job duplicated rows (and before #565 a same-day pick was random), a wrong figure could never be removed, any transaction on the account was hidden behind the latest valuation, so purchase and improvements had no place, and closing a valued asset posted its leftover to an expense category. As a ledger, every existing guarantee applies unchanged — running balances, reversal-pair corrections, backdating, reconciliation's idempotent retries and live staleness — and the change rows reuse the system-leg exclusions decision 103 built for trade cash. A target stays a calculator, not the stored fact, so a backdated change never needs a target rewritten. Loans keep snapshots: a mortgage feed reports a balance and nothing else, which is exactly what a snapshot is. |
| 114 | **An asset has a kind (a label and an icon), money put in is kept apart from gains, and a loan can name the asset that secures it** (issue #567, migration 0055, §3.1/§8): `asset_details` (kind, acquired_on, encrypted description), `equity.capital` for `kind="capital"` value changes, `accounts.secured_by_id` on loans with `equity` on the asset; MCP `update_account(asset_kind, secured_by)`, `record_value_change(kind)`, `list_accounts` asset fields. | The owner wants every hand-tracked thing — a house, a car — to say what it is and show it, without types multiplying: the account type stays `property` (agents and integrations name it) and everything that differs between a house and a car is presentation. The purchase price is not appreciation, so booking it against `equity.revaluation` would report the whole price as a gain; a second system account keeps "money put in" and "gain" separable by construction, which the sale flow (#569) reads. Equity is the number a person asks for about a mortgaged house; storing the link on the loan (one asset per loan, many loans per asset) answers it without a join table. |
| 115 | **An asset's value can go stale: a per-asset limit, an event once per stale value, and a live `whats_new` list** (issue #568, migration 0056, §3.1/§8): `revalue_after_days`; last stated = newest live value entry or reconciliation; daily `assets.stale_check` at 07:20 UTC emits `asset.stale` (dedup account + last date); `whats_new.stale_assets`. | An asset valued by an outside job (a monthly estimate) can stop updating without anyone noticing — the job's own failure alarm may not fire if it silently writes nothing. Purser sees the effect directly: no new value. A reconcile that matched counts, because the monthly job sends the same figure when the estimate did not move and must not trip the alarm. The event follows `price.stale`'s once-per-transition rule; the brief reads the set live so it keeps naming the asset until fixed. |
| 116 | **An asset is sold by recording its proceeds as transfers out and closing it on the sale date; what is left is its last change in value** (issue #569, §3.4/§8): `dispose(as_of)`, the property branch of `close_account` (value change, not a category), `gain`/`money_put_in` on asset surfaces; MCP `dispose_asset`. | The proceeds are bank reality the feed delivers, so they are recorded where they land (a transfer from the asset), not re-entered as a sale price; the residual is then exactly gain or loss including selling costs, and a write-off is the same call with nothing recorded. Dating the closing entry on the sale date keeps net-worth history right when the sale is entered late; routing it through `equity.revaluation` keeps it out of spending, which the generic close's adjustment category would not. |
| 117 | **Purser is supported on the machine it runs on and on the home network over plain HTTP; it has no certificate support, and anything beyond the home network is the operator's own reverse proxy, untested** — *amended by decision 132: the machine's other exact names, listed in `PURSER_ALLOWED_HOSTS`, are accepted besides the public URL's host, so "one address everywhere" no longer applies* (issue #581, §9; no schema change; owner-approved 2026-11-21): Compose publishes on `127.0.0.1` by default; `PURSER_BIND_ADDRESS=0.0.0.0` with `PURSER_PUBLIC_URL=http://<host address>:<port>` is the home-network setup; `PURSER_HOST_PORT` moves the published port; the MCP Host guard's 421 names the address to use; a freshly minted token is shown with per-client connection steps (the wizard and Settings -> Agents & API), so it need not pass through a chat. Linux needs Docker already installed; macOS gets `scripts/install-docker-macos.sh` (Colima). | The people who install Purser with their own agent mostly have no domain name, certificate or reverse proxy. Every client that can reach a home server at all (Claude Code, Codex, Gemini CLI, OpenClaw, Claude Desktop through the `mcp-remote` bridge) works over plain HTTP, verified with each; the clients that cannot (claude.ai's and Claude Desktop's connector dialog, the ChatGPT app) connect from the vendor's servers and would not be helped by any certificate. A self-signed certificate was rejected: each browser and each client trusts it separately and differently, the failure is an opaque TLS error, and the usual way out is to turn verification off, which is worse than HTTP on a trusted network. The cost is stated in the docs: the admin password and tokens cross the home network unencrypted. Decision 52 stands: tokens are still minted only by an admin; what changed is where the token goes next. `tests/e2e/run_setup_drill.py` runs the setup guide's own commands on a fresh host, plays the person, connects each client and repeats it from a second machine. |
| 118 | *(amended by 141: un-split and resurrected rows carry no review mark; a bank row back with no category needs review)* **A split is the row plus category and `[Account]` lines that sum to its amount; it carries a split marker and is never a transfer; an account line may be backed by that account's bank rows, merged with lineage** — *amended by decision 130: "split like last time" reads the payee's alias group, and un-split keeps the row's review mark* (issue #590, migration 0057, §3.1/§3.3/§4/§5/§6/§10; amends 87, generalizes 62's classification): `transactions.split_account_id` names the split's own account and is set on every split and its reversal (0057 backfilled decision 87's shape); `core.expand_split` takes category and account lines (`SplitLine.is_account`), refuses a line on the own account, and stays zero-sum by construction; `core.transfer_shape(split=True)` and `split_line_count(legs, split_account_id)` read the marker, so `transfers.transfer_shape`/`is_transfer`/`split_lines`, unlink, conversions, the purge, the transfer pool and the matcher (own leg only; no "two real legs" pool entry for a split) never treat a split as a transfer; `splits.split_transaction` (create or replace) and `splits.unsplit_transaction` (back to one category, the placeholder by default) are write scope, never token-less for a split, audited `transaction.split`/`transaction.unsplit`, evented (`transaction.split` records each line's backing rows and prior statuses; `transaction.unsplit`; `transaction.split_backing_posted`), `dry_run`-able; a posted row goes through reversal + replacement (the hash stays on the corrected original), a manual pending in place, and a bank pending, an expected row, a transfer, trade cash and closed accounts are refused; an account line's `backing_ids` merge live one-sided bank-line rows on that account (no live match, not a split or transfer, summing exactly to the leg) like `confirm_transfer` merges originals, a re-split re-points the rows it keeps and restores the rest, un-split resurrects each as a clone with its prior status, content hash and review mark (`transfers.resurrect_original`, shared with unlink); bank pendings may back a line, and `splits.carry_posted_backers` (beside `reconcile_vanished_pendings` on every sync) hands a merged pending's place to its posted successor when the bank posts it under a new identity (same identity: the importer skips it); nothing backs a line automatically; a split with backing rows refuses a manual void, and the account and feed purges remove splits first; `suggestions.kind` gains `split` (`SplitDraft`, fingerprint `split:<correction root>`, `splits.sync_split_suggestions` after each feed import and in the daily job: the payee's last live split on that account within 120 days, made by a person or an agent, for a downloaded posted row within 30 days; the difference on the largest category line; one exact backing row per account line when exactly one exists; accept / `edit_then_accept` with `lines` apply through `split_transaction`; reject `exact` or `counterparty` = payee on that account; never automatic); REST `PUT|DELETE /transactions/{id}/split`, `GET /transactions/{id}/split/candidates` (±7 days, `BACKING_WINDOW_DAYS`), `TransactionOut.split_account_path`, `TransactionDetail.split`, `DecisionOut.split_transaction_id`; MCP `split_transaction`, `unsplit_transaction`, `get_transaction.split`, `decide_suggestion` `split{transaction_id}`; `readmodel.v2_transactions_flat` reports a split's own leg, no category and `is_transfer` false; the register's split editor and the inbox's split card | Splits were read-only QIF artifacts while the commonest real case — a paycheck spread over gross pay, taxes, benefits, pre-tax and Roth 401(k) contributions and a second bank — needs lines that reach other accounts. Quicken's model (a line is a category or an `[Account]`, lines add up, an account line matches that account's download) is what users expect, and backing by merge with lineage is the same structure as a confirmed transfer, so double-counting is impossible by construction and un-split is exact. Once lines reach other accounts the postings no longer say what the row is — one category line plus one account line is exactly decision 62's loan payment, and decision 62 deliberately classifies by shape — so a marker is required; a nullable column set at insert (never changed on a posted row) is the least invasive form: it rides the existing posted guard, one test classifies QIF and user splits alike after a backfill, and naming the own account answers "which leg is the bank's" without a posting-order or role column. A side table would add a join to every classifier for no gain, a posting role column would put state on immutable postings. Bank pendings may back a line because some 401(k) feeds send pending-forever rows per fund; refusing them would leave those accounts double-counted. The same-identity post is already harmless (the identity is held) and the new-identity post reuses the reconciler's own successor rule, so a later posted row cannot double-count. A bank pending is not split itself: its posted row replaces it and would void the split, stranding its backing rows. Automatic backing of later rows was left out — the absorb machinery keys on transfer sides, and a wrong automatic merge is balance-neutral and invisible to the drift check (decision 46's reason for gates); the card and the candidates list make the explicit path cheap instead. |
| 119 | *(amended by 141: a true-up never needs review; the register label keeps it visible)* **"Securities trade" is a user and rule choice on feed-holdings brokerage rows, a manual mark proposes a rule, and a visible balance true-up keeps such an account's cash in step with its broker** — *amended by decision 130: the true-up trusts the stored holdings set by its content, not its fetch* (issue #591, migration 0058, §3.1/§3.2/§7.4/§8/§11; amends 103 and 67's shape for a new kind): `PATCH /transactions/{id}` and MCP `update_transaction` take `securities_trade: true` (never `equity.securities` as a `category`), the register picker offers it on a brokerage register whose holdings come from the feed; it is the ordinary category edit (in place or the correction pair) and is refused on any other account, a hand-tracked one included, on transfers, splits and expected rows; a category changes it back; only a row a recorded trade holds (`ledger.held_by_trade`) stays read-only (`TransactionOut.securities_trade_locked`). A categorize rule may target it (`securities_trade`, `RuleOut.securities_trade`) only with a non-empty `account_ids` of feed-holdings brokerage accounts; it runs at import, in the nightly pass and through apply-history like any categorize rule. A mark upserts one `trade_rule` suggestion (`source = mark`; `TradeRuleDraft`: account, payee-or-description prefix of the first two words, direction; fingerprint over the account, the text's blind index and the direction; rejection remembered, `counterparty` = the account; accept → a DRAFT rule plus `projected_matches`). After every sync, a feed-holdings brokerage account with `accounts.balance_true_up` on (default on there, CHECK; write scope on `PATCH /accounts/{id}`, MCP `update_account`, the account settings) whose balance, balance date and holdings came in the same fetch gets one posted `origin = system` transaction against `equity.securities` for (balance − holdings value) − postings when that is a cent or more, dated the balance date, recorded in `brokerage_true_ups` (UNIQUE per account and fetch), audited `account.balance_true_up`, evented `account.balance_adjusted`, labelled "Balance adjustment (invested cash)"; skipped and recorded with its reason on stale, mismatched, partial, unpriced or foreign data, closed or hand-tracked accounts, the switch off, or a fetch that already adjusted the account. Seeds `income.gifts` and `income.employer_contributions` (`categoryseed.seed_categories`: those paths only, once, under an existing parent). | Brokers word buys and sells differently, so a detector would guess; the owner decided users mark rows and write rules, and the inbox proposes the rule a mark implies, gated like every rule (decision 67's visible, rejectable proposal instead of a hidden memory). An explicit flag rather than accepting the path as a category keeps `equity.securities` out of every category namespace — the one place it is chosen says so. Hand-tracked accounts are refused because their trades are position events whose cash links the row (decision 103): a mark there would move cash without shares and slip past the double-count probe. The read-only rule moves from "has a system leg" to "a recorded trade holds it", so a person's own mark is as reversible as any category while the cash and the shares of a recorded trade still move together. The true-up exists because a feed that drops a buy row leaves the account above the broker by exactly that amount and no category fixes cash; computing it from the same fetch's balance and holdings, and refusing anything stale, partial, unpriced or from another fetch, keeps it from chasing market moves or double counting; booking it to `equity.securities` keeps it out of spending and income, a system leg keeps every automatic pass away from it, the review set and the register label keep it visible, and the per-account switch covers a broker whose balance and holdings do not agree. |
| 120 | *(amended by 129: an overlay account's `low`/`high` rank every day its reported balance moves, not the sampled points; `/balance/series` no longer carries the overlay in `opening`)* **The admin chart reads the REPORTED balance per sampled day, not the postings series** (issue #594, §3.5/§8; builds on 51): `GET /accounts/{id}/balance/history` (read scope) samples `[start, end]` with `core.sampling.sample_dates` on its own ladder (`networth.CHART_INTERVALS_DAYS`, cap `CHART_MAX_POINTS` = 400: a year is daily, five years weekly) and values each date with `networth.account_balance_series`, so every point is the balance the account header, MCP `balance_history` and net worth report — holdings added for brokerage, valuations for loans. `range` (1m, 3m, 6m, ytd, 1y, 5y, all) names a window ending on the ledger day; explicit `start`/`end` win. `start` clamps forward to `networth.account_first_activity` (first running-balance row, holdings snapshot or valuation). `change`, `change_pct` and `low`/`high` are computed server-side in Decimal: a postings account ranks every active day (`window_extremes`, decision 63); an overlay account ranks the sampled points, because its value also moves on days with no posting. | `/balance/series` is the per-change postings history (decision 51) and carries the overlay only in `opening`, so a chart drawn from it shows a brokerage account's cash alone and a loan's postings instead of its valuations. Reusing the one series function keeps the chart and every other surface on one answer. A REST read is not token-budgeted (guardrail 6 governs MCP), so the chart can be daily for a year where `balance_history` stops at 31 points. The server does the arithmetic so the SPA never adds or divides money (guardrail 1); the SPA turns strings into numbers only for pixel positions. |
| 121 | **The admin holdings table is computed on the server, and its totals count only lines whose gain is known** (issue #595, §8): `GET /accounts/{id}/holdings/summary` (read scope, brokerage only) returns the newest set (`latest_holdings`, feed or manual) with per line the unrealized gain (`core.unrealized_gain` on the value less any cash in transit, decision 104; none for a cash-only carrier row), its percent of cost basis, and its weight as a share of `total`; plus `cash` (the postings basis of `reported_balances`), `market_value`, and `total` = cash + market value, which is the reported balance (decision 50). `cost_basis`/`unrealized_gain`/`gain_pct` total only the lines whose gain is known; flags (`stale_price` per decision 89, `no_price`, `unpriceable` per decision 92, `value_out_of_range`) mirror MCP `list_holdings`. Lines are largest first. | A feed account had no holdings view in the admin UI at all, and the Positions tab exists only for hand-tracked accounts. Gains, percentages and weights are arithmetic on money, which the SPA never does (guardrail 1). Totalling only known gains is what keeps a feed line without a basis from reading as a 100% gain; the market value still totals every valued line so the table ties out to the balance. |
| 122 | **A person creates the agent's token, and how it reaches the agent is that person's choice** (issue #582, §9; no schema or API change): the admin mints the token in the wizard or on Settings -> Agents & API (decision 52 stands); the page and the setup guide offer two equal ways to hand it over, the per-client steps on the agent's machine or a paste to the agent, each with one sentence on what it means, and steer to neither. No request-and-approve flow, no token minted from the host's command line and no OAuth authorization server are built. | The person is already in the wizard when the token step comes up, so creating it there keeps the one moment at which a human grants an agent access and needs no new surface. A request-and-approve flow would add an unauthenticated endpoint and the risk of approving the wrong request to save one paste; a host command would remove the approval. Where a `read + write` token is kept is the owner's call: it is revocable, carries no `admin`, and is only usable where Purser answers, which is the machine itself or the home network (decision 117). The guide therefore discloses that a pasted token is kept in the conversation and sent to the model provider, and does not forbid it. |
| 123 | **A bank-fed account starts from the bank's reported balance: one system entry against `equity.opening_balances`, derived by Purser, which gives way when older history arrives** (issue #585, migration 0059, §3.1/§7.5/§10; amends 61's "never an importer side effect" for this entry only; owner-approved 2026-11-22): `account_starting_balances` (one per account: the fetch, the bank's figure, the two ledger sums when it was set, basis, horizon, amount); `amount = reported - before(basis) - rows dated before the horizon`, dated the day before the earliest row; the map form asks for it by default on a new account (`MapRequest.starting_balance`, off in the API), `POST`/`DELETE /accounts/{id}/starting-balance` and MCP `set_starting_balance`; `reseat` after every sync, backfill, refetch, replay, manual import and mapping; refused on a reconciled account that differs from the bank; audit `account.starting_balance`, event `account.starting_balance_set`. | The setup guide had the agent read the bank's figure and derive three arguments for `reconcile_account` by rule (the bank's date, a sign flip for a card, the basis), skip an account whose bank dates its balance a day ahead, and ask the human to import older history first, because a later import put the account off again: guardrail 6 forbids designing a tool that makes an agent do arithmetic, and the card path was the one a wrong sign doubles. It also booked the whole pre-history balance as an expense-category plug dated the day of setup, so a balance series jumped that day and a reconciliation claim existed that no statement backed. A starting balance is a different fact from a reconciliation: nobody states it, it is what the feed cannot deliver. Deriving it in Purser removes every argument; dating it before the first row makes history read right; booking it to a system equity account keeps it out of income and spending, and reuses the exclusions decision 103 built; keeping the facts it was derived from lets it yield to older history by exactly the rows that arrive, so history can be imported at any time and no balance from the feed's first row on ever moves. That automatic change is the amendment to decision 61: it is confined to this entry, to rows dated before the horizon and to a basis the drift check learned before any reconciliation; an in-window row still surfaces as drift, and a statement claim is still only ever written by a person or an agent acting for one. Asked for in the form rather than defaulted in the API, so a mapping made by an API client or a test does exactly what it did; refused rather than forced on a reconciled account, whose claim it would silently invalidate. Decision 119's brokerage true-up is the precedent for a visible, system-origin entry that Purser derives from the feed's balance and keeps in step. |
| 124 | **A scheduled run that never happened is run once when Purser discovers it, with no setting** (issue #584, §7.1; no schema change; owner direction 2026-11-22): a run the scheduler drops for lateness (`EVENT_JOB_MISSED`) is run once by a single catch-up, in registry order; at startup, the sync runs once (with the matching pass after it) when the latest slot before the process started has a non-disabled connection with no fetch and no recorded failure since. | A laptop is the common macOS host, and one asleep at 06:30 that woke more than an hour later got no sync that day, no matching and no word of it: `misfire_grace_time` (decision from #185) exists so a late job still runs, but past it the run was simply gone, and a scheduler started after a slot never knew of it. The owner asked for the plain rule: sync when a missed one is discovered, and once however many were missed. `coalesce` already folds a backlog into one run, so hearing the scheduler's own missed event needs no clock arithmetic and covers every job; the startup case has no such event, so it reads what is stored, and only the sync leaves any (a fetch time, a failure event). Counting a recorded failure as an attempt keeps a bank that needs a new login from being re-fetched at every restart, which would spend the Bridge's 24 fetches a day on deploys. No setting, because there is nothing a person would tune: the grace window already says when a run is late, and the answer to a missed run is always one run. |
| 125 | **Privacy with agents is the agent's per-call choice: `withhold` on MCP and REST, nothing withheld by default, and the audit says when it was used** (issue #613, migration 0060, §3/§9/§10; amends 91): the two settings (`privacy_purchase`, `privacy_amount`) and the Settings card are removed, their rows deleted, and their env vars ignored with a startup warning. Every MCP tool and REST read route that emits payees, narrative or single amounts takes `withhold` (payee · description · amount); `include` keeps only `external_ids`. REST read routes declare their emits structurally (`disclose(...)`), are scrubbed centrally after serialization, accept payee references as inputs, and gain `POST /transactions/present`. Every integration call row records `{requested, withheld, identifiable}`, with the first and last as filterable columns. | The intended design was an option the agent turns on when a question does not need the details; the settings inverted it. Most financial questions need payees or amounts, so a default that withheld them was overridden on almost every call, and "by default" read as a guarantee. The agent knows the question; the audit shows what it chose and what was identifiable, on both surfaces. A cooperative aid, not a barrier, as before: scopes limit access. |
| 126 | *(amended by 134: a line onto an account that already takes a feed needs `replace_feed` and admin)* **Agents map bank accounts, from a proposal Purser derives from what the feed states** (issue #583, §7.1/§9/§10; amends 100's "discovery and mapping stay admin" for mapping; no schema change; owner direction 2026-11-22): `feed/proposals.py` proposes name, type (with `type_basis` holdings \| name \| balance \| default, and `confident`), path and starting balance for every delivered account nothing takes, and `ignore` for the same account through a second login; `POST /connections/map-accounts` and MCP `map_feed_accounts` (write scope) answer the plan, or apply lines that name accounts by an opaque `ref`, as one all-or-nothing batch with an exact dry run; the admin form starts from the same proposal. | Mapping was the heaviest step a person had left in setup: one form per bank account, with a type nobody can change afterwards and a path to think up, while the agent that installed Purser could not help. The owner's direction was that agents should do it and that Purser should fill in what SimpleFIN already knows. The protocol states no account type, so the type is derived, and derived on the server: one rule for the person's form and the agent's plan, with the reason attached, instead of a client-side guess from the name alone or an agent inferring it from balances it is not shown. The bank's own word for the product comes first and holdings decide only when the name says nothing; where they disagree the proposal is marked unsure rather than resolved by rule, because the drill showed a rule either way is wrong for some bank. An opaque ref lets an agent name an account without the bank's id, and the plan needs no balance in it, so decision 100's withholding stands unchanged. Write scope, not admin, because it decides what is in the user's own ledger, as a category or a starting balance does (#436); connection management stays admin because it holds the bank credential. A batch rather than one call per account, so the agent shows the person one table and applies what they agreed to, and all-or-nothing so a half-applied plan never has to be explained. There is no undo, because removing an account is deliberately not an API operation (decision 33): the plan, the marked uncertainty and the dry run are the safeguard, and the tool says so. |
| 127 | **A stock split is a position event with a whole-number ratio that takes effect at the start of its day; lots keep their basis and term, a stale pre-split close is divided by the ratio, and cash in lieu is a linked sale** (issue #624, migration 0061, §3.1/§8): `position_events.kind` gains `split` (`split_numerator`, `split_denominator`, 1..1,000,000, never equal; quantity 0, no price, fees, basis or cash) and `in_lieu_of` (a sell that is a split's cash in lieu, one per split). The count becomes the exact product rounded to six places half to even; the running basis and every lot's remaining basis are unchanged, so basis per share is divided by the ratio, and acquisition dates and terms stay. Lots counted the day before split together by largest remainder from the rounded total. A close dated before a split in effect is divided by its ratio wherever a position is valued. `cash_in_lieu` sells the fraction (post-split count less its whole number) at a price whose proceeds are exactly that cash, recorded and reversed with the split; reversing the sale alone is refused. REST `POST /positions/{id}/events` `kind: split`, MCP `record_split`, the Positions tab's "Record split". | Brokers state splits as new-for-old ratios of whole numbers; storing the ratio (not a share count or a decimal factor) keeps a 1:3 split exact and lets every reader re-derive the counts. Start-of-day effect matches the exchange: the effective date is the first day shares trade split, so a trade that day is in post-split shares. Keeping lots as acquired and deriving today's shares (with a fast path identical to the old formulas when no split applies) leaves every stored lot, disposition and capture untouched and makes the reversal exact by construction. Largest-remainder apportionment is the only rounding that keeps a fully allocated position fully allocated (independent rounding leaves dust outside every lot and an unknown basis). Provider closes are stored unadjusted (decision 89) so history needs no rewrite; only a carried-forward close crosses the split, and dividing it is what makes value continuous. Cash in lieu is economically a sale of the fraction: recording it as one reuses the probe, link, in-transit, feed-copy and lot machinery instead of a second cash path. |
| 129 | **The per-change balance series is the postings history end to end; reported-balance extremes rank every day the reported balance moves** (issue #599, §3.5; amends 63 and 120; no schema change): `GET /accounts/{id}/balance/series` and `purser://balance-history/{account}/{period}` take `opening` from the stored running balance at the end of the day before the window, through one function (`balances.change_series`), so `opening` + every `delta` = the last point for every account type, and `method` is always `postings`. MCP `balance_history` ranks `low`/`high` on the basis its `series` and `current` report (`networth.account_window_extremes`): a postings account by `window_extremes` (decision 63, unchanged); a brokerage or loan account by the end-of-day reported balance (`account_balance_series`) of every day in the window with a running-balance row, a holdings snapshot (brokerage) or a valuation (loan), plus the close date, earliest date on a tie, null when there is none. The admin chart (`/balance/history`, decision 120) ranks with the same function. The `balance-history` widget draws the per-change underlay only under a `postings` line. | The opening came from the overlay-valued series while the points came from the postings store, so a brokerage account's opening held its securities and its points the cash alone, and a loan's opening was its valuation while its points were postings: `opening` + deltas ≠ the last point, against the endpoint's own contract, and `method` described the opening only. A price move or a new valuation has no transaction, so the per-change grain exists only for postings; the series is honest only as the postings history, and the reported balance over time already has its readers (`balance_history`'s series, `/balance/history`). The tool mixed bases the other way: its series and current were reported values while its extremes were postings, so a brokerage account's "low" could be a cash figure the account never closed at. Between those days the reported balance is flat (a snapshot is valued at its own `as_of`, decision 92; a valuation holds until the next; the close cutoff is a date), so ranking them keeps decisions 51/63's guarantee on the reported basis: downsampling never hides an extreme, and the chart's sampled extremes could. |
| 130 | **The brokerage true-up trusts the stored holdings set by its content, not its fetch; "split like last time" reads the payee's alias group** *(amended by 141: its un-split review-mark clause removed)* (issue #606, §3.1/§5/§7.4; amends 118 and 119; no schema change): `trueup._held_value` reads the snapshot set in effect on the fetch's UTC date and uses it when every row is a feed row on that date, its symbols are the fetch's, and each quantity and value equals the fetch's at the columns' scales (`NUMERIC(20,6)`/`(20,4)`, half away from zero, the fetch read by `importer.feed_holding`, the importer's own parser); otherwise it skips with `holdings_mismatch` (replacing `holdings_not_from_this_fetch`); a symbol the fetch lists twice stays `partial_holdings`, and the no-holdings and unpriced guards are unchanged. `splits._template_for`, `_splittable_bank_rows` and `_rejected_for_payee` match payee ids in `rules.alias_group` plus the payee itself, resolved at each sweep, so a split made under one descriptor is offered for rows under its aliases and a `counterparty` rejection covers the group; the fingerprint stays per row. The Remove split control asks first (an inline question, Keep split focused, Escape dismisses). | Decision 88 keeps one holdings set per date, so 119's provenance test (the set's `raw_fetch_id` is this fetch) could only pass for the day's first fetch: a deploy, a newly mapped account (its map re-import stores the set without a true-up) or the switch turned on mid-day waited up to a day, though a later fetch's balance and holdings agree with each other just as well. What 119 guards against is a balance split against holdings it did not come with; equal content is exactly that guarantee, and it holds for a set assembled from two fetches (a symbol bought mid-day is stored from the later fetch). Comparing at the stored scale with the importer's parser keeps a feed that sends finer figures from never matching its own set. A moved price still refuses, because the day's set keeps the morning value; storing a second set per day would change decision 88 for every reader. Payee memory and transfer_link scopes already read the alias group (decisions 46, 67) because a rename that consolidates a bank's descriptors must not silently disable what was learned; an exact-id template made a rename lose the split habit the same way. |
| 132 | **The machine's other names are accepted by exact name: `PURSER_ALLOWED_HOSTS`; `PURSER_PUBLIC_URL` stays the one address Purser gives out** (issue #633, §9; amends 117's "one address"; no schema change; owner-approved 2026-11-22): `PURSER_ALLOWED_HOSTS` is a comma-separated list of host names or IP addresses, each optionally with `:port` (`purser/network.py`); the MCP Host/Origin guard (FastMCP's, fed in `purser/mcp/mount.py` in the SDK's `name` + `name:*` form) and the admin's cross-site check (`admin.auth.cross_site`) accept each name besides the public URL's host and the loopback names, the guard on any port, the origin check on the public URL's port or the one written with the name (http or https). Links, connection steps, the token page and the OIDC callback keep `PURSER_PUBLIC_URL`. Wildcards, schemes, paths and malformed names are refused when Settings load, and every role command then stops with one `error:` line naming the entry. The 421 names the address to use, the listed names and how to add the name the request used. The setup guide's home-network command writes the machine's address, its short name and `<name>.local`; Compose and the Helm chart pass the variable through. | One machine on a home network answers to its IP address, its name and `<name>.local` interchangeably, and a person (or a router's new lease) switches between them; "pick one name and use it everywhere" produced 421s that only a reconfiguration fixed (#581's onboarding analysis). Changing `PURSER_PUBLIC_URL` to each new name would move the OIDC callback and every link, so the canonical address and the accepted names are separate settings. The guard exists to stop DNS rebinding (a page on an attacker's name pointed at this machine), which a pattern such as `*.local` would let through, so only exact names are accepted. FastMCP owns the guard and switches the MCP SDK's own `TransportSecuritySettings` check off; Purser feeds it lists rather than adding a second guard, and FastMCP compares host names without ports, which is all DNS rebinding turns on. The Origin side keeps the port, because another program on the same machine is another site. The REST API still has no Host guard of its own: a rebinding page never holds the session cookie, which belongs to Purser's real name. |
| 133 | **A local model is its own provider choice, declared by the user, with a model list, a connection test, a timeout and a stated disclosure** (issue #640, §9/§11; no schema change): `ai_provider` gains `local` beside `none`, `openai` and `anthropic`, on the OpenAI-compatible code path. `local` never uses `ai_base_url`'s hosted default: `PUT` and `DELETE /config` refuse (422) a change that would leave it there, and the call path refuses it as a configuration error. Its key is optional, and an explicit null `ai_api_key` override stores "no key", beating `PURSER_AI_API_KEY` (`DELETE` returns to it). `ai_timeout_seconds` (`PURSER_AI_TIMEOUT_SECONDS`, default 30, 5 to 600 through the API) bounds each request for every provider. Admin `POST /config/ai/models` lists the provider's models (`GET {base}/models`, Anthropic's `/v1/models`; 404 or 405 means no list) and `POST /config/ai/test` makes at most two requests, the list and one tiny completion through the categorizer's own path, to report reachable, authenticated, model listed and answered in the expected JSON, plus where the address resolves (this machine, the private network including 100.64/10, the public internet; a `local` provider on a public address gets a warning). Both take the card's unsaved values, fall back to the saved ones and store nothing; their messages are built from status codes, exception types and the host name, never the key, the URL's credentials or the provider's response body. The stored key goes only to the saved destination (#667): a check whose provider or base URL differs from the saved ones sends the request's `api_key` or no key, answers `key_sent` and says the stored key was left out, and its call row records `detail.ai_check` (provider, host and port without credentials or path, `key_sent`). `ai_providers.DISCLOSURES` states per capability what the prompt carries; `ConfigOut.ai_disclosure` serves it to the card, and a test pins its fields to the prompt builders' inputs and its sentences to the privacy page. One provider gate governs every AI capability (§11), so `local` is chosen once. Existing `openai` rows are untouched. | Purser could already reach a local server through `openai`, but nothing said so: the card led to the cloud (a hosted URL by default, an `sk-` placeholder) and no surface answered "does this leave my house?", which decides whether a self-hoster turns AI on at all. A separate value rather than a flag on `openai` keeps the defaults and the wording unambiguous and needs no migration: an existing `openai` install sends exactly what it sent, and choosing `local` changes only the wording, the default and the checks. Declared rather than detected, because the user's statement of intent is honest and works for names Purser cannot classify (a VPN host, split DNS); detection only warns, in the test where Purser resolves the address anyway, because a private address is no proof of privacy and a public one may be the user's own server. The test takes the form's values so a person can try an address before keeping it; the stored key stays with the saved destination, so a check cannot deliver it to an unsaved host (a person testing a LAN server before clearing a hosted key, or an admin token naming a collector), while moving it still takes a `PUT` that the audit records with the URL before and after (#667). Clear key stores a null override rather than deleting one, so a hosted key from the environment is never sent to a local server unasked. The disclosure lives in code beside the prompt builders and is pinned to them, so the card's sentence cannot drift from what the prompt contains. |
| 135 | **Search runs over an in-process decrypted text cache, with one query grammar for the register's search box, REST `q` and MCP `q`; the token blind index is withdrawn** (issue #141, migration 0062, §3.1/§9/§10; amends 36's "decrypt-and-filter" and its token-index escalation; owner-approved defaults 2026-11-22): `purser serve` keeps each transaction's folded description, memos and payee name in memory (`purser/search/textcache.py`), never at rest; a search scans it for the matching ids and SQL applies everything else (freshness rules in §9); until it is built, and in a process without one, the same grammar decrypts row by row. The grammar (`core.search_query`, mypy strict): words and `"phrases"`, all found in the payee, the description or a memo, as substrings of folded text (accents, case and punctuation folded — `7-eleven` is `7 eleven` — and letters and digits of every script kept); `-` excludes; `payee:` `desc:` (`description:`) `memo:` look in one field; `payee:py_…`, or a bare reference, is exactly that payee (decision 91); `account:` and `category:` match account or category names or paths, a category's subtree included; `amount:` compares the magnitude of the row's account leg (the perspective account's under `account`, a split's own leg, else any account leg) as a Decimal: `42.10`, `>100`, `<=20`, `10..20`, `$` and thousands separators accepted, a sign refused in favour of `is:debit` / `is:credit`; `date:` a year, a month or a day, a comparison or a range; `status:` a list; `is:needs-review` `debit` `credit` (*amended by decision 141: `is:needs-review` replaces `is:unreviewed` / `is:reviewed`*). Clauses AND with each other and with the explicit parameters (contradictions answer nothing); an unknown `word:` is ordinary text; a field name one letter off, a malformed value or an unknown payee reference is a 422 or tool error naming the fix; an empty value is ignored as you type; no OR. Typo tolerance is opt-in per word (phase 2): `word~` (one word, three or more letters, no digits) also matches a row with a word one edit away (an insertion, deletion, substitution or adjacent swap; words with digits never count), found from the cache's vocabulary by generated spellings, or by comparing every word of a nearby length when the vocabulary's alphabet is large; and a one-word search that answers nothing returns `did_you_mean` (REST `SearchPage.did_you_mean`, MCP key present only then), the query with that word replaced by the vocabulary word one edit away found in the most rows — never to a caller withholding payees or descriptions, since it is a word of the ledger's text (declared under `description` in both surfaces' emits). The admin UI has a Search page over every account (`/search?q=`) beside the per-account register box. *Bounds (#698):* a query of more than 1,000 characters or 40 terms is a 422 or tool error, and `~` and `did_you_mean` take words of at most 32 letters (generating one-edit spellings costs about 2 × length × alphabet strings of that length); the cache generates none for a word no vocabulary word is within one character of in length. The response shape, the register order and the exact `total` are unchanged; an unscoped word now reaches payees and memos too, and `desc:` keeps the old scope. | Decrypting every candidate row measured 1.1 s at 50k rows and 4.7 s at 200k, and years of imported history are the scale users bring. The token blind index decision 36 planned as the escalation would have put per-row word HMACs at rest — word frequency and co-occurrence per transaction, joinable to dates and amounts, open to frequency analysis against known bank vocabularies — lost substring and phrase matching, and needed a backfill and a hook on every writer; an in-memory copy stores nothing new, keeps substring matching, and needs no writer hook because posted rows are immutable in the database and pending ones are few. Field scopes need no model, so they belong to every user rather than to an optional AI tier. One grammar keeps the register, REST and agents in step; magnitude plus direction is how people say amounts; an exact query keeps counts predictable. Folding keeps non-Latin letters, which `normalize_payee` (payee identity, rules) drops, so a search works in any script; rule text is still compared in `normalize_payee`'s form, which folding contains. |
| 136 | **A card payment can be sized from the card's statement cycle: an optional closing day on the card, a payment setting and a later-months setting on the schedule, and a per-slot amount** (issue #674, migration 0063, §3.1/§6/§10; amends 56, 80, 85): `accounts.statement_close_day` (credit cards, 1..31, last day for a short month); `schedules.payment_amount` (`statement_balance`, `minimum_due`, `fixed`, `current_balance`), `later_estimate` (`statement_average`, `same_cycle_last_year`, `fixed`), `later_window` (1..24, NULL = 6), set together on a transfer schedule only; `instance_statements.minimum_due`. `purser.core.cycles` (pure, mypy strict) plans every unpaid slot; `purser.cycles` reads the card's posted history and its reported balance; `schedules.slot_amount` replaces the one-amount-per-schedule estimate wherever a slot is sized (materialize, refresh, resync, reset, projected slots, `occurrences._projected_amount`), and `schedule_estimate` reports the next unpaid slot. Bases `statement_close`, `cycle_projection`, `statement_average` and `same_cycle_last_year` join `AMOUNT_BASES`; MCP forecast events name the first two. `record_statement_balance` pays `statement_payment(schedule, statement)` (the minimum due, a capped fixed sum, else the balance) and returns `close_day_hint`; REST `GET /accounts/{id}/statement-cycle` and MCP `card_statement_cycle` suggest a closing day without applying it. The nightly refresh moves a slot exactly once its statement has closed, otherwise past 5% and 1.00. | One amount per schedule repeated across every future month is wrong both ways for a card: the current balance (decision 80's default) runs high because it holds charges made after the close, and a median of past payments runs low because it hides the large months, so a checking forecast beyond the next statement drifts by both errors across every card. A full-pay autopay pays the balance at the close less what was credited since, which the ledger can compute once it knows the closing day — and SimpleFIN supplies neither a statement nor a closing date. The closing day is the user's (or their agent's) setting because issuers differ; Purser only suggests it, from the user's own payments, never from built-in knowledge of an issuer. Statement-to-slot pairing by "the close between this payment and the previous one" needs no grace-period constant, so it holds under any issuer's or country's rules. The mean, not the median, sizes later months because over a long horizon only the mean sums to the money that leaves the account. Settings are options because people pay differently (in full, the minimum, a fixed autopay). The refresh threshold keeps a projection that drifts with every charge from writing an audit row per card per night, while a closed statement is a known figure and always lands exactly. |
| 137 | **The price job also asks the provider for the zero-valued feed rows' tickers; a not-found that only those rows need is quiet** (issue #680, §8; extends 89 and 92, no schema change): `prices.all_needs` adds `feed_needs` to the manual positions' `fetch_needs`: for every normalized ticker of a FEED row `zero_valued_clause` holds for, dated on or before today (`overlay.priced_dates`; a symbol that is no ticker is never sent), each row's date as a one-day span widened by `core.needed_ranges` to the week before it, merged with the manual needs per symbol, then less `price_answered` as before. A symbol only feed rows need (`feed_only`) whose window the provider answers 404 records the whole window as answered (settled or not), is listed in the run's `not_covered` (`POST /prices/fetch`, the `price.fetch` audit row) and emits no `price.fetch_failed` and no `failed[]` entry; with a manual position needing it too, a 404 stays a failure. Stored closes re-value the feed rows through `overlay.first_revalued` and the watermark as before. | Some feeds send 0 for ordinary tickers a provider does price (an index fund, an ETF), and decision 92 left those to closes typed by hand every week although a provider was configured. Each zero-valued row is valued from the close in effect on its own date, so that date and the lookback before it is exactly what it needs; asking per date rather than one span from the first row keeps a symbol held twice years apart from fetching the years between. A plan-only collective trust is the common case decision 92 was written for and no provider knows it: failing it every day would bury real failures, while answering the window keeps it to one quiet request per new row date. |
| 138 | *(amended by 140: lines carry `manual_price`, not `priced_by`)* **One Holdings view lists every open brokerage account's newest set, and each line says what priced it** (issue #684, §8, no schema change): `GET /holdings/portfolio` (read scope) is decision 121's `summarize` for every open brokerage account (largest total first), with the account's name, path and currency, totals per currency (market value, cash, total; never summed across currencies), and counts of `stale_price`, `no_price` and `unpriceable` lines. Each line adds `priced_by`: `institution` for a feed row with its own value (and its implied `price`, market value / quantity at `PRICE_QUANT`, computed on the server), the stored close's source for a zero-valued feed row (decision 92), the source of the close in effect today for a hand-tracked line when its date matches the line's (`manual`, a provider, or `feed` for feed-implied), and null for a line with no value. The admin UI's Holdings page renders it; Settings → Market data keeps the provider and the job's health and links there. | Users could not see in one place what they hold and where each value comes from, and read the provider page's short symbol list as broken pricing (#678). Reusing `summarize` keeps one rule for gains, weights and flags across the account card and this page. Money stays server-side (guardrail 1), so the implied price and every total are computed here, per currency because amounts in different currencies do not add. |
| 139 | *(amended by 140: the API field is `skip_providers`)* **A second provider (EODHD), an optional fallback provider, and per-symbol aliases and price-by-hand** (issue #686, migration 0064, §3.1/§8; extends 89): `price_provider` and the new `price_fallback_provider` (env `PURSER_PRICE_FALLBACK_PROVIDER` + runtime setting, `none` default, never equal to the provider: 422) take `none` \| `tiingo` \| `eodhd`; `price_fallback_api_key` is a second standalone write-only secret like `price_api_key`. `EodhdProvider`: `GET https://eodhd.com/api/eod/{TICKER.EXCHANGE}?from&to&fmt=json&order=a`, key in `Authorization: Bearer`, the unadjusted `close` (never `adjusted_close`) through the same Decimal row parser as Tiingo; a bare symbol is `.US`, a one-letter suffix a share class (`BRK.B` → `BRK-B.US`), a longer suffix an exchange already; 404 not found, 402 `daily limit reached`, 429 `rate limited`, other non-200 refused. The source CHECKs on `security_prices` and `price_answered` accept `eodhd`. With a fallback: the provider's windows are the needs less what EITHER provider answered for good; a window the provider fails (any failure) is asked of the fallback less the fallback's answered ranges; the provider records no answered range for a window it failed (`handed_off`), and its not-found is not reported (any other failure is); the fallback stores and records as a provider does (decision 137's quiet not-found applies to it). `security_settings (symbol, price_by_hand, aliases jsonb provider→ticker)`: `REST GET /prices/symbols` (read), `PUT`/`DELETE /prices/symbols/{symbol}` (write, audited `price.symbol_settings`); an alias is passed to the provider as the ticker it asks for; a changed alias deletes that (symbol, provider)'s `price_answered` row; a `price_by_hand` symbol is left out of every fetch (`all_needs`); defaults delete the row. `POST /prices/test` takes `eodhd` and tests a stored key by provider (`stored_key`). *Amended by #698:* each stored key is bound to the provider it was entered for (non-secret app settings `price_api_key_provider` / `price_fallback_api_key_provider`, written with the key; a key needs its slot's provider chosen, else 422; a key stored before the binding is Tiingo's, an unbound fallback key goes nowhere) and `stored_key(name)` returns only a key bound to `name`, from either slot, so a provider change by Settings, `PUT`/`DELETE /config` or the environment never sends one provider another's key and a swap keeps each key with its provider; `price_api_key_set` means the selected provider has a key. `/prices/status` reports `fallback_provider`; `POST /prices/fetch` and the `price.fetch` audit row report `fallback` and `fallback_skipped`. | Tiingo leaves non-US listings and some funds to hand entry; EODHD covers them with an unadjusted close and a header key, and its terms allow a non-professional user to store data for private use (researched 2026-11-23; Massive's 30-day deletion clause, Alpha Vantage's URL-only key and the free tiers of the rest ruled them out). The owner decided a keyless option is not needed (#626 closed). A fallback lets a household keep Tiingo for US tickers and reach the rest without hand entry; requiring some provider's answer before a window counts as done keeps one provider's coverage gap from hiding dates the other could price. Aliases are per provider because the providers spell tickers differently, and clearing answered ranges on a change is what makes a corrected alias take effect for dates already asked. Price-by-hand stops a ticker no provider carries from costing a request (and, on EODHD's free plan, a twentieth of the day's budget) every run. |
| 140 | **One user-facing vocabulary for holdings, and only a manual price is labelled** (issue #689; amends 138, 139 and #678's status counts; no schema change): an account's holdings come **from SimpleFIN** or are **entered in Purser** in every user-facing surface (admin UI, docs, MCP tool descriptions, REST descriptions, error messages); "hand-tracked" and "tracked by hand" are retired terms (`scripts/retired-terms.txt`). Internal names stay: `holdings_source` `feed` \| `manual`, the column `security_settings.price_by_hand`. `GET /holdings/portfolio` lines drop decision 138's `priced_by` for `manual_price` (true when the price in effect is a `manual` close, including one valuing a zero-valued feed row); the Holdings page shows no price origin, only a **manual price** tag. The symbol-settings API field is `skip_providers` (stored as `price_by_hand`; the audit row says `skip_providers`); the UI calls it "Don't fetch prices for this symbol". `GET /prices/status` drops `accounts`; Settings → Market data opens with one sentence: Market data prices the holdings of every account that isn't connected through SimpleFIN, and SimpleFIN accounts are valued by the bank. | The owner found "tracked by hand" (an account whose holdings are entered, then priced by Market data) and "priced by hand" (a symbol that really is priced manually) indistinguishable, and the first was the normal case. One plain word per concept fixes it. Where a price comes from follows from the account (SimpleFIN → the bank, otherwise Market data), so labelling every line repeated what the account already says; the one fact a user cannot infer is a price someone typed. `priced_by`, `skip_providers`'s old name and the status counts were unreleased, so the renames break no published client. |
| 134 | **Write scope maps a bank account onto an account that takes no feed; replacing an account's feed is an admin's explicit act** (issue #648, §7.1/§9; amends 126; no schema change): a mapping line onto an existing account that already has a feed (`connection_id`/`external_id`) is refused, naming that feed (the login and the bank's name for it, never its id, and whether the latest sync still lists it), unless it says `replace_feed: true` and the caller holds `admin`; such a line answers `replaces` (the dry run too). Every `account.map` audit row records the mapping it overwrote as `before`, on the admin form's path as well. | Decision 126 moved mapping to write scope for the delivered accounts nothing takes: placing a new account in the user's own ledger, like a category. Its target side was not limited, so a confused or prompt-injected agent could map a waiting bank account onto an account another bank already feeds: that account then stops receiving its own bank's rows and takes the other bank's, posted and immutable, and the replaced bank account drops back to waiting, silently (`new_account: false` was the only sign, where the admin form says "replaces its current feed"). #436's safety net is attribution plus reversal, and here there is no reversal: the rows that land in between leave only through the host's purge command, and removing an account is not an API operation (decision 33). Decision 100 kept mapping changes with an admin; 126 relaxed that only for what nothing takes, so replacing stays with the person who administers the instance, through the form or an admin token, with the flag making it deliberate rather than a by-product of naming a target. The legitimate case (a reissued card arrives as a new bank account) is rare and has a person at hand, since a mapping already needs their yes. Naming the feed in the refusal lets the agent explain what it found instead of guessing. |
| 141 | **A transaction needs review only for a reason, read from the row: a bank-sync row with no category, or an unaccepted reconciliation adjustment; review marks are removed, and the AI classifier gets a confidence floor** (issue #694, migration 0065, §3.1/§3.7/§4/§9/§10/§11.1/§11.2; supersedes 47 and 82; amends 49, 61, 78, 80, 86, 103, 118, 119, 130 and 135; owner decision 2026-11-25): (1) *reasons.* `uncategorized` — a live chain head (`pending`/`posted`, unsuperseded, unreversed) with a posting on `expenses.uncategorized` or `income.uncategorized` (any leg or split line) whose lineage holds a feed row (`origin='import' AND source_fetch_id IS NOT NULL`, decision 45), walked back as `lineage.ancestry` walks (a correction to the row it replaced, else a one-sided row to the void one-sided row it carries on — a pending's posted successor, an unlinked clone; never a merge, an absorb or a matched expected); behind `review_uncategorized` (env `PURSER_REVIEW_UNCATEGORIZED`, runtime override, default true). `reconciliation_adjustment` — a live chain head with a posting on `expenses.reconciliation_adjustments` whose lineage holds an `account_reconciliations.adjustment_tx_id` with `adjustment_accepted_at IS NULL`; always on; wins when both apply. Never flagged: manual and agent rows, QIF/CSV imports, starting balances, true-ups, trade cash, value changes (`equity.revaluation`), merged transfers, `expected` rows, non-heads. (2) *one predicate.* `review.flagged_rows()` — `(id, reason)`, one self-contained recursive CTE bounded by the candidate heads — is evaluated by `needs_review` + `review_reason` (`uncategorized` \| `reconciliation_adjustment` \| null) on every `/transactions` row, `GET /transactions?needs_review=true\|false` (replaces `?reviewed=`), the search term `is:needs-review` (replaces `is:unreviewed`/`is:reviewed`), `GET /transactions/review-summary` (`total`, `uncategorized`, `reconciliation_adjustments`, `pending`, `agent_pending`, `oldest_date`, per account the same), `review_batch` (REST and MCP: `total`, `remaining`, rows of `id, date, account, payee, description, amount, status, reason, category, memories`; no guidance, context, flags, `locked` or escalated list), `describe()`/`whats_new`/the digest (`review: {needs_review, uncategorized, reconciliation_adjustments}`, headline "N transactions need review (X with no category, Y reconciliation adjustments)"). (3) *acceptance.* `account_reconciliations.adjustment_accepted_at TIMESTAMPTZ` / `adjustment_accepted_by UUID REFERENCES api_tokens` (a token FK, so an attribution anchor for `cleanup_sessions`, #473, derived from the ORM); `reconciliation.accept_adjustment` resolves the reconciliation from any row of the adjustment's lineage, refuses a non-adjustment (422) and an asset's value change (422), is idempotent (`created: false`), and audits `reconciliation.adjustment_accepted` (entity the account; reconciliation, adjustment and asked-about ids, optional ≤200-character note); REST `POST /transactions/{id}/accept-adjustment` (write), MCP `accept_reconciliation_adjustment` (write); reconciliation reads carry the two columns. (4) *confidence floor.* `ai_min_confidence` (env `PURSER_AI_MIN_CONFIDENCE`, runtime override, 0..1, default 0.7): `categorize.run` applies no model answer below it (counted `unresolved`, logged `categorize.below_min_confidence`); a bracket answer needs `max(BRACKET_MIN_CONFIDENCE, ai_min_confidence)`. (5) *removed, no deprecation:* `transaction_reviews` (with 0032's `carried_from`) and the `transactions_review_scope` index (0065 adds `transactions_superseded_by` for the walk), every mark/carry/inherit/copy path, the aged sweep (job `review.aged_sweep`, `review_max_age_days`, `PURSER_REVIEW_MAX_AGE_DAYS`), the server-side review pass (`ai_review`, `PURSER_AI_REVIEW`, `ai_providers.review_row`, its disclosure), escalation, the reviewer checklist (`review_guidance`), `POST /transactions/mark-reviewed`, MCP `mark_reviewed`, `reviewed_at`/`escalated_at` on rows. 0065 first carries a mark on an adjustment's correction chain (the deepest marked row: the live head's, else the original's) into `adjustment_accepted_at/_by` (`reviewed_at`/`reviewed_by`), then drops the table and deletes the `ai_review`, `review_max_age_days` and `review_guidance` settings rows; its downgrade recreates the table started silent (`backfill`), an accepted adjustment as an `explicit` mark. The two removed variables are in `config.REMOVED_ENV_VARS`. | The old flag measured **attention, not correctness**: a bank-sync row a user's own rule or payee memory had filed was as "unreviewed" as one with no category, because decision 47 let automation never mark, so the count grew with every sync and said nothing about what was wrong, and a sweep, an AI pass, escalation, a checklist and four carry paths existed only to manage that count. Every other real problem already has a home — transfer suggestions, the drift check and reconcile, schedules, the category provenance badge — and the two that did not are exactly the two reasons: a bank row nobody (and nothing) categorized, and a plug the user has not explained. Deriving both from the row makes the flag self-clearing and makes "who reviewed it" moot, so the side table, its posted-guard workaround and every copier go; storing only the acceptance (on the reconciliation, the record the decision is about) is the one human judgement that changes nothing in the ledger. The bank-sync test walks the lineage rather than reading the head because a correction's origin is its actor, not evidence of the root (#419): a person who edits a posted bank row's description must not make an uncategorized bank line vanish, while a QIF row a person corrected must not become a bank row; the walk is the same one transfer pairing already trusts, bounded by the few uncategorized and adjustment heads. The confidence floor is the other half of making "no category" meaningful: a guess below it would otherwise silently remove the reason to look. |
| 142 | **A schedule may confirm its estimated occurrences within a tolerance, and a review card asks one plain question with an undo** (issue #705, migration 0066, §3/§5/§6; amends 86 and 108): `schedules.auto_confirm` (`ask` default | `within` an amount and/or a percent | `any`) with `auto_confirm_days` (0–5, default 3); the matcher settles a viable, non-ambiguous pair whose payee term is at least 0.8 when the rule covers its difference and its dates, recording `matches.auto_rule` and `decided_at`; every proposal records `review_reason`. REST `GET /matching/auto-confirmed` (read) lists rule confirmations of the last 7 days (1–90), `POST /matching/{id}/review` (write) sends one back to review (unmatch, then the same pair proposed with `review_reason = returned`), `POST /suggestions/{id}/undo` (write) takes back a match card's accept (the same path) or reject (the pair proposed again, the rejection forgotten). A slot whose rule confirmation a person undid is not rule-confirmed again, and a returned pair is settled only by a person. Setting a rule settles waiting proposals at once (`update_schedule` returns `auto_confirmed`). A match accept returns `auto_confirm_offer` for an `ask` schedule with at least two confirmed matches: the smallest of 1/2/5/10/25 % its last six differences fit, else only "any amount". The match card draft adds `schedule_id`, `posted_description`, `note`, `amount_estimated`, `reason`; its label is the payee, else a transfer's other account; the headline words the difference ("85.00 less than scheduled"). `GET /suggestions?sort=difference` puts the largest relative difference first. MCP `create_schedule`/`update_schedule` take `auto_confirm*`; a proposal starts at `ask`. The UI group is "Confirm scheduled transactions"; the card drops the source and score badges and snooze; the schedule form's "When it posts" sets this rule (`autopost_policy`, never enacted, is no longer offered). | Decision 108 made every estimated occurrence a question, and a detected schedule is estimated in both dimensions for good, so the inbox asked about every paycheck, utility bill, interest credit and card payment every time, although for those the amount is only known when it posts. Only confirmed matches feed estimates, so unanswered cards also froze the estimates. The person, not a heuristic, says which schedules vary on purpose and by how much; the guards keep what 108 protected — a rule never settles an ambiguous pair or a payee that disagrees, and every rule confirmation stays visible for a week with one-step undo, the "never unlogged, always reversible" stance of the transfer auto-link. Remembering an undone slot keeps a person's "not this" from being overruled by the rule that caused it. Wording the difference by magnitude ("less", "more") fixes the sign confusion of a positive variance on a payment. Snooze on a match card hid nothing that mattered: the proposal already counts as settled in the forecast (decision 76). |
| 143 | **Tracking budgets: effective-dated targets on existing categories, measured against the ledger, prorated by days, with at most one active budget** (issue #706, migration 0067, §3.1/§3.8/§13; amends §13's "Budgeting/envelopes" non-goal; owner-approved 2026-11-28): `budgets` (one active by a partial unique index, never active when archived, names unique among unarchived regardless of case, `starts_on` a month's first day) and `budget_lines` (versions unique per budget, category and `effective_from`; monthly on a month's first day, yearly on January 1; `amount` NULL ends a line; optional twelve `month_amounts`). The version for a month is the latest on or before it; the version for year Y is the latest on or before Y-01-01, and a yearly line added mid-year is dated that January 1 and judged on the whole year. A period change takes effect on a January 1 only. A range's budget prorates each month or year by days (whole periods exact). Actuals read `reporting.category_legs`, shared with `spending_summary`; income reads money received positive. Totals count top-most lines; a parent reports "everything else"; over-allocation warns. Pacing (only when the period holds the ledger day) takes `scheduled_remaining` from the forecast's own enumeration (`schedules.forecast_items`, extracted from `forecast_account` unchanged; `ExpectedItem.schedule_id` names an occurrence's schedule). The suggestion rule: active in a third of the months or fewer ⇒ yearly at the trailing-twelve-month total, else monthly at the median month, the scheduled monthly equivalent (`schedules.monthly_cost`, shared with `list_recurring`) a floor for both. REST under `/budgets`; audit `budget.create\|update\|lines\|activate\|deactivate\|archive\|delete`; a category with a budget line cannot be deleted. *Amended in the #706 fix round (2026-11-28):* the **coverage rule** (a line's actual counts only on days it has a target in effect; its subtree's activity outside that is unbudgeted; rows name a shorter span with `covered_from`/`covered_to`); the **carve-out rule** (a line whose period differs from its nearest budgeted ancestor's, or that the ancestor does not cover throughout, is judged on its own, counts as top-most beside it, and leaves the ancestor's actual, scheduled bills and "everything else" on the days it covers; `over_allocated` only between lines of the same period); a line whose versions all lie ahead is upcoming, not current; the **suggestion rule** becomes monthly at the median when active in more than half of the complete months, else yearly at the last twelve complete months' total (annualized from fewer), never 0 for a category with activity, complete months starting with the first that begins on or after the first activity; **income** lines are `on_track` or `above_plan`, never `over`; totals are the sums of the rounded rows; lines given at creation default to the budget's start; an amount-only edit keeps seasonal amounts; a remove after an edit in the same period ends the line in place; the REST reads declare the MCP tools' disclosure (§3.8). *Amended in the #706 polish round (2026-11-28), after an agent walkthrough:* a copy defaults to its source's `starts_on`; restoring into a name another budget took is a 409 unless the same call renames; write answers echo per-line `changes`; `budget_status` and `suggest_budget` answer in compact rows (§10), with `budget_status` rows fitted to 3400 characters so a twenty-line budget (about 3200) is whole in one answer (#738; `suggest_budget` keeps the shared 1900). | The first build judged a line's budget over the months it had one but its actual over the whole window (a line added in November counted January's spending against two months of budget), let a yearly line inside a monthly one push the monthly line over and count twice, and suggested "monthly at 0.00" for a category active in five months of twelve. One rule each, in `core/budgets.py`, applied by every surface (month, year, range, history, the daily check, the MCP ranking), makes the numbers add up: every posting counts in at most one top-most line and none in a budgeted subtree is lost, and what is shown sums to what is totalled. Tracking (not envelopes) answers "how are we doing against plan" from the ledger Purser already keeps, with nothing to reconcile and nothing that can drift from it; cumulative views and yearly lines cover what rollover would. Effective-dated versions make an edit apply forward, so a month already judged keeps its number and the year to date stays honest. Dating yearly versions on January 1 gives a year exactly one version and makes "change between periods on January 1" a rule the data can state. Proration by days is the one definition that is exact for whole periods and additive for any split, so a range report and its pieces agree. Sharing the actual's query with `spending_summary` and the remaining-bills figure with the forecast's enumeration means three surfaces cannot tell a user three different numbers; a second projection would have drifted at the first edge case (overdue, skipped, settled pending confirmation). The median resists one large purchase; the scheduled floor keeps a new subscription from being suggested at zero or as a yearly line. |
| 144 | **An accepted detected schedule is declared, not inferred** (issue #709, §6; amends 108): `occurrences.rule_states` gives an occurrence its amount and date states from the schedule's `amount_type`, `date_type` and statement-cycle sizing only; `source = detected` no longer makes both dimensions estimated, and a fixed schedule's amount basis is `fixed`, not `history`. Explicit evidence, overrides and statements keep precedence as before; existing occurrences follow on their next read. | Decision 108 kept a detected pattern inferred in both dimensions for good, so the certain tier could never settle a schedule a person had accepted: a subscription at exactly its amount on exactly its day asked for review every month, unlike the same schedule typed in. `source` is provenance only (#347); accepting the draft — its fixed or estimated amount and date — is the person's decision, which is the evidence 108 asked for. Historical inference still decides nothing while the pattern is a suggestion. A fixed schedule now behaves as a typed-in one does, including that the posted amount wins when payee and date agree. |
| 145 | **The active budget's over-budget lines are an event once per category, period and level, a `whats_new` section, and a read view** (issue #706, migration 0068, §3.1/§3.8; amends 143): the daily job `budgets.threshold_check` (07:25 UTC) emits `budget.threshold` for the active budget's expense lines that are `projected_over` or `over` in their own period (`YYYY-MM` monthly, `YYYY` yearly), through `events.emit_once` keyed `{category account id}:{period}:{level}` — no budget id — and, for seven days into a new month, judges the previous month too; `over` suppresses a later `projected_over` for the same period. `whats_new.budget` collapses the window's events to one line per category and period, largest overage first, capped at three. `readmodel.v1_budget_month` gives the amount in effect per budget, category and month (yearly lines prorated by days, rounded half to even to 4 places) from January of the start's year through December of the year after the ledger day, pinned to `core/budgets.py` by a parity test. | The key names what the alert is about — the household's spending in a category and period — the way `asset.stale` and `forecast.shortfall` key on their account, so making a scenario active does not repeat what was already said; keying on the category's account id, not its path, survives a rename or a move. The cost is that a scenario switch or an edit that lifts a budget and is overrun again stays silent for that period; status and `whats_new`'s next period show it, and an alert that repeats on every edit is the noise this event exists to avoid. Income lines are excluded because more money than planned is not something to act on. Rows dated the last days of a month routinely post days later, so judging only the current month would never report the month they pushed over; the seven days match the pending re-match window. A projected warning after the line was already reported over says nothing new. The view stops at the end of next year because an open-ended line has no natural end, and a view must be finite; next year covers planning, and a later start widens it. Four places at half to even keep the stored scale and the house rounding (decision 92's holdings view), and twelve rounded months still total a whole-cent yearly amount. |
| 146 | **A fixed amount that posts at a new price is told, asked or ignored, per schedule** (issue #715, migration 0069, §3/§5/§6): `schedules.on_price_change` (`alert` default | `ask` | `ignore`); runtime settings `price_change_min_amount` (1.00), `price_change_min_percent` (2), `price_change_confirm_after` (1–6, default 2) and `price_change_default`; suggestion kind `price_change` (accept sets the amount through `update_schedule`, reject dismisses that price); `recurring.price_changed` for fixed schedules (`fixed: true`); `matches.review_reason = price_changed` for `ask`; `price_change_offer` on a match accept; REST/MCP `on_price_change` on create/update and in `list_schedules`. | A fixed schedule settles in the certain tier whatever the amount (amount weighs softly, §5), and `recurring.price_changed` came only from estimated schedules, so a subscription's price rise was booked silently while the forecast and the radar kept the old price; `variance.threshold` needs 25%. An alert with a one-step update fixes what goes stale without a review card for every bill; the ledger is right either way. The threshold (the smaller of an amount and a percent) ignores currency and rounding cents; requiring agreeing repeats keeps a prorated month, a netted refund or a one-off fee from alerting, at the cost of one cycle's delay — settable to 1. The first charge a schedule ever had and amounts a person already knew never count. `ask` exists for bills a person wants to see before they settle. |
| 147 | **Every MCP tool publishes a title and all four behaviour hints from one table; `readOnlyHint` is derived from the audit kind; `tools/list` is sorted by name; the server has a title and an icon** (issue #718, §10; no schema change): `purser/mcp/toolmeta.py` keys each tool's title and its destructive, idempotent and open-world hints by name, read by `audited_tool` at registration; a tool without an entry fails at import naming the entry to add, an entry without a tool fails a test; a `kind="read"` tool is published read-only, not destructive and idempotent, and a test calls every read tool against a seeded instance and finds no table changed but the audit log's call rows; destructive = a call can remove, void, reverse, replace or overwrite something recorded; idempotent = a repeat with the same arguments changes nothing more beyond the audit log, proven by calling each such tool twice; open world = the call itself reaches an outside system (only the SimpleFIN fetches). The title also goes in `annotations.title` for 2025-03-26 clients. `serverInfo`: title `Purser`, Purser's version (FastMCP's own version was sent before), the favicon as SVG and 32-pixel PNG `data:` URIs. | MCP defaults an unannotated tool to destructive and open-world, so hosts asked before every read. One table keeps the 76 decorator calls untouched (no merge conflicts across concurrent branches) while keeping the no-default structure of `scope` and `emits`; deriving read-only from the audit kind means it cannot drift from what the audit log calls a read. Strict hint definitions (a refreshed suggestion or another archived fetch is an effect) keep a host's automatic retry safe. Sorting replaces registration order, which an import change could move. Small data URIs because every 2026-era result repeats `serverInfo` in `_meta`. |
| 148 | **One needs-attention read returns the Dashboard card's picture, with a link and the allowed actions on every item** (issue #719, §10; no schema change): `needs_attention` (read scope, three tiers) assembles the card's groups, titles, exact counts and item order from the same services the card reads (`purser/attention.py`; nothing new is detected), so an agent in a messaging app shows one message per item with buttons instead of rebuilding the picture from four reads and inventing labels. Every item has `url` (an absolute link from `PURSER_PUBLIC_URL` with ids only; the Dashboard gains the addressable locations `/?attention=<group>&card=<id>` and `/?attention=review&account=<id>&transaction=<id>`, which it forwards to the register filtered to the rows that need review: every link lands on `/`, since a browser loading `/accounts/<id>` directly reaches the REST route of that path) and `actions`, ready-made calls of existing tools only (`decide_suggestion`, `match` with `needs: [posted_id]`, `skip_instance`, `update_transaction` with `needs: [category]`, `accept_reconciliation_adjustment`), from one function, `attention.actions_for`. Labels are fixed phrases, the admin UI's button words ("Set category" is the one the register lacks: it edits a category inline), never a payee, description or amount; `Emits.skip` takes nested paths so withhold rewrites neither a label nor an argument. A kind with no entry degrades to headline and url with no actions; a new kind gets actions by one `SUGGESTION_ACTIONS` entry. Decisions no MCP tool carries out are left to `url`. The budget is 6,000 characters of compact JSON, above the summary tools' 1,900, because each item carries its link and calls and one read replaces several; a typical answer stays well under it, and when every group is busy each group gets its first item before any gets a second. `list_suggestions` gains `sort` so a group's `more` call pages in the card's order. | The card is the specification of what needs a decision; reading it once, with the decisions spelled out as calls an agent makes unchanged, keeps scope, audit and disclosure on the existing tools (no new write path) and gives every surface (a chat, the #720 widget) the same picture and the same words. |
| 149 | **The Needs attention widget acts through the tools the answer names, and reads withheld details through an app-only tool** (issue #720, §10 presentation; no schema change): `needs_attention` carries `ui://purser/attention`; a click calls the action's tool with its arguments unchanged through the host's `callServerTool` (guardrail 11), so scope, audit and disclosure stay the tools' own and the widget decides nothing the agent could not. `needs` is met in the widget only for `category` (a picker fed by `list_categories`); anything else (`posted_id`) opens the item in the admin UI. Undo appears only where an existing tool undoes the decision (a category set in the widget); no undo tool was added. The model is told what was decided by group, id and label, the whole list each time because `ui/update-model-context` replaces the previous context. `attention_details(ids, account)` returns the withholdable fields of current items, at most 50 ids, from the same picture; it is declared `_meta.ui.visibility ["app"]`, kept out of the agents' tool guide, and is otherwise an ordinary read-scope tool with its own `emits`, audited like any read. | Visibility is the host's to enforce, not the server's: the MCP Apps specification makes a host hide an app-only tool from the model and refuse a widget's call to a model-only one, but the server cannot tell the two callers apart, and a host without MCP Apps (or without visibility) lists the tool to the model like any other. So it carries nothing a read token cannot already read with `needs_attention` itself; it only lets a person see what the agent chose not to, on hosts that keep it from the model. Undo through tools that exist keeps the widget from becoming a second write surface. |
| 150 | **Agents subscribe to Purser's events through the MCP Events extension: poll over the `(at, id)` cursor behind a commit barrier, and Standard Webhooks delivery only to admin-allowed https origins** (issue #721, migration 0070, §3.1/§9/§10; extends 12 and 54): a FastMCP `ServerExtension` serves `events/list`, `events/poll`, `events/subscribe` and `events/unsubscribe` (no `events/stream`), advertised in `server/discover`'s `capabilities.extensions` and, through an outermost low-level middleware, as `capabilities.events` and `experimental["io.modelcontextprotocol/events"]` in `initialize` and `server/discover` for handshake-era clients and the webhook profile. The catalog (`purser/event_catalog.py`) declares per type its payload schema, filters (`account`/`category` path-or-beneath, `min_amount` as a decimal string on the amount's size, `kind`/`level` enums), amount keys and a projection; payloads are triage projections built at serve time (no names, descriptions or bank messages), scrubbed by the tools' privacy engine for `withhold`. Positions are `(at, id)` keyset cursors; every read stops before the start of the oldest transaction still open (`pg_stat_activity.xact_start`), because `events.at` is transaction start time and a late committer would otherwise land behind a cursor. Replay floor: the later of `maxAgeMs` and 30 days (`truncated` when it skipped events). Webhooks: `event_subscriptions` keyed by the derived `sub_` handle over (token, URL, name, canonical arguments); client `whsec_` secret (24-64 bytes); handshake per (token, URL), cached seven days, **admitted per token** (#740: at most 5 started per sliding minute and one in flight, failed ones counted, so varying the URL cannot buy unlimited signed POSTs; over the limit `ResourceExhausted` with `data.limit` `handshakes` or `handshake_in_flight` (another URL in flight for the token), each with `retryAfterMs`, and no outbound request; the slot is held until the subscription row is written, a parallel subscribe by the same token to the same URL waits for it (up to 15 s) and then finds the URL verified, and the holder re-checks verification before posting, so a client subscribing to several types at once sends one challenge) and **run on a capacity limiter of its own** (4 at once across tokens; the MCP layer runs subscribe's read and write steps on the shared worker threads and the POST between them on that limiter, so slow receivers can never exhaust the pool REST routes and tools share). The admission state is in memory per process like the sign-in throttle (decision 59): handshakes happen only in the process serving MCP, a restart clears it, and each API replica (the Helm chart with a separate worker) keeps its own count; lease 5 minutes to 7 days (24 hours default; `ttlMs: null` gets 7 days, never unlimited); 15-minute dual signing on rotation; deliveries in `webhook_deliveries` (one-of CHECK) with `webhook-id` `msg_<delivery id>` (not the event id), 5 attempts over about 15 minutes, 410/413 final, no redirects; the payload and refresh cursor never pass a pending event; the delivery job sweeps lapsed leases, revoked or expired tokens and sessions past their inactivity window (the same `token_is_live` rule `authenticate_token` applies; signed `terminated`), origins off the allowlist, subscriptions the catalog no longer serves (`retired`: the type is gone or the stored arguments no longer fit, `terminated` with NotFound/Unsupported) and unreadable rows (`faulted`). **Isolation from the admin webhooks** (review of #730): each cycle (`webhooks.run_cycle`) does the admin work first and commits it (late bills, fan-out, delivery of admin rows only), then `event_subscriptions.run_pass`, which has its own batch (50 attempts) and wall-clock budget (30 s; terminated notices too), commits each delivery on its own, runs each subscription in its own savepoint, and catches every failure: a payload that cannot be built fails its own delivery row, an event the filter cannot read is recorded as a failed delivery and passed, a subscription that cannot be loaded is ended `faulted` by a Core update. **Fair share** (#740): the pass takes due deliveries in turn, every token's next before any token's second and, within a token, every subscription's next before any subscription's second (window functions over the due rows; ties within a subscription, as from one fan-out, break on the event's `(at, id)`), so one token's backlog delays another's by at most one turn; after an attempt nothing answered (refused, timeout, TLS), the same token's other deliveries to that origin wait for the next pass untouched. Fan-out gives each token at most 200 new deliveries per pass and none while 1,000 of its deliveries wait, shared equally across its subscriptions (ceiling of what is left over those not yet served, most caught-up first so unused share passes to those behind; at most 100 each, none while 500 of its own wait). Caps only delay: a subscription's position stops before the first event it did not queue and the persisted cursor never passes a pending event, so nothing is skipped and no `truncated` is needed; a replay or a large import drains over several cycles. The admin webhooks' own fan-out and delivery are unchanged. A resubscribe after a lapsed lease replays from the client's cursor even over events an earlier lease had rows for (the upsert resets a non-pending row to pending), never silently. Each callback request has a 10-second overall deadline (asyncio over httpx, 5-second connect/read/write/pool timeouts) and reads at most 64 KiB of the answer; a terminated notice is sent only to an origin still allowed. Errors per the Final specification (-32023..-32027); a handshake-era request gets the draft's -32015 for `CallbackEndpointError`. Admin REST `GET`/`DELETE /events/subscriptions` and a Settings -> Agents & API card. | Purser never notifies a person; the person's agent does, and the Events extension is the standard way for an agent runtime to subscribe with filters and a resumable cursor. A home-network product cannot use "public addresses only" (the gateway is on a private address), so an admin-named origin list is the destination check, empty until someone opts in; poll needs no outbound traffic and works out of the box. Serve-time projections keep the stored event payloads and the existing webhooks unchanged while keeping MCP payloads minimal. The barrier closes the keyset's known gap without a schema change to `events`. Short, renewable leases bound abandoned subscriptions while rows persist across restarts, and the token as principal makes revocation end delivery. The handshake limit and limiter, and the fair share, answer the security review of #740: without them a `read` token could stall the API with slow handshakes or queue tens of thousands of deliveries ahead of every other agent; in-memory admission is enough because only the serving process handshakes, and a per-replica limit still bounds each replica's threads. |
| 151 | **The person may choose to be asked before consequential writes: one setting, never by default, through MCP elicitation** (issue #722, §9; no schema change; new `app_settings` key `ask_before`): `never` · `when_supported` · `always`; the writes that ask are declared on their `audited_tool` registration (`dispose_asset`; `reconcile_account` when it would post; `set_starting_balance` set or remove; `save_budget` when activating replaces the active budget); an ambiguous account reference becomes a choice when the setting is not `never`; decline or cancel writes nothing and returns a plain result; the call row records `detail.ask`. Both protocol eras; the handshake era needs a back-channel, which the stateless endpoint does not have, so such a client counts as one that cannot ask. **How it sits with decision 90:** decision 90 says no token sets a ceiling on what the agent may do, and that stays true: `ask_before` is not on a token and limits no scope; every token keeps the same authority, and with `never` nothing observable changes. It is the person's own standing instruction about their own approvals, which they set and can change, the way they would tell an assistant "check with me before you close an account". The server asks; it never decides in the person's place, and the safety net is still attribution plus reversal. `always` refusing a client that cannot ask is the person declining to approve in advance, not a limit the server imposes. **A courtesy, not a security boundary** (#740): the answer is what the MCP client reports (on 2026-07-28 a client can compute a confirmation's key from the question), so it does not hold against a compromised agent runtime or a script holding the token, and the same writes are open to a `write` token over REST without asking; the call row records an answer with `reported_by: "client"`, and the admin UI's setting text, the how-to and the configuration reference say this plainly. | MCP elicitation reaches the person, not the model, so it adds a yes from the person without making the agent a proposer. Off by default because decision 90 rejected pre-approval as a default; a setting, not a per-call flag, because the agent must not be the one to decide whether its own writes are checked. No environment variable: it is a person's choice, not deployment configuration. Asking on the handshake era would need stateful HTTP sessions; the 2026-07-28 multi-round-trip result needs none. |
| 152 | **Topic how-tos are agent skills the MCP server serves from one source; the installable skill is generated from the same files** (issue #723, §10; no schema change; extends 77's tools-only fallback to skills): six skills in the Agent Skills format live in `purser/skills/<name>/SKILL.md` (`weekly-review`, `budgets`, `bills-and-card-statements`, `brokerage-holdings`, `hand-valued-assets`, `splits-and-paychecks`), ship inside the image, and are served by FastMCP's `SkillCatalogProvider`: the `io.modelcontextprotocol/skills` extension (SEP-2640: `skills/list`, `skills/get` on 2026-07-28 connections, files through `resources/read` at `skill://<name>/SKILL.md`, manifests with digest and size), the read-scope tool `read_skill(name)` (the file byte for byte through FastMCP's own read path, like `read_series`), and `describe`'s `skills` (name and description). Static text: no per-instance templating or gating, no prompts, no AI. What every session needs stays always loaded in the server `instructions` and `describe` (write or propose, privacy per call, decimal strings, never sum rows, the sync limit). `skills/purser/` is generated by `scripts/export_skills.py` from `scripts/purser-skill.template.md` (install, human-only steps, connect, the always-loaded conventions) plus the served sources (`SKILL.md` lists them; each is written beside it as `<name>.md`), drift-gated in the CI docs job; `tests/test_skills.py` (smoke set) fails when a skill writes a call to a tool that is not registered or an argument that tool does not take. The installable skill's version moves into `metadata.version`, since the specification allows no top-level `version`. The holdings skill is named `brokerage-holdings`, not "hand-tracked", per decision 140's vocabulary, and also carries reading holdings and the feed-holdings trade marks that had no other home. | The single skill file loaded about 250 lines of topic how-tos for every question, was versioned apart from the server and installed by hand, so an agent could follow instructions for a tool its Purser did not have yet, or miss one it had. Served skills load only when a task needs them and always match the server; the generated folder keeps today's install path working and cannot drift from what the server serves, because both come from the same bytes. The always-loaded rules are the ones a wrong guess costs data or privacy, so they stay where every client sees them. `read_skill` exists because gateways forward tools but not new protocol methods (77); a tool-reference test turns a renamed tool into a red build instead of an instruction an agent cannot follow. |

## 13. Non-goals (v1)

Envelope budgeting (assigning money, category balances, covering
overspending) · performance math (TWR/IRR) and tax computation · lot
accounting for feed-sourced holdings · multi-currency FX · server-side
email/bill parsing · bank aggregation beyond the SimpleFIN protocol ·
statistical (non-deterministic) forecasting.

*(History: "budgeting" was a non-goal until issue #706 — the owner approved
tracking budgets on 2026-11-28, decision 143 and §3.8; envelope budgeting
remains out.)*

*(History: "lot-level investment accounting" was a non-goal until issue
#393 — decision 107 added tax lots and equity awards for hand-tracked
positions, as a sub-ledger; the owner approved the amendment on 2026-11-15.)*

*(History: "ledger-view UI" was a non-goal until 0.5.0 — the per-account
registers replaced the review queue as the admin UI's action surface,
issue #112.)*

## 14. Open items

- Name diligence: PyPI / Docker namespace / domain checks for "purser"
- Same-hash pending→posted edge inherited from SimpleFIN (posted twin dedups,
  pending voids as "vanished" with no replacement)
- Key-rotation tooling: MultiFernet decrypt-with-old-keys already works
  (comma-separated `PURSER_ENCRYPTION_KEY`); the re-encrypt batch job +
  canary rewrite is deferred (#93)
- Schedules v2 follow-ups (0.16.0 round, decisions 55–57): multi-posting
  schedule templates (a paycheck that splits into net pay, taxes, 401k and a
  savings transfer — a single-amount schedule cannot express it);
  AI-tier suggestion authoring
  under decision 49 (#250's server pass; it never drafts a transfer
  schedule, so rule 5 holds trivially); `autopost_policy` is stored but not enacted.
- A payee-scoped `transfer_link` rule follows its payee through aliases
  (decision 67), but a rename's apply-history aliases only the payees of LIVE
  rows, and a transfer payee's rows are usually all merged (void) — so
  renaming a transfer payee seldom merges it, and new rows under the new name
  fall outside the scope (a confirm then proposes a rule for the new name).
  Whether rename apply-history should also alias payees seen only on merged
  originals is a decision-46 question.
