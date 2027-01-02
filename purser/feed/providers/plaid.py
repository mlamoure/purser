"""Plaid behind the provider seam (issue #688 slice 1b, DESIGN §7.7).

What is Plaid's own:

- **The credential.** One Plaid Item is one connection
  (``connections.provider = 'plaid'``); its access token is the connection's
  credential, encrypted in ``connections.credential_enc``. The team's client id,
  secret and environment are instance settings (``purser.feed.plaid_link``).
- **One fetch.** ``/item/get`` once, then ``/investments/holdings/get`` unless
  the Item already says it needs the person, then (slice 2) every page of
  ``/investments/transactions/get`` for the whole 24 months Plaid keeps when
  the holdings came. Bank and card accounts are slice 4.
- **The archived payload** is a bundle, archived as ONE ``raw_fetches`` row
  (``source = 'plaid'``) before anything reads it::

      {"provider": "plaid", "schema": 1, "environment": "sandbox",
       "fetched_at": "2026-11-29T12:00:00+00:00",
       "calls": [{"endpoint": "/item/get", "params": {}, "status": 200,
                  "body": "<the response text, verbatim>"}, ...]}

  ``params`` holds only non-secret request parameters; the access token and
  the keys are never in it, and any body that echoes one has it replaced by
  ``REDACTED`` (the only change to a body). When the holdings do not come,
  the account set lists no accounts; the login's issue says what to do.
- **The account set** (``account_set``) is a pure function of that bundle into
  the SimpleFIN v2 shape every reader understands. Every number is parsed with
  ``Decimal`` and written as its decimal string.
- **Row identity** (slice 2). Every row carries the reserved ``identity`` key,
  ``plaid|`` and Plaid's ``investment_transaction_id`` (stable across
  repeated pulls, refreshes and a repair: the Sandbox spike), stored as the
  keyed hash of its SHA-256 in place of the content recipe. A row without one
  is refused (``PlaidRowsUnsupported``), so a Plaid row never reaches
  SimpleFIN's recipe.
- **Investment transactions** (slice 2, the design's mapping table): one
  Plaid row becomes a cash row (its ``amount`` exactly as stated, negated
  once into the ledger's sign; never with ``fees`` added or taken away), a
  share movement (the reserved ``movement`` key, recorded in
  ``share_movements``), or both. ``x-trade`` marks a ``buy``, ``sell`` or ``cancel`` row
  as a securities trade, which the importer applies only on an account whose
  holdings come from the feed.

Cash (amendment 4 of the design review): a position is the account's cash
only when it is a currency position, a security of type ``cash`` with a
currency code that is the account's currency. A money-market fund, a
cryptocurrency or anything else flagged ``is_cash_equivalent`` stays a
holding, and so does anything ambiguous. The account set states the currency
positions' total as ``x-reported-cash``, which the true-up checks before it
posts anything (amendment 5).
"""

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx

from purser import crypto
from purser.feed import envelope, plaid
from purser.feed.envelope import (
    HISTORY,
    MASK,
    OTHER_ACCOUNTS,
    REPORTED_CASH,
    SKIPPED_ROWS,
    STATED_TYPE,
    TRADE,
    UNVESTED,
)
from purser.feed.providers import Synced
from purser.models import Connection

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

NAME = "plaid"
SCHEMA = 1
ITEM_GET = "/item/get"
HOLDINGS_GET = "/investments/holdings/get"
TRANSACTIONS_GET = "/investments/transactions/get"
# Plaid's largest page for the investment-transactions call, and how many
# pages one sync reads at most (a 24-month window of 20,000 rows). A window
# with more rows, or one whose paging stops early (a rate limit, an error,
# Plaid's total changing between pages), is not whole: nothing of it is
# imported and the next sync asks again.
TRANSACTIONS_PAGE = 500
TRANSACTIONS_MAX_PAGES = 40
# The whole window Plaid keeps (24 months), which every sync asks for: Plaid
# ids make a repeated row free, and the product is a monthly subscription on
# a paid plan, never billed per call.
HISTORY_DAYS = 730
# What replaces a secret wherever a Plaid body echoes one (the access token,
# the client id, the secret) before the body is archived.
REDACTED = "[redacted by Purser]"

# On the connections entry (slice 2), ``envelope.HISTORY`` holds what the
# investment-transactions call answered for this bundle: ``status``
# (``listed``: every page came and the rows add up to Plaid's total;
# ``not_ready``: Plaid is still gathering it, PRODUCT_NOT_READY; ``partial``:
# the paging stopped early; ``failed``: Plaid refused it) and Plaid's total.
# ``listed`` is never a claim that the history is whole: Plaid gives no such
# signal without a webhook.
LISTED = "listed"
NOT_READY = "not_ready"
PARTIAL = "partial"
FAILED = "failed"
# On an account: the history status it shares with its Item.
TRANSACTIONS_STATUS = "x-transactions"

# How far ahead an Item's consent expiry is raised as needing a repair.
CONSENT_WARNING_DAYS = 14

