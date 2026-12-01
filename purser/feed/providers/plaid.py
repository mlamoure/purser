"""Plaid behind the provider seam (issue #688 slice 1b, DESIGN §7.7).

What is Plaid's own:

- **The credential.** One Plaid Item is one connection
  (``connections.provider = 'plaid'``); its access token is the connection's
  credential, encrypted in ``connections.credential_enc``. The team's client id,
  secret and environment are instance settings (``purser.feed.plaid_link``).
- **One fetch.** ``/item/get`` once, then ``/investments/holdings/get`` unless
  the Item already says it needs the person, then (slice 2) every page of
  ``/investments/transactions/get`` for the sync's date window when the
  holdings came. Bank and card accounts are slice 4.
- **The archived payload** is a bundle, archived as ONE ``raw_fetches`` row
  (``source = 'plaid'``) before anything reads it::

      {"provider": "plaid", "schema": 1, "environment": "sandbox",
       "fetched_at": "2026-11-29T12:00:00+00:00",
       "calls": [{"endpoint": "/item/get", "params": {}, "status": 200,
                  "body": "<the response text, verbatim>"}, ...]}

  ``params`` holds only non-secret request parameters; the access token and
  the keys are never in it, and any body that echoes one has it replaced by
  ``REDACTED`` (the only change to a body). When the holdings do not come,
  ``/accounts/get`` and the accounts Purser last knew (``KNOWN_ACCOUNTS``, a
  Purser entry marked ``"source": "purser"``) are archived too. An
  investment-transactions page Purser cannot read as a whole (no object, its
  lists or total of the wrong type) is not archived: a Purser entry for that
  endpoint (``"source": "purser"``, ``INVALID_RESPONSE`` and the reason, never
  Plaid's text) stands in for it, and the history of that sync is ``failed``;
  the holdings before it are archived and imported as ever.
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
  ``share_movements``), or both. ``x-trade`` marks a ``buy`` or ``sell`` row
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

import json
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from purser import crypto
from purser.core import ledger as core_ledger
from purser.feed import plaid
from purser.models import Connection

NAME = "plaid"
SCHEMA = 1
ITEM_GET = "/item/get"
HOLDINGS_GET = "/investments/holdings/get"
ACCOUNTS_GET = "/accounts/get"
TRANSACTIONS_GET = "/investments/transactions/get"
# Plaid's largest page for the investment-transactions call, and how many
# pages one sync reads at most (a 24-month window of 20,000 rows). A window
# with more rows, or one whose paging stops early (a rate limit, an error,
# Plaid's total changing between pages), is not whole: nothing of it is
# imported and the next sync asks again.
TRANSACTIONS_PAGE = 500
TRANSACTIONS_MAX_PAGES = 40
# The whole window Plaid keeps (24 months), and how far behind the last whole
# answer a later sync reaches: investment rows post at settlement and an
# institution can add one late; a wider window costs nothing per call (the
# product is a monthly subscription on a paid plan, never billed per call).
HISTORY_DAYS = 730
OVERLAP_DAYS = 30
# Not a Plaid call: the accounts Purser last knew for the Item, which a sync
# that got no account list from Plaid (a login error, an outage) archives in
# its bundle under this name, marked ``"source": "purser"``, so its accounts
# stay listed and go stale by the usual rule instead of vanishing.
KNOWN_ACCOUNTS = "purser/known_accounts"
# What replaces a secret wherever a Plaid body echoes one (the access token,
# the client id, the secret) before the body is archived.
REDACTED = "[redacted by Purser]"

# Account-set keys only a Plaid account carries (SimpleFIN never sends an
# ``x-`` key): the Purser account type Plaid's own type states, the reported
# cash (the currency positions' total), and whether a holding reports fewer
# vested units than it holds.
STATED_TYPE = "x-provider-type"
REPORTED_CASH = "x-reported-cash"
UNVESTED = "x-unvested"
# The fetch delivered no holdings for the account (the holdings call failed
# or was skipped): it is listed from ``/accounts/get`` or from what Purser
# last knew, with no holdings, and nothing is imported or trued up from it.
HOLDINGS_MISSING = "x-holdings-missing"
# On the connections entry: how many accounts of the Item are not
# investment accounts, which this version does not read.
OTHER_ACCOUNTS = "x-other-accounts"
# On the connections entry (slice 2): what the investment-transactions call
# answered for this bundle: ``status`` (``listed``: every page came and the
# rows add up to Plaid's total; ``not_ready``: Plaid is still gathering it,
# PRODUCT_NOT_READY; ``partial``: the paging stopped early; ``failed``: Plaid
# refused it), the window and Plaid's total. ``listed`` is never a claim that
# the history is whole: Plaid gives no such signal without a webhook.
HISTORY = "x-history"
LISTED = "listed"
NOT_READY = "not_ready"
PARTIAL = "partial"
FAILED = "failed"
# On an account: the history status it shares with its Item, and the rows
# that became neither a cash row nor a share movement, counted by reason.
TRANSACTIONS_STATUS = "x-transactions"
SKIPPED_ROWS = "x-skipped-rows"
# On a row: Plaid states a buy or sell (the trade mark at import).
TRADE = "x-trade"

# The account's mask (Plaid: the last 2 to 4 alphanumeric characters of its
# account number), kept apart from its name (#961). Only the discovery an
# administrator's own browser sign-in maps accounts from shows it; it never
# goes into a name, a proposed ledger name or path, an event, a log line, an
# audit row or anything an API token reads (decision 100).
MASK = "x-mask"

# The largest number a sync accepts from Plaid (#961): the narrowest column a
# Plaid number reaches is NUMERIC(20, 6) (14 integer digits); one digit below
# it leaves room for the sums the true-up and the cash total make.
MAX_NUMBER = Decimal(10) ** 13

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


def row_identity(stated: str) -> str:
    """The stored identity of a row whose provider states its id
    (``plaid|<id>``): the keyed hash of its SHA-256, as
    ``transactions.content_hash`` stores every identity (decision 36)."""
    import hashlib

    return crypto.keyed_hash(hashlib.sha256(stated.encode()).hexdigest())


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


def _parsed_instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _instant_in_range(moment: datetime) -> bool:
    """Whether ``moment``'s UTC day is a ledger date (``core.ledger``): an
    offset can carry the first or the last day Python represents past it."""
    try:
        return core_ledger.date_in_range(moment.astimezone(UTC).date())
    except OverflowError:
        return False


def _instant(value: Any) -> datetime | None:
    """An instant Plaid states, or None when there is none, it does not parse
    or its day is outside the ledger's dates."""
    moment = _parsed_instant(value)
    return moment if moment is not None and _instant_in_range(moment) else None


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

    The accounts come from the holdings answer when it succeeded. When it did
    not (or was skipped), they come from ``/accounts/get`` if that answered,
    else from what Purser last knew (``KNOWN_ACCOUNTS``): listed with no
    holdings and marked ``HOLDINGS_MISSING``, so discovery and mapping keep
    them, staleness ages them from their last balance date, and the importer
    and the true-up take nothing from them."""
    fetched_at = _instant(bundle.get("fetched_at")) or datetime(1970, 1, 1, tzinfo=UTC)
    item_call = _call(bundle, ITEM_GET)
    item_body = _body(item_call)
    holdings_call = _call(bundle, HOLDINGS_GET)
    holdings_body = _body(holdings_call)
    accounts_call = _call(bundle, ACCOUNTS_GET)
    accounts_body = _body(accounts_call)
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
    else:
        known_call = _call(bundle, KNOWN_ACCOUNTS)
        known: list[dict[str, Any]] = []
        if known_call is not None:
            try:
                parsed = plaid.parse(str(known_call.get("body") or "[]"))
            except ValueError:
                parsed = []
            known = [a for a in parsed if isinstance(a, dict)]
        # Not updated since the last time holdings came: the known balance
        # date ages the account, so a long outage goes stale by the usual
        # rule (Plaid's own date wins when the account states one).
        last_good = {
            str(a.get("account_id")): _instant(a.get("balance_date"))
            for a in known
            if a.get("account_id")
        }
        listed: list[dict[str, Any]] = []
        if _ok(accounts_call, accounts_body):
            listed = [a for a in accounts_body.get("accounts") or [] if isinstance(a, dict)]
        else:
            listed = [_from_known(a) for a in known]
        for account in listed:
            if stated_type(account) is None:
                other += 1
                continue
            since = last_good.get(str(account.get("account_id"))) or updated or fetched_at
            entry = _account(account, [], {}, item_id, since)
            entry.pop(REPORTED_CASH, None)
            entry[HOLDINGS_MISSING] = True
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
    missing cannot be known, and the opening cash a history sets must stand
    for exactly the rows that came."""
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