# Plaid's item errors, mapped onto the issue codes the feed health block,
# ``feed_status`` and Needs attention already read (DESIGN §7.1, decision 97).
# ``con.*`` is a bank login that needs the person; ``con.auth*`` is one that
# needs a new sign-in. The message is Purser's own text: Plaid's
# ``error_message`` can echo request fields, so it is never shown or stored.
_ISSUES: dict[str, tuple[str, str]] = {
    "ITEM_LOGIN_REQUIRED": (
        "con.auth",
        "The bank needs you to sign in again. Use Repair on this Plaid link.",
    ),
    "INVALID_CREDENTIALS": (
        "con.auth",
        "The bank refused the saved sign-in. Use Repair on this Plaid link.",
    ),
    "INVALID_MFA": ("con.auth", "The bank needs a new security code. Use Repair."),
    "INSUFFICIENT_CREDENTIALS": ("con.auth", "The bank needs more sign-in details. Use Repair."),
    "ITEM_LOCKED": (
        "con.auth.bank",
        "The bank locked the sign-in. Unlock it at the bank first, then use Repair.",
    ),
    "PASSWORD_RESET_REQUIRED": (
        "con.auth.bank",
        "The bank wants a new password. Change it at the bank first, then use Repair.",
    ),
    "USER_SETUP_REQUIRED": (
        "con.auth.bank",
        "The bank needs something done on its own site first, then use Repair.",
    ),
    "ACCESS_NOT_GRANTED": (
        "con.accounts",
        "The bank did not share the accounts Purser needs. Use Repair and share them.",
    ),
    "NO_ACCOUNTS": (
        "con.accounts",
        "The bank shared no accounts. Use Repair and choose the accounts to share.",
    ),
    "NO_INVESTMENT_ACCOUNTS": (
        "con.accounts",
        "The bank shared no investment accounts. Use Repair and choose them.",
    ),
    "ITEM_NOT_FOUND": (
        "con.removed",
        "Plaid no longer has this link (it was removed outside Purser). It cannot be "
        "repaired; linking the bank again uses a new Plaid Item.",
    ),
}
CONSENT_CODE = "con.auth.consent"
# Item errors a holdings call cannot get past: the sync skips it.
STOPS_HOLDINGS = frozenset(_ISSUES)
# Errors that are Plaid's or the institution's, not the person's: listed,
# never flagging the connection (``gen.`` issues, decision 97).
_TRANSIENT = "gen.unavailable"
_NOT_READY = "gen.not_ready"


class PlaidRowsUnsupported(ValueError):
    """A Plaid account set carried a row without Plaid's own id. Raised before
    any identity is computed, so a Plaid row never takes SimpleFIN's content
    recipe."""


def _dict(value: Any) -> dict[str, Any]:
    """``value`` when it is a JSON object, else an empty one (Plaid's nullable
    and optional objects)."""
    return value if isinstance(value, dict) else {}


def issue_for(code: Any) -> tuple[str, str]:
    """The issue code and Purser's message for a Plaid error code. Anything
    but a string (an archived answer the sync would now refuse, #961) is no
    code."""
    code = code if isinstance(code, str) else None
    if code in _ISSUES:
        return _ISSUES[code]
    if code == "PRODUCT_NOT_READY":
        return _NOT_READY, "History still arriving: Plaid is still gathering this link's data."
    return (
        _TRANSIENT,
        f"The institution is unavailable through Plaid ({code or 'no code'}); "
        "the next sync tries again.",
    )


# ---------------------------------------------------------------------------
# The account set: a pure function of the bundle
# ---------------------------------------------------------------------------


def _call(bundle: dict[str, Any], endpoint: str) -> dict[str, Any] | None:
    for call in bundle.get("calls") or []:
        if isinstance(call, dict) and call.get("endpoint") == endpoint:
            return call
    return None


def _body(call: dict[str, Any] | None) -> dict[str, Any]:
    if call is None or not isinstance(call.get("body"), str):
        return {}
    try:
        parsed = plaid.parse(call["body"])
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _ok(call: dict[str, Any] | None, body: dict[str, Any]) -> bool:
    status = call.get("status") if call else None
    return isinstance(status, int) and 200 <= status < 300 and not body.get("error_code")


def _dec(value: Any) -> Decimal | None:
    """A JSON number as a Decimal; anything else (null, a string, a bool) is
    None. ``plaid.parse`` already made every fractional number a Decimal."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, Decimal)):
        return Decimal(value)
    return None


def _num(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _instant(value: Any) -> datetime | None:
    """An instant Plaid states, or None when there is none or it does not
    parse."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _currency(container: dict[str, Any]) -> str | None:
    code = container.get("iso_currency_code") or container.get("unofficial_currency_code")
    return code if isinstance(code, str) and code else None


def is_currency_position(security: dict[str, Any] | None, account_currency: str) -> bool:
    """Amendment 4: account cash only for a currency position (type ``cash``
    with a currency code) in the account's own currency. The
    ``is_cash_equivalent`` flag alone never makes a position cash."""
    if not security or security.get("type") != "cash":
        return False
    return _currency(security) == account_currency


def stated_type(account: dict[str, Any]) -> str | None:
    """The Purser account type Plaid's account type states. Slice 1b delivers
    investment accounts only, which are brokerage accounts in Purser (an IRA
    or a 401(k) included: decision 8's holdings model is the same)."""
    return "brokerage" if account.get("type") == "investment" else None