def _from_known(fact: dict[str, Any]) -> dict[str, Any]:
    """A stored account fact (``known_accounts``) in Plaid's account shape:
    no balance (Purser does not invent one), the last balance date kept."""
    return {
        "account_id": fact.get("account_id"),
        "name": fact.get("name"),
        "mask": fact.get("mask"),
        "type": fact.get("type"),
        "subtype": fact.get("subtype"),
        "balances": {
            "current": None,
            "iso_currency_code": fact.get("currency"),
            "last_updated_datetime": fact.get("balance_date"),
        },
    }


def known_accounts(bundle: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The account facts to keep for an Item from a bundle whose holdings
    answer listed its accounts (every account, investment or not): id, name,
    mask, type, subtype, currency and the balance date the account set gives
    it. None when the holdings did not come (keep what is known)."""
    item_body = _body(_call(bundle, ITEM_GET))
    updated = _instant(
        _dict(_dict(item_body.get("status")).get("investments")).get("last_successful_update")
    )
    fetched_at = _instant(bundle.get("fetched_at")) or datetime(1970, 1, 1, tzinfo=UTC)
    # Only a holdings answer: its balance dates are the last time holdings
    # came, which a later fallback ages the accounts from.
    for endpoint in (HOLDINGS_GET,):
        call = _call(bundle, endpoint)
        body = _body(call)
        if not _ok(call, body):
            continue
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
    return None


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
# A field Plaid documents as text or a number holds something else: text
# longer than ``MAX_TEXT``, a wrong type, NaN, or a number the columns cannot
# hold. The row is skipped and counted; the rest of the page imports.
SKIP_UNREADABLE = "unreadable_field"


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
    ``failed``), the window and Plaid's total. ``listed`` needs every page to
    have succeeded, one total throughout, and that many distinct rows."""
    calls = [
        c
        for c in bundle.get("calls") or []
        if isinstance(c, dict) and c.get("endpoint") == TRANSACTIONS_GET
    ]
    if not calls:
        return None
    params = _dict(calls[0].get("params"))
    info: dict[str, Any] = {
        "start": params.get("start_date"),
        "end": params.get("end_date"),
        "pages": len(calls),
    }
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
            if info["status"] == FAILED and isinstance(code, str):
                info["error_code"] = code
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
            # A security with an unreadable field is left out of the
            # catalog: a movement naming it takes its id's spelling.
            if (
                isinstance(security, dict)
                and isinstance(security.get("security_id"), str)
                and security["security_id"]
                and security_readable(security)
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
    (Plaid's name), ``x-trade`` for a ``buy`` or ``sell`` that carries cash,
    and ``movement`` when the row moves shares or cancels a movement
    (``share_movements``; every number a decimal string, rounded only where
    it is stored). ``x-unmapped`` names what did not map on a row that still
    carries cash."""
    if not row_readable(tx):
        return SKIP_UNREADABLE
    tx_id = tx.get("investment_transaction_id")
    if not isinstance(tx_id, str) or not tx_id:
        return SKIP_NO_ID
    posted_on = _date(tx.get("date"))
    if posted_on is None:
        return SKIP_NO_DATE
    occurred_at = _parsed_instant(tx.get("transaction_datetime"))
    if not core_ledger.date_in_range(posted_on) or (
        occurred_at is not None and not _instant_in_range(occurred_at)
    ):
        # A date no ledger row may carry (or an offset that carries the
        # instant past the last day Python represents): the row's problem
        # only, skipped and counted like any unreadable field.
        return SKIP_UNREADABLE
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
    review: str | None = None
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
        # uncategorized, its shares as an adjustment a person should see.
        kind, review = "adjustment", "type_missing" if plaid_type is None else "type_unknown"
    if kind is not None and kind != "adjustment" and security_id is None:
        kind, review = "adjustment", "no_security"
    if (
        kind in ("buy", "sell")
        and amount is not None
        and amount != 0
        and (amount < 0) == (kind == "buy")
    ):
        # Plaid's cash for a buy leaves the account (positive) and a sale's
        # arrives (negative): a sign that disagrees with the type is booked
        # as stated, and the movement is held for a person to look at.
        review = "amount_sign"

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
        movement = {**base, "kind": kind, "quantity": str(quantity), "review": review}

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
    if has_cash and plaid_type in _TRADE_TYPES:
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
    """An account's rows in payload order, cancellations last (each names a
    movement the same payload may carry), and the skipped rows by reason."""
    rows: list[dict[str, Any]] = []
    cancels: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    for tx in txs:
        mapped = map_row(tx, account_currency=account_currency, securities=securities, held=held)
        if isinstance(mapped, str):
            skipped[mapped] += 1
            continue
        movement = mapped.get("movement")
        (cancels if movement and movement.get("kind") == CANCEL else rows).append(mapped)
    return rows + cancels, dict(skipped)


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
    known: list[dict[str, Any]] | None = None,
    transactions_window: tuple[date, date] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """One sync's calls for one Item, as the bundle to archive.

    With ``transactions_window`` (slice 2: ``(start, end)``, both inclusive)
    and holdings that came, every page of ``/investments/transactions/get``
    for that window follows, each archived with its non-secret parameters
    (the dates, ``count`` and ``offset``). An answer that is no success
    (PRODUCT_NOT_READY while Plaid still gathers the history, a rate limit
    between pages, a transport failure) ends the paging and is archived or
    left out as it came; the account set then imports none of the window. So
    does a page Purser cannot read as a whole (``history_page_problem``): a
    Purser entry stands in for it (``unreadable_page``), and nothing about
    the transactions call ever fails the sync or costs the holdings. A single
    row with an unreadable field is the row's problem only: it is skipped
    and counted (``SKIP_UNREADABLE``).

    ``/item/get`` once (it is rate-limited per Item, so never twice in a
    sync), then the holdings unless the Item already reports an error the
    holdings call cannot get past. When the holdings did not come, the
    accounts still have to: ``/accounts/get`` (not billed) unless the Item
    needs the person (it fails the same way then), and the accounts Purser
    last knew (``known``, archived as ``KNOWN_ACCOUNTS``): they list the
    accounts when Plaid listed none, and date when holdings last came. The
    bodies are archived verbatim except that ``bundle_call`` replaces any
    echoed access token, client id or secret with ``REDACTED``. A refusal that is
    no answer about the Item raises ``PlaidError`` and nothing is archived:
    rejected keys (an instance problem), a rate limit (back off to the next
    sync) or a transport failure."""
    secrets = (access_token, keys.client_id, keys.secret)
    calls: list[dict[str, Any]] = []
    item_answer = plaid.request(keys, ITEM_GET, {"access_token": access_token}, client=client)
    _raise_unless_item_answer(item_answer)
    item_error = _checked(item_answer)
    calls.append(bundle_call(item_answer, secrets=secrets))
    holdings_ok = False
    if item_answer.ok and item_error not in STOPS_HOLDINGS:
        holdings = plaid.request(keys, HOLDINGS_GET, {"access_token": access_token}, client=client)
        _raise_unless_item_answer(holdings)
        _checked(holdings)
        calls.append(bundle_call(holdings, secrets=secrets))
        holdings_ok = holdings.error() is None
        if not holdings_ok:
            try:
                listed = plaid.request(
                    keys, ACCOUNTS_GET, {"access_token": access_token}, client=client
                )
                failure = listed.error()
                if failure is not None and failure.error_type == plaid.INVALID_RESPONSE:
                    raise failure
                _checked(listed)
            except plaid.PlaidError:
                # A transport failure or an answer Purser cannot read: the
                # known accounts stand in below.
                listed = None
            if listed is not None:
                calls.append(bundle_call(listed, secrets=secrets))
    if holdings_ok and transactions_window is not None:
        calls.extend(
            _transaction_pages(keys, access_token, transactions_window, secrets, client=client)
        )
    if known and not holdings_ok:
        calls.append(
            {
                "endpoint": KNOWN_ACCOUNTS,
                "source": "purser",
                "params": {},
                "status": 200,
                "body": json.dumps(known, sort_keys=True),
            }
        )
    return {
        "provider": NAME,
        "schema": SCHEMA,
        "environment": keys.environment,
        "fetched_at": fetched_at.isoformat(),
        "calls": calls,
    }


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
        problem = (
            failure.error_code or "UNREADABLE"
            if failure is not None and failure.error_type == plaid.INVALID_RESPONSE
            else history_page_problem(answer, ok=failure is None)
        )
        if problem is not None:
            # An answer Purser cannot read: the window failed for this sync
            # (nothing from it imports, the back-off counts it), never the
            # holdings before it. The page is not archived; Purser's own
            # record of why stands in its place.
            calls.append(unreadable_page(answer, params, problem))
            break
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


# The longest text Purser accepts in one field of an investment-transactions
# answer (an id, a name, a type): anything longer is no answer Plaid gives.
MAX_TEXT = 1000
_TX_TEXT = (
    "investment_transaction_id",
    "account_id",
    "security_id",
    "date",
    "transaction_datetime",
    "name",
    "type",
    "subtype",
    "iso_currency_code",
    "unofficial_currency_code",
    "cancel_transaction_id",
)
_TX_NUMBERS = ("quantity", "amount", "price", "fees")
_SECURITY_TEXT = (
    "security_id",
    "name",
    "ticker_symbol",
    "type",
    "subtype",
    "iso_currency_code",
    "unofficial_currency_code",
)


def _text_ok(value: Any) -> bool:
    """Null, or text no longer than ``MAX_TEXT`` that Postgres can store
    (``plaid.storable``: no NUL, no lone surrogate)."""
    return value is None or (
        isinstance(value, str) and len(value) <= MAX_TEXT and plaid.storable(value)
    )


def _number_ok(value: Any) -> bool:
    """Null, or a JSON number the columns hold (never NaN or Infinity, which
    ``plaid.parse`` makes floats)."""
    return value is None or (
        isinstance(value, (int, Decimal)) and not isinstance(value, bool) and _numbers_fit(value)
    )


def row_readable(tx: dict[str, Any]) -> bool:
    """Whether every field of one investment transaction is of the type
    Plaid documents (text or null, a number or null), no text is longer than
    ``MAX_TEXT`` or holds what Postgres cannot store (a NUL, a lone
    surrogate) and no number is out of the columns' range. A row that is not
    is skipped and counted (``SKIP_UNREADABLE``), alone; so is one whose
    dates are outside the ledger's (``map_row``)."""
    return all(_text_ok(tx.get(k)) for k in _TX_TEXT) and all(
        _number_ok(tx.get(k)) for k in _TX_NUMBERS
    )


def security_readable(security: dict[str, Any]) -> bool:
    """``row_readable`` for one entry of the securities catalog."""
    return all(_text_ok(security.get(k)) for k in _SECURITY_TEXT) and _numbers_fit(security)


def history_page_problem(answer: plaid.Response, *, ok: bool) -> str | None:
    """What makes an investment-transactions answer unreadable as a whole,
    as an ``INVALID_RESPONSE`` code, or None (#688 slice 2, as #961 checks
    the holdings). Every answer: ``item`` and ``item.error`` are objects when
    present and the Item's error code is text (``_checked``). A success
    (``ok``) is an object whose ``investment_transactions`` and
    ``securities`` are lists of objects and whose total is an integer, with
    every number outside those lists one the columns hold. A single row or
    security with a bad field is no problem of the page: it is skipped
    alone (``row_readable``, ``security_readable``)."""
    try:
        body = plaid.parse(answer.text)
    except ValueError:
        return "NOT_JSON" if ok else None
    if not isinstance(body, dict):
        return "NOT_AN_OBJECT" if ok else None
    problem = _item_problem(body)
    if problem is not None:
        return problem
    outside = {k: v for k, v in body.items() if k not in ("investment_transactions", "securities")}
    if not _numbers_fit(outside):
        return "NUMBER_OUT_OF_RANGE"
    if not _texts_storable(outside):
        return TEXT_NOT_STORABLE
    if not ok:
        return None
    total = body.get("total_investment_transactions")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        return "TOTAL_NOT_AN_INTEGER"
    rows = body.get("investment_transactions")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return "TRANSACTIONS_NOT_A_LIST_OF_OBJECTS"
    securities = body.get("securities", [])
    if not isinstance(securities, list) or not all(isinstance(x, dict) for x in securities):
        return "SECURITIES_NOT_A_LIST_OF_OBJECTS"
    return None


# What a bundle holds in place of an investment-transactions answer Purser
# could not read (``source`` purser, as ``KNOWN_ACCOUNTS``): the window's
# parameters, Plaid's HTTP status and Purser's own words, never Plaid's text.
UNREADABLE_MESSAGE = "Purser could not read this answer; it is not archived"


def unreadable_page(answer: plaid.Response, params: dict[str, Any], problem: str) -> dict[str, Any]:
    """The bundle call that stands in for an unreadable page: ``history_info``
    reads it as ``failed`` with ``error_code`` ``problem``."""
    return {
        "endpoint": TRANSACTIONS_GET,
        "source": "purser",
        "params": dict(params),
        "status": answer.status,
        "body": json.dumps(
            {
                "error_type": plaid.INVALID_RESPONSE,
                "error_code": problem,
                "error_message": UNREADABLE_MESSAGE,
            },
            sort_keys=True,
        ),
    }


def _checked(answer: plaid.Response) -> str | None:
    """Check an answer the sync keeps, where it arrives (#961), and return
    the Item's own error code (``item.error.error_code``), if any.

    ``plaid.Response.error`` already refuses a 2xx body that is no JSON object
    and an ``error_code`` that is no string. This adds what the account set and
    the importer rely on: ``item`` and ``item.error`` are objects when present,
    the Item's error code is a string, no number is out of the range the
    columns hold, and no text holds what Postgres cannot store (a NUL or a
    lone surrogate in a ticker, an account name, anywhere: an account set is
    stored and audited whole). A malformed answer raises ``PlaidError``
    (``INVALID_RESPONSE``), so the sync fails on its worded path (status
    ``error``, ``sync.failed``) with nothing archived or imported."""
    try:
        body = plaid.parse(answer.text)
    except ValueError:
        return None  # an error answer the archive keeps as text; nothing reads into it
    if not isinstance(body, dict):
        return None

    problem = (
        _item_problem(body)
        or (None if _numbers_fit(body) else "NUMBER_OUT_OF_RANGE")
        or (None if _texts_storable(body) else TEXT_NOT_STORABLE)
    )
    if problem is not None:
        raise plaid.PlaidError(
            answer.endpoint,
            status=answer.status,
            error_type=plaid.INVALID_RESPONSE,
            error_code=problem,
        )
    error = _dict(body.get("item")).get("error")
    code = error.get("error_code") if isinstance(error, dict) else None
    return code or None


def _item_problem(body: dict[str, Any]) -> str | None:
    """``item`` and ``item.error`` are objects when present, and the Item's
    error code is text; else the ``INVALID_RESPONSE`` code that says which."""
    item = body.get("item")
    if item is not None and not isinstance(item, dict):
        return "ITEM_NOT_AN_OBJECT"
    error = item.get("error") if isinstance(item, dict) else None
    if error is not None and not isinstance(error, dict):
        return "ITEM_ERROR_NOT_AN_OBJECT"
    code = error.get("error_code") if isinstance(error, dict) else None
    if code is not None and not isinstance(code, str):
        return "ITEM_ERROR_CODE_NOT_A_STRING"
    return None


def _numbers_fit(value: Any) -> bool:
    """Whether every JSON number in ``value`` is one the columns can hold.
    A float (``NaN``, ``Infinity``: the only floats ``plaid.parse`` makes, as
    no fractional number becomes one) is left alone: ``_dec`` drops it."""
    if isinstance(value, bool):
        return True
    if isinstance(value, Decimal):
        return value.is_finite() and abs(value) < MAX_NUMBER
    if isinstance(value, int):
        return abs(value) < MAX_NUMBER
    if isinstance(value, dict):
        return all(_numbers_fit(v) for v in value.values())
    if isinstance(value, list):
        return all(_numbers_fit(v) for v in value)
    return True


# An answer holding text Postgres cannot store (a NUL, a lone surrogate):
# where the whole answer is checked (the Item and holdings answers, the parts
# of an investment-transactions page outside its rows) it is unreadable.
TEXT_NOT_STORABLE = "TEXT_NOT_STORABLE"


def _texts_storable(value: Any) -> bool:
    """Whether every string in ``value`` (keys included) is one Postgres can
    store (``plaid.storable``). ``plaid.parse`` bounds the nesting, so the
    recursion is bounded too."""
    if isinstance(value, str):
        return plaid.storable(value)
    if isinstance(value, dict):
        return all(plaid.storable(str(k)) and _texts_storable(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_texts_storable(v) for v in value)
    return True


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


class Plaid:
    """The Plaid provider (``purser.feed.providers.Provider``)."""

    name = NAME
    error: type[Exception] = plaid.PlaidError

    def credential(self, connection: Connection) -> str:
        if connection.credential_enc is None:
            raise ValueError("the Plaid link has no access token (it was removed)")
        return crypto.decrypt(connection.credential_enc)

    def fetch(
        self,
        credential: str,
        *,
        start: date | None,
        end: date | None,
        include_pending: bool = True,
        accounts: list[str] | None = None,
        client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        """One bundle. Holdings and balances are as of now, so the window,
        pending and account arguments do not apply to slice 1b's calls."""
        from purser.feed import plaid_link

        keys = plaid_link.keys()
        if keys is None:
            raise plaid.PlaidError(
                ITEM_GET, status=None, error_type="PURSER", error_code="NO_PLAID_KEYS"
            )
        return fetch_bundle(keys, credential, fetched_at=datetime.now(UTC), client=client)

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
            out.append(row_identity(stated))
        return out

    def mirror_identities(self, sf_account: dict[str, Any]) -> list[str | None]:
        """None for every row: the sign-change guard (#638) looks for a
        content identity with the amount negated, and an id has none."""
        return [None for _ in self.row_identities(sf_account)]


PROVIDER = Plaid()