UNKNOWN_SYMBOL = "UNKNOWN"


def unnamed_symbol(security_id: str) -> str:
    """The symbol of a security with no ticker and no name: ``UNKNOWN`` and
    the id's tag (``crypto.security_tag``), never the provider's id, which
    DESIGN §7.7 withholds from agents. Two such securities stay apart."""
    return f"{UNKNOWN_SYMBOL} #{crypto.security_tag(security_id)}"


def _symbols(holdings: list[dict[str, Any]], securities: dict[str, dict[str, Any]]) -> list[str]:
    """Each holding's symbol in one account: the ticker, else the security's
    name, else ``unnamed_symbol``. Plaid's catalog can give two securities one
    ticker; a symbol two holdings of one account would share gets the
    security id's tag, so neither is stored over the other (the importer
    keeps one row per symbol and date)."""
    base = []
    for holding in holdings:
        security_id = str(holding.get("security_id") or "")
        security = securities.get(security_id) or {}
        named = security.get("ticker_symbol") or security.get("name")
        base.append(
            str(named) if named else unnamed_symbol(security_id) if security_id else UNKNOWN_SYMBOL
        )
    counts = Counter(base)
    return [
        f"{symbol} #{crypto.security_tag(str(holding.get('security_id') or ''))}"
        if counts[symbol] > 1
        else symbol
        for symbol, holding in zip(base, holdings, strict=True)
    ]


def account_set(bundle: dict[str, Any]) -> dict[str, Any]:
    """The SimpleFIN v2 account set of a Plaid bundle. Pure: no I/O, no clock
    (the bundle's own ``fetched_at`` dates what it needs).

    The accounts come from the holdings answer. When it did not succeed (or
    was skipped), no account is listed: the login's issue says what to do."""
    fetched_at = _instant(bundle.get("fetched_at")) or datetime(1970, 1, 1, tzinfo=UTC)
    item_call = _call(bundle, ITEM_GET)
    item_body = _body(item_call)
    holdings_call = _call(bundle, HOLDINGS_GET)
    holdings_body = _body(holdings_call)
    item = _dict(item_body.get("item"))
    held_item = _dict(holdings_body.get("item"))
    item_id = str(item.get("item_id") or held_item.get("item_id") or "plaid-item")
    institution = item.get("institution_name") or held_item.get("institution_name")
    institution_id = item.get("institution_id") or held_item.get("institution_id")

    errlist: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    def add_issue(code: str, msg: str) -> None:
        if code not in seen_codes:
            seen_codes.add(code)
            errlist.append({"code": code, "msg": msg, "conn_id": item_id})

    item_error = item.get("error") if isinstance(item.get("error"), dict) else None
    if item_error:
        add_issue(*issue_for(item_error.get("error_code")))
    for call, body in ((item_call, item_body), (holdings_call, holdings_body)):
        if call is not None and not _ok(call, body):
            add_issue(*issue_for(body.get("error_code")))
    expires = _instant(item.get("consent_expiration_time"))
    if expires is not None and expires - fetched_at <= timedelta(days=CONSENT_WARNING_DAYS):
        add_issue(
            CONSENT_CODE,
            f"The bank's consent for this Plaid link ends on {expires.date().isoformat()}. "
            "Use Repair to renew it.",
        )

    status = _dict(item_body.get("status"))
    investments = _dict(status.get("investments"))
    updated = _instant(investments.get("last_successful_update"))

    accounts: list[dict[str, Any]] = []
    other = 0
    history = history_info(bundle)
    if _ok(holdings_call, holdings_body):
        securities = {
            str(s.get("security_id")): s
            for s in holdings_body.get("securities") or []
            if isinstance(s, dict) and s.get("security_id")
        }
        all_holdings = [h for h in holdings_body.get("holdings") or [] if isinstance(h, dict)]
        for account in holdings_body.get("accounts") or []:
            if not isinstance(account, dict):
                continue
            if stated_type(account) is None:
                other += 1  # bank, card and loan accounts are later slices
                continue
            entry = _account(account, all_holdings, securities, item_id, updated or fetched_at)
            if history is not None:
                _attach_history(entry, bundle, history, securities)
            accounts.append(entry)

    connection: dict[str, Any] = {
        "conn_id": item_id,
        "name": institution,
        "org_id": institution_id,
        "org_name": institution,
        "org_url": None,
    }
    if other:
        connection[OTHER_ACCOUNTS] = other
    if history is not None:
        connection[HISTORY] = history
    return {"errlist": errlist, "connections": [connection], "accounts": accounts}


def _attach_history(
    entry: dict[str, Any],
    bundle: dict[str, Any],
    history: dict[str, Any],
    holdings_securities: dict[str, dict[str, Any]],
) -> None:
    """An account's investment transactions, when the bundle's answer was
    whole (``listed``); otherwise none, and the status says why. A window
    Plaid answered only in part is never imported in part: which rows are
    missing cannot be known, and the starting balance a history sets must
    stand for exactly the rows that came."""
    entry[TRANSACTIONS_STATUS] = history["status"]
    if history["status"] != LISTED:
        return
    by_account, securities = _history_rows(bundle)
    catalog = {**holdings_securities, **securities}
    held = {
        str(h["id"]).split(":", 1)[1]: str(h["symbol"])
        for h in entry.get("holdings") or []
        if ":" in str(h.get("id"))
    }
    rows, skipped = _account_rows(
        by_account.get(str(entry["id"]), []),
        account_currency=str(entry["currency"]),
        securities=catalog,
        held=held,
    )
    entry["transactions"] = rows
    if skipped:
        entry[SKIPPED_ROWS] = skipped


def _has_account_list(bundle: dict[str, Any]) -> bool:
    call = _call(bundle, HOLDINGS_GET)
    body = _body(call)
    rows = body.get("accounts")
    return (
        _ok(call, body)
        and isinstance(rows, list)
        and all(
            isinstance(row, dict) and isinstance(row.get("account_id"), str) and row["account_id"]
            for row in rows
        )
    )


def known_accounts(bundle: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The account facts to keep for an Item from a bundle whose holdings
    answer listed its accounts (every account, investment or not; the
    duplicate-login check reads them): id, name, mask, type, subtype,
    currency and the balance date the account set gives it. None when the
    holdings did not come (keep what is known)."""
    item_body = _body(_call(bundle, ITEM_GET))
    updated = _instant(
        _dict(_dict(item_body.get("status")).get("investments")).get("last_successful_update")
    )
    fetched_at = _instant(bundle.get("fetched_at")) or datetime(1970, 1, 1, tzinfo=UTC)
    call = _call(bundle, HOLDINGS_GET)
    body = _body(call)
    if not _ok(call, body):
        return None
    out = []
    for account in body.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        balances = _dict(account.get("balances"))
        when = _instant(balances.get("last_updated_datetime")) or updated or fetched_at
        out.append(
            {
                "account_id": account.get("account_id"),
                "name": account.get("name") or account.get("official_name"),
                "mask": account.get("mask"),
                "type": account.get("type"),
                "subtype": account.get("subtype"),
                "currency": _currency(balances),
                "balance_date": when.isoformat(),
            }
        )
    return out


def _account(
    account: dict[str, Any],
    all_holdings: list[dict[str, Any]],
    securities: dict[str, dict[str, Any]],
    item_id: str,
    fallback_balance_time: datetime,
) -> dict[str, Any]:
    account_id = str(account.get("account_id"))
    balances = _dict(account.get("balances"))
    currency = _currency(balances) or "USD"
    # The mask stays out of the name (#961): it is its own key, which only the
    # admin discovery reads. Every reader of the name (the inventory,
    # ``feed_status``, the mapping plan's name and path, audit rows) gets the
    # bank's name alone.
    name = str(account.get("name") or account.get("official_name") or "Investment account")
    mask = account.get("mask")
    balance_time = _instant(balances.get("last_updated_datetime")) or fallback_balance_time

    cash = Decimal(0)
    positions = []
    unvested = False
    for holding in all_holdings:
        if str(holding.get("account_id")) != account_id:
            continue
        security = securities.get(str(holding.get("security_id")))
        value = _dec(holding.get("institution_value"))
        if is_currency_position(security, currency) and value is not None:
            cash += value
            continue
        positions.append(holding)
    out_holdings = []
    for holding, symbol in zip(positions, _symbols(positions, securities), strict=True):
        security = securities.get(str(holding.get("security_id"))) or {}
        quantity = _dec(holding.get("quantity"))
        value = _dec(holding.get("institution_value"))
        vested = _dec(holding.get("vested_quantity"))
        if vested is not None and quantity is not None and vested < quantity:
            # Decision 107: unvested units are not owned. Store what is
            # vested, and tell the true-up (the balance may count them).
            unvested = True
            quantity = vested
            value = _dec(holding.get("vested_value"))
        out_holdings.append(
            {
                "id": f"{account_id}:{holding.get('security_id')}",
                "symbol": symbol,
                "description": security.get("name") or symbol,
                "currency": _currency(holding) or currency,
                "shares": _num(quantity),
                "market_value": _num(value),
                "cost_basis": _num(_dec(holding.get("cost_basis"))),
            }
        )

    out: dict[str, Any] = {
        "id": account_id,
        "name": name,
        "conn_id": item_id,
        "currency": currency,
        "balance": _num(_dec(balances.get("current"))),
        "balance-date": int(balance_time.timestamp()),
        "transactions": [],
        "holdings": out_holdings,
        STATED_TYPE: stated_type(account),
        REPORTED_CASH: str(cash),
    }
    available = _dec(balances.get("available"))
    if available is not None:
        out["available-balance"] = str(available)
    if isinstance(mask, str) and mask.strip():
        out[MASK] = mask.strip()
    if unvested:
        out[UNVESTED] = True
    return out


# ---------------------------------------------------------------------------
# Investment transactions (slice 2): the mapping table, pure
# ---------------------------------------------------------------------------

# Plaid's investment transaction types. ``buy`` and ``sell`` move shares the
# way the type says (the sign comes from the type: Plaid documents it, and
# Sure found the row's own sign unreliable); ``transfer`` moves them the way
# the row says; ``cash`` and ``fee`` never move shares, whatever quantity or
# fee they carry (the spike saw a cash contribution with a quantity).
_TRADE_TYPES = frozenset({"buy", "sell"})
_CASH_TYPES = frozenset({"cash", "fee"})
CANCEL = "cancel"
_KNOWN_TYPES = _TRADE_TYPES | _CASH_TYPES | {"transfer", CANCEL}

# Why a row became neither a cash row nor a share movement (counted per
# account in ``x-skipped-rows`` and reported with the sync).
SKIP_NO_ID = "no_id"
SKIP_NO_DATE = "no_date"
SKIP_NOTHING = "nothing_to_record"
SKIP_NO_SHARES = "trade_without_shares"  # a buy or sell with no quantity: cash only
SKIP_OTHER_CURRENCY = "other_currency"  # its cash is not in the account's currency


def _date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _text_or_none(value: Any) -> str | None:
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def history_info(bundle: dict[str, Any]) -> dict[str, Any] | None:
    """What the bundle's investment-transactions calls answered, or None when
    the sync made none: ``status`` (``listed``, ``not_ready``, ``partial`` or
    ``failed``) and Plaid's total. ``listed`` needs every page to
    have succeeded, one total throughout, and that many distinct rows."""
    calls = [
        c
        for c in bundle.get("calls") or []
        if isinstance(c, dict) and c.get("endpoint") == TRANSACTIONS_GET
    ]
    if not calls:
        return None
    info: dict[str, Any] = {}
    totals: set[int] = set()
    ids: set[str] = set()
    # Rows that carry no usable id still count towards Plaid's total: they
    # are skipped one by one (``map_row``), never the whole answer's cause
    # to read as partial.
    nameless = 0
    for call in calls:
        body = _body(call)
        if not _ok(call, body):
            code = body.get("error_code")
            info["status"] = NOT_READY if code == "PRODUCT_NOT_READY" else FAILED
            return info
        total = body.get("total_investment_transactions")
        if isinstance(total, int) and not isinstance(total, bool):
            totals.add(total)
        for tx in body.get("investment_transactions") or []:
            tx_id = tx.get("investment_transaction_id") if isinstance(tx, dict) else None
            if isinstance(tx_id, str) and tx_id:
                ids.add(tx_id)
            else:
                nameless += 1
    if len(totals) == 1:
        info["total"] = next(iter(totals))
    whole = len(totals) == 1 and len(ids) + nameless == next(iter(totals))
    info["status"] = LISTED if whole else PARTIAL
    return info


def _history_rows(
    bundle: dict[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Every page's rows by account (first sighting of an id wins: offsets
    can shift between pages) and the securities they name."""
    by_account: dict[str, list[dict[str, Any]]] = {}
    securities: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for call in bundle.get("calls") or []:
        if not isinstance(call, dict) or call.get("endpoint") != TRANSACTIONS_GET:
            continue
        body = _body(call)
        for security in body.get("securities") or []:
            if (
                isinstance(security, dict)
                and isinstance(security.get("security_id"), str)
                and security["security_id"]
            ):
                securities.setdefault(security["security_id"], security)
        for tx in body.get("investment_transactions") or []:
            if not isinstance(tx, dict):
                continue
            tx_id = tx.get("investment_transaction_id")
            if isinstance(tx_id, str):
                if tx_id in seen:
                    continue
                seen.add(tx_id)
            by_account.setdefault(str(tx.get("account_id")), []).append(tx)
    return by_account, securities


def movement_symbol(
    security_id: str | None,
    securities: dict[str, dict[str, Any]],
    held: dict[str, str],
) -> str:
    """A movement's symbol as the account's snapshots spell it: the holding's
    own symbol when the account holds that security in this fetch (two
    securities sharing a ticker get the id's tag there), else the ticker,
    else the security's name, else ``unnamed_symbol`` (never the id itself).
    ``security_ref`` keeps the id, which is what a reader should key on
    (amendment 7)."""
    if security_id is None:
        return UNKNOWN_SYMBOL
    if security_id in held:
        return held[security_id]
    security = securities.get(security_id) or {}
    named = security.get("ticker_symbol") or security.get("name")
    return str(named) if named else unnamed_symbol(security_id)


def map_row(
    tx: dict[str, Any],
    *,
    account_currency: str,
    securities: dict[str, dict[str, Any]],
    held: dict[str, str],
) -> dict[str, Any] | str:
    """One Plaid investment transaction as an account-set row, or the reason
    it becomes nothing (a ``SKIP_*`` code). Pure.

    The row: ``identity`` (``plaid|<id>``), ``posted`` (the epoch of Plaid's
    ``date``, its posting date), ``amount`` (Plaid's amount negated into the
    ledger's sign, exactly as stated: ``fees`` are never added or taken away;
    "0" when there is no cash in the account's currency), ``description``
    (Plaid's name), ``x-trade`` for a ``buy``, ``sell`` or ``cancel`` that carries cash,
    and ``movement`` when the row moves shares or cancels a movement
    (``share_movements``; every number a decimal string, rounded only where
    it is stored). ``x-unmapped`` names what did not map on a row that still
    carries cash."""
    tx_id = tx.get("investment_transaction_id")
    if not isinstance(tx_id, str) or not tx_id:
        return SKIP_NO_ID
    posted_on = _date(tx.get("date"))
    if posted_on is None:
        return SKIP_NO_DATE
    occurred_at = _instant(tx.get("transaction_datetime"))
    plaid_type = _text_or_none(tx.get("type"))
    subtype = _text_or_none(tx.get("subtype"))
    amount = _dec(tx.get("amount"))
    quantity = _dec(tx.get("quantity"))
    price = _dec(tx.get("price"))
    fees = _dec(tx.get("fees"))
    currency = _currency(tx) or account_currency
    security_id = tx.get("security_id") if isinstance(tx.get("security_id"), str) else None
    occurred_on = occurred_at.astimezone(UTC).date() if occurred_at else posted_on

    unmapped: str | None = None
    has_cash = amount is not None and amount != 0
    if has_cash and currency != account_currency:
        # Never booked as the account's own currency; the shares still move.
        has_cash, unmapped = False, SKIP_OTHER_CURRENCY
    # The ledger's sign: Plaid reports money leaving the account as positive.
    ledger_amount = -amount if has_cash and amount is not None else Decimal(0)
    has_shares = quantity is not None and quantity != 0

    kind: str | None = None
    if plaid_type in _TRADE_TYPES:
        if has_shares and quantity is not None:
            kind = "buy" if plaid_type == "buy" else "sell"
            quantity = abs(quantity) if kind == "buy" else -abs(quantity)
        elif has_cash:
            unmapped = unmapped or SKIP_NO_SHARES
    elif plaid_type == "transfer":
        if has_shares and quantity is not None:
            if subtype == "split":
                kind = "split"
            else:
                kind = "transfer_in" if quantity > 0 else "transfer_out"
    elif plaid_type in _CASH_TYPES:
        pass  # a quantity or a fee on a cash row never moves shares
    elif plaid_type != CANCEL and has_shares:
        # Type missing or one Purser does not know: its cash lands
        # uncategorized, its shares as an adjustment.
        kind = "adjustment"
    if kind is not None and kind != "adjustment" and security_id is None:
        kind = "adjustment"

    movement: dict[str, Any] | None = None
    base = {
        "provider_id": tx_id,
        "amount": str(-amount) if amount is not None else None,
        "fees": _num(fees),
        "price": _num(price),
        "currency": currency,
        "security_ref": security_id,
        "symbol": movement_symbol(security_id, securities, held),
        "occurred_at": occurred_at.isoformat() if occurred_at else None,
        "occurred_on": occurred_on.isoformat(),
        "posted_on": posted_on.isoformat(),
        "type": plaid_type,
        "subtype": subtype,
    }
    if plaid_type == CANCEL:
        cancels = tx.get("cancel_transaction_id")
        movement = {
            **base,
            "kind": CANCEL,
            "quantity": _num(quantity),
            "cancels": cancels if isinstance(cancels, str) and cancels else None,
        }
    elif kind is not None and quantity is not None:
        movement = {**base, "kind": kind, "quantity": str(quantity)}

    if not has_cash and movement is None:
        return unmapped or SKIP_NOTHING
    name = tx.get("name")
    description = (
        name.strip()
        if isinstance(name, str) and name.strip()
        else " ".join(p for p in (plaid_type, subtype) if p) or "Investment transaction"
    )
    row: dict[str, Any] = {
        "id": tx_id,
        "identity": f"{NAME}|{tx_id}",
        "posted": int(
            datetime(posted_on.year, posted_on.month, posted_on.day, tzinfo=UTC).timestamp()
        ),
        "amount": str(ledger_amount),
        "description": description,
        "pending": False,
    }
    if has_cash and (plaid_type in _TRADE_TYPES or plaid_type == CANCEL):
        row[TRADE] = True
    if movement is not None:
        row["movement"] = movement
    if unmapped is not None:
        row["x-unmapped"] = unmapped
    return row


def _account_rows(
    txs: list[dict[str, Any]],
    *,
    account_currency: str,
    securities: dict[str, dict[str, Any]],
    held: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """An account's rows in payload order and the skipped rows by reason."""
    rows: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    for tx in txs:
        mapped = map_row(tx, account_currency=account_currency, securities=securities, held=held)
        if isinstance(mapped, str):
            skipped[mapped] += 1
        else:
            rows.append(mapped)
    return rows, dict(skipped)


# ---------------------------------------------------------------------------
# The provider
# ---------------------------------------------------------------------------


def scrub(text: str, secrets: tuple[str, ...]) -> str:
    """``text`` with every exact occurrence of a secret replaced by
    ``REDACTED``. Plaid's error bodies can echo request fields."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    return text


def bundle_call(
    response: plaid.Response,
    params: dict[str, Any] | None = None,
    *,
    secrets: tuple[str, ...] = (),
) -> dict[str, Any]:
    """One call of a bundle: the endpoint, its non-secret parameters, the
    HTTP status and the body verbatim, except that the access token, the
    client id and the secret are replaced by ``REDACTED`` wherever the body
    echoes one."""
    return {
        "endpoint": response.endpoint,
        "params": dict(params or {}),
        "status": response.status,
        "body": scrub(response.text, secrets),
    }


def fetch_bundle(
    keys: plaid.Keys,
    access_token: str,
    *,
    fetched_at: datetime,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """One sync's calls for one Item, as the bundle to archive.

    ``/item/get`` once (it is rate-limited per Item, so never twice in a
    sync), then the holdings unless the Item already reports an error the
    holdings call cannot get past, then, when the holdings came, every page
    of ``/investments/transactions/get`` for the whole 24 months (slice 2),
    each archived with its non-secret parameters (the dates, ``count`` and
    ``offset``). An answer that is no success (PRODUCT_NOT_READY while Plaid
    still gathers the history, a rate limit between pages, a transport
    failure) ends the paging; the account set then imports none of the
    window, and nothing about the transactions call fails the sync or costs
    the holdings.

    The bodies are archived verbatim except that ``bundle_call`` replaces
    any echoed access token, client id or secret with ``REDACTED``. A refusal
    that is no answer about the Item raises ``PlaidError`` and nothing is
    archived: rejected keys (an instance problem), a rate limit (back off to
    the next sync) or a transport failure."""
    secrets = (access_token, keys.client_id, keys.secret)
    calls: list[dict[str, Any]] = []
    item_answer = plaid.request(keys, ITEM_GET, {"access_token": access_token}, client=client)
    _raise_unless_item_answer(item_answer)
    calls.append(bundle_call(item_answer, secrets=secrets))
    if item_answer.ok and _item_error(item_answer) not in STOPS_HOLDINGS:
        holdings = plaid.request(keys, HOLDINGS_GET, {"access_token": access_token}, client=client)
        _raise_unless_item_answer(holdings)
        calls.append(bundle_call(holdings, secrets=secrets))
        if holdings.error() is None:
            end = fetched_at.astimezone(UTC).date()
            window = (end - timedelta(days=HISTORY_DAYS), end)
            calls.extend(_transaction_pages(keys, access_token, window, secrets, client=client))
    return {
        "provider": NAME,
        "schema": SCHEMA,
        "environment": keys.environment,
        "fetched_at": fetched_at.isoformat(),
        "calls": calls,
    }


def _item_error(answer: plaid.Response) -> Any:
    """The Item's own error code in an answer (``item.error.error_code``)."""
    try:
        body = answer.json()
    except ValueError:
        return None
    return _dict(_dict(_dict(body).get("item")).get("error")).get("error_code")


def _transaction_pages(
    keys: plaid.Keys,
    access_token: str,
    window: tuple[date, date],
    secrets: tuple[str, ...],
    *,
    client: httpx.Client | None,
) -> list[dict[str, Any]]:
    """Every page of the window, in offset order, as bundle calls. Paging
    stops at the first answer that is no success (it is archived: a
    PRODUCT_NOT_READY says the history is still arriving), at a refusal that
    is no answer at all (nothing to archive: the window is then partial), at
    Plaid's total, or after ``TRANSACTIONS_MAX_PAGES``."""
    start, end = window
    calls: list[dict[str, Any]] = []
    offset = 0
    for _page in range(TRANSACTIONS_MAX_PAGES):
        params = {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "count": TRANSACTIONS_PAGE,
            "offset": offset,
        }
        try:
            answer = plaid.request(
                keys,
                TRANSACTIONS_GET,
                {
                    "access_token": access_token,
                    "start_date": params["start_date"],
                    "end_date": params["end_date"],
                    "options": {"count": TRANSACTIONS_PAGE, "offset": offset},
                },
                client=client,
            )
        except plaid.PlaidError:
            break  # a transport failure: the window stays partial
        failure = answer.error()
        if failure is not None and failure.rate_limited:
            break  # nothing about the Item to archive; the next sync asks again
        calls.append(bundle_call(answer, params, secrets=secrets))
        if failure is not None:
            break
        try:
            body = answer.json()
        except ValueError:
            break
        rows = body.get("investment_transactions") if isinstance(body, dict) else None
        total = body.get("total_investment_transactions") if isinstance(body, dict) else None
        if not isinstance(rows, list) or not rows:
            break
        offset += len(rows)
        if not isinstance(total, int) or offset >= total:
            break
    return calls


def _raise_unless_item_answer(answer: plaid.Response) -> None:
    failure = answer.error()
    if failure is None:
        return
    if failure.error_type == "ITEM_ERROR" or failure.error_code in _ISSUES:
        return  # an answer about the Item: archived, read as an issue
    if failure.error_code == "PRODUCT_NOT_READY":
        return
    if failure.error_type == "INSTITUTION_ERROR":
        return
    raise failure


def _sync(session: "Session", *, connection: Connection, client: httpx.Client | None) -> Synced:
    """A Plaid sync's fetch and import (#688 slice 1b, DESIGN §7.7): fetch
    one bundle (``/item/get`` once, then the holdings and the investment
    transactions), archive it as ONE raw fetch before anything reads it, and
    import it. Holdings and balances are as of now, so there is no window:
    the import runs with ``window_start=None`` (Plaid's investment rows are
    never pending, and each is identified by Plaid's own id), there are no
    gap pages and no outage repair.

    A refusal that is no answer about the Item fails the sync without
    archiving anything: rejected keys or a transport failure set the status
    to ``error``; a rate limit (``/item/get`` is limited per Item) backs off
    to the next sync and leaves the status alone. Either way ``sync.failed``
    is emitted, flushed and not committed, as for SimpleFIN."""
    from purser import events
    from purser.feed import importer, plaid_link, service, simplefin

    if service._fetches_today(session, connection.id) >= simplefin.BRIDGE_MAX_FETCHES_PER_DAY:
        raise service.FeedError(
            f"Plaid sync limit reached ({simplefin.BRIDGE_MAX_FETCHES_PER_DAY} syncs/day "
            "for this link); try later"
        )

    if connection.credential_enc is None or connection.status == "disabled":
        raise service.FeedError("this Plaid link was removed; it no longer syncs")
    provider = PROVIDER
    credential = provider.credential(connection)
    try:
        keys = plaid_link.keys()
        if keys is None:
            raise plaid.PlaidError(
                ITEM_GET,
                status=None,
                error_type="PURSER",
                error_code="NO_PLAID_KEYS",
            )
        bundle = fetch_bundle(keys, credential, fetched_at=datetime.now(UTC), client=client)
    except plaid.PlaidError as exc:
        if not exc.rate_limited:
            connection.status = "error"
        events.emit(
            session,
            type_="sync.failed",
            entity_type="connection",
            entity_id=connection.id,
            payload={
                "error": str(exc),
                "provider": NAME,
                **({"deferred": "rate_limited"} if exc.rate_limited else {}),
            },
        )
        session.flush()
        if exc.rate_limited:
            raise service.FeedError(
                f"Plaid asked Purser to slow down; the next sync tries again ({exc})"
            ) from None
        if exc.keys_rejected:
            raise service.FeedError(
                f"Plaid refused the keys in Settings; check them ({exc})"
            ) from None
        raise service.FeedError(f"sync failed: {exc}") from None
    raw = service._archive_payload(session, connection.id, bundle)
    payload = provider.account_set(bundle)
    plaid_link.record_item_facts(session, connection, bundle)
    stats = importer.import_fetch(session, raw, window_start=None, notify_sign_changes=False)
    return Synced(
        raw=raw,
        payload=payload,
        stats=stats,
        window_start=None,
        complete_account_list=_has_account_list(bundle),
        accounts_outside_scope=frozenset(
            row["account_id"]
            for row in known_accounts(bundle) or []
            if row.get("account_id") and row.get("type") != "investment"
        ),
        audit={
            "provider": NAME,
            "calls": [call["endpoint"] for call in bundle["calls"]],
        },
    )


class Plaid:
    """The Plaid provider (``purser.feed.providers.Provider``)."""

    name = NAME
    # Repaired from Purser (update mode); one Item is one login; no window.
    login_fix = "repair"
    supports_refetch = False
    one_login = True

    def sync(
        self, session: "Session", connection: Connection, *, client: httpx.Client | None
    ) -> Synced:
        return _sync(session, connection=connection, client=client)

    def credential(self, connection: Connection) -> str:
        if connection.credential_enc is None:
            raise ValueError("the Plaid link has no access token (it was removed)")
        return crypto.decrypt(connection.credential_enc)

    def verify_payload(
        self, connection: Connection, *, client: httpx.Client | None
    ) -> tuple[dict[str, Any], bool]:
        from purser import clock
        from purser.feed import plaid_link

        keys = plaid_link.keys()
        if keys is None:
            raise plaid.PlaidError(
                HOLDINGS_GET, status=None, error_type="PURSER", error_code="NO_PLAID_KEYS"
            )
        credential = self.credential(connection)
        answer = plaid.request(keys, HOLDINGS_GET, {"access_token": credential}, client=client)
        _raise_unless_item_answer(answer)
        bundle = {
            "provider": NAME,
            "schema": SCHEMA,
            "environment": keys.environment,
            "fetched_at": clock.ledger_now().isoformat(),
            "calls": [bundle_call(answer, secrets=(credential, keys.client_id, keys.secret))],
        }
        return bundle, _has_account_list(bundle)

    def account_set(self, payload: dict[str, Any]) -> dict[str, Any]:
        return account_set(payload)

    def row_identities(self, sf_account: dict[str, Any], *, mirror: bool = False) -> list[str]:
        """Plaid's own row id under the keyed hash (#688 slice 2): the
        identity never depends on the row's content, so a mirror is the same
        identity (there is no sign-flipped copy of an id to look for)."""
        out = []
        for row in sf_account.get("transactions") or []:
            stated = row.get("identity") if isinstance(row, dict) else None
            if not isinstance(stated, str) or not stated.startswith(f"{NAME}|"):
                raise PlaidRowsUnsupported(
                    "a Plaid row without Plaid's own id cannot be identified; it never takes "
                    "SimpleFIN's content recipe"
                )
            out.append(envelope.stated_identity(stated))
        return out

    def mirror_identities(self, sf_account: dict[str, Any]) -> list[str | None]:
        """None for every row: the sign-change guard (#638) looks for a
        content identity with the amount negated, and an id has none."""
        return [None for _ in self.row_identities(sf_account)]


PROVIDER = Plaid()
