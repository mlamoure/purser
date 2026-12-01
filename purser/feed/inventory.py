"""Read-only feed inventory for agents (#482).

Every account the bank feed (SimpleFIN, or Plaid since #688) delivers,
connected to a ledger account or not, grouped by bank login, with what an
agent needs to answer "did a new account show up at my bank?" or "which
bank needs a new login?": the login's issue, and per account whether it is
connected, how old its bank balance is, whether holdings and transactions
arrive, and any account-level issue.

Read from each connection's latest completed sync (``latest_sync_fetch``),
the same source as discovery. For tokens that withhold external identifiers
(every non-admin API token, #437) the SimpleFIN ids are left out and the
masked account-number suffixes banks put in account names are removed.
A provider that states the mask apart from the name (Plaid) never puts it in
the name (#961), and the inventory never reads it, for any token.
"""

import re
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import appsettings, clock, crypto
from purser.feed import drift, envelope
from purser.models import Account, Connection

# Masked account-number fragments banks put in display names:
# "(1234)", "( ***1234 )", "*1234", "Card-1234", "(_000)".
_MASKED_NUMBER = re.compile(r"\s*\(\s*[*xX•#_.\s-]*\d{3,}\s*\)|\s*[*xX•#]+\d{3,}|-\d{4}\b")


def redact_name(name: str | None) -> str | None:
    """A bank's account name without its masked account-number suffix."""
    if name is None:
        return None
    cleaned = " ".join(_MASKED_NUMBER.sub("", name.replace("\xa0", " ")).split())
    return cleaned or None


# What the person does about a bank login with a connection-level issue,
# by provider (#688): with SimpleFIN they sign in again at SimpleFIN Bridge;
# a Plaid link is repaired from Purser (Plaid's update mode, the same Item),
# except one Plaid no longer has, which can only be linked again. ``wait``:
# Plaid or the institution has been unavailable long enough for the link's
# accounts to go stale; nothing to do in Purser yet (Needs attention only).
REPAIR = "repair"
AT_SIMPLEFIN = "simplefin_bridge"
LINK_AGAIN = "link_again"
WAIT = "wait"


# A Plaid link whose investment history needs a look (#688 slice 2): an
# account's rows wait for a cash figure Purser can trust, or a share movement
# needs review (an unresolved cancellation, no type, no security).
CHECK_HISTORY = "check_history"
HISTORY_CODE = "history.attention"


def history_message(waiting: int, to_review: int, failures: int = 0) -> str:
    """Purser's words for a link's ``check_history`` item."""
    parts = []
    if failures:
        parts.append(
            f"the investment history has not come whole or could not be imported "
            f"{failures} times in a row (Purser waits longer before each attempt; "
            "the server log says why when an import failed)"
        )
    if waiting:
        parts.append(
            f"{waiting} account(s) wait for a cash figure Purser can trust before their "
            "investment transactions are imported"
        )
    if to_review:
        parts.append(f"{to_review} share movement(s) need a look")
    return "; ".join(parts) + "."


def history_failures(connection_id: Any, session: Any) -> int:
    """How many investment-history answers in a row a Plaid link has had that
    were not whole or could not be imported, once that reaches
    ``plaid_link.HISTORY_FAILURES_ATTENTION`` (#1013); else 0."""
    from purser.feed.plaid_link import HISTORY_FAILURES_ATTENTION
    from purser.models import PlaidItem

    item = session.get(PlaidItem, connection_id)
    count = int(item.history_partial_count or 0) if item is not None else 0
    return count if count >= HISTORY_FAILURES_ATTENTION else 0


def login_action(provider: str, code: str | None) -> str | None:
    """The action a login's issue asks of the person, or None when it asks
    none (no issue, or a ``gen.*`` one that clears by itself)."""
    if not code or not code.startswith("con"):
        return None
    if provider == "plaid":
        return LINK_AGAIN if code.startswith("con.removed") else REPAIR
    return AT_SIMPLEFIN


def feed_inventory(session: Session, *, redact: bool) -> list[dict[str, Any]]:
    """One entry per connection that is not disabled (SimpleFIN or Plaid): its
    provider, status and last sync, and its bank logins with their accounts.
    A login with a connection-level issue says what the person does about it
    (``action``: ``simplefin_bridge``, ``repair`` or ``link_again``)."""
    today = clock.ledger_today()
    stale_days = appsettings.effective().feed_stale_days
    return [
        _with_provider_facts(
            session,
            connection,
            _connection_entry(
                session, connection, redact=redact, today=today, stale_days=stale_days
            ),
        )
        for connection in session.execute(
            select(Connection)
            .where(Connection.status != "disabled")
            .order_by(Connection.created_at)
        ).scalars()
    ]


def _with_provider_facts(
    session: Session, connection: Connection, entry: dict[str, Any]
) -> dict[str, Any]:
    """What #688 adds to a connection's entry: its ``provider``, each login's
    ``action`` (what the person does about a connection-level issue) and each
    mapped account's ``cash_difference`` (a provider that states the cash
    disagreed with the balance less the holdings at the latest sync, so the
    true-up posted nothing; design amendment 5) and ``unvested`` (its holdings
    are stored at their vested figures, decision 107, so the value reads below
    the broker's balance and no cash adjustment was made)."""
    from purser.feed.service import _latest_sync_after

    latest = _latest_sync_after(session, connection.id)
    true_ups = [t for t in latest.get("balance_true_up") or [] if isinstance(t, dict)]
    # Investment transactions (#688 slice 2): the accounts whose rows waited
    # at the latest sync (no opening cash could be set: why), and whether
    # the link's history may still be arriving.
    history = latest.get("investment_history") if isinstance(latest, dict) else None
    waiting_by_id = {
        str(w.get("account_id")): str(w.get("reason"))
        for w in (history or {}).get("waiting") or []
        if isinstance(w, dict)
    }
    # Cash in another currency that was not booked, and reseats that moved a
    # reconciled day, at the latest sync: notes on the account.
    foreign_by_id = {
        str(k): int(v) for k, v in ((history or {}).get("other_currency") or {}).items()
    }
    # Rows skipped at the latest sync for a field Purser cannot read.
    unreadable_by_id = {
        str(k): int(v) for k, v in ((history or {}).get("unreadable") or {}).items()
    }
    reconciled_by_id = {
        str(o.get("account_id"))
        for o in (history or {}).get("opening_cash") or []
        if isinstance(o, dict) and o.get("reconciliation_affected")
    }
    gaps_by_id = {
        str(t.get("account_id")): str(t.get("amount"))
        for t in true_ups
        if t.get("status") == "cash_mismatch"
    }
    unvested_ids = {
        str(t.get("account_id")) for t in true_ups if t.get("status") == "unvested_holdings"
    }
    gaps: dict[str, str] = {}
    unvested: set[str] = set()
    waiting: dict[str, str] = {}
    review: dict[str, dict[str, int]] = {}
    resolved: dict[str, int] = {}
    foreign: dict[str, int] = {}
    unreadable: dict[str, int] = {}
    reconciled: set[str] = set()
    if gaps_by_id or unvested_ids or waiting_by_id or connection.provider == "plaid":
        ids_paths = session.execute(
            select(Account.id, Account.path).where(Account.connection_id == connection.id)
        ).all()
        from purser.feed import movements

        flagged = movements.review_counts(session, [a for a, _p in ids_paths])
        settled = movements.resolved_counts(session, [a for a, _p in ids_paths])
        for account_id, path in ids_paths:
            if str(account_id) in gaps_by_id:
                gaps[str(path)] = gaps_by_id[str(account_id)]
            if str(account_id) in unvested_ids:
                unvested.add(str(path))
            if str(account_id) in waiting_by_id:
                waiting[str(path)] = waiting_by_id[str(account_id)]
            if account_id in flagged:
                review[str(path)] = flagged[account_id]
            if account_id in settled:
                resolved[str(path)] = settled[account_id]
            if str(account_id) in foreign_by_id:
                foreign[str(path)] = foreign_by_id[str(account_id)]
            if str(account_id) in unreadable_by_id:
                unreadable[str(path)] = unreadable_by_id[str(account_id)]
            if str(account_id) in reconciled_by_id:
                reconciled.add(str(path))
    # A Plaid link is one login: its latest fetch says which accounts came
    # without holdings, how many accounts this version does not read, and
    # any general issue (history still arriving, the institution
    # unavailable), which a SimpleFIN login does not show (decision 97).
    missing: list[bool] = []
    other = 0
    general: envelope.Issue | None = None
    if connection.provider == "plaid":
        from purser.feed.providers import plaid as plaid_provider
        from purser.feed.service import latest_sync_fetch

        raw = latest_sync_fetch(session, connection.id)
        payload = envelope.load(raw) if raw else {}
        missing = [
            bool(a.get(plaid_provider.HOLDINGS_MISSING))
            for a in payload.get("accounts") or []
            if isinstance(a, dict)
        ]
        other = sum(
            int(c.get(plaid_provider.OTHER_ACCOUNTS) or 0)
            for c in payload.get("connections") or []
            if isinstance(c, dict)
        )
        general = next((i for i in envelope.issues(payload) if i.prefix == "gen"), None)
    from purser.feed.opening_cash import ATTENTION_REASONS as attention_reasons

    entry["provider"] = connection.provider
    pending = False
    if connection.provider == "plaid":
        from purser.feed import plaid_link
        from purser.models import PlaidItem

        pending = plaid_link.history_pending(
            session.get(PlaidItem, connection.id),
            history if isinstance(history, dict) else None,
        )
    for login in entry["logins"]:
        # Plaid may still be gathering the link's investment history, or
        # Purser is still asking for the whole window: never "complete".
        login["history_pending"] = pending
        if login.get("issue") is None and general is not None:
            login["issue"] = {"code": general.code, "message": general.msg}
        issue = login.get("issue")
        login["action"] = login_action(connection.provider, issue["code"] if issue else None)
        login["other_accounts"] = other
        # Only a reason a person can act on is a Needs attention item; a
        # reason only the institution can change is a standing note (D4).
        login_waiting = sum(
            1
            for a in login["accounts"]
            if a.get("account") and waiting.get(a["account"]) in attention_reasons
        )
        login_review = sum(
            sum(review.get(a["account"] or "", {}).values()) for a in login["accounts"]
        )
        if login["action"] is None and (
            login_waiting or login_review or history_failures(connection.id, session)
        ):
            # Not an issue of the login (it is healthy), but something the
            # person should look at: Needs attention lists it (#688 slice 2).
            login["action"] = CHECK_HISTORY
        for n, account in enumerate(login["accounts"]):
            account["cash_difference"] = gaps.get(account["account"] or "")
            # Holdings stored at their vested figures (decision 107): the
            # broker's balance counts units the person does not own yet.
            account["unvested"] = (account["account"] or "") in unvested
            # Listed without its holdings at the latest sync: not updated.
            account["holdings_missing"] = missing[n] if n < len(missing) else False
            # Its investment transactions waited at the latest sync (#688):
            # the reason no opening cash could be set from that fetch.
            account["history_waiting"] = waiting.get(account["account"] or "")
            # Share movements a person should look at (an unresolved
            # cancellation, a movement with no type or no security).
            account["movements_to_review"] = review.get(account["account"] or "")
            # Held movements a person resolved (each may be changed).
            account["movements_resolved"] = resolved.get(account["account"] or "")
            # Cash rows in another currency the latest sync did not book.
            account["cash_other_currency"] = foreign.get(account["account"] or "")
            # Rows the latest sync skipped one by one for a field Purser
            # cannot read (the rest of the history imported).
            account["rows_unreadable"] = unreadable.get(account["account"] or "")
            # The latest sync's opening-cash reseat moved the balance on the
            # account's reconciled-through day: that reconciliation is stale.
            account["reconciliation_affected"] = (account["account"] or "") in reconciled
    return entry


def _connection_entry(
    session: Session, connection: Connection, *, redact: bool, today: date, stale_days: int
) -> dict[str, Any]:
    from purser.feed.service import latest_sync_fetch

    raw = latest_sync_fetch(session, connection.id)
    payload: dict[str, Any] = envelope.load(raw) if raw else {}
    mapped = {
        account.external_id: account
        for account in session.execute(
            select(Account).where(
                Account.connection_id == connection.id, Account.external_id.is_not(None)
            )
        ).scalars()
    }
    from purser.feed.service import ignored_external_ids

    ignored = ignored_external_ids(session, connection.id)
    issues = envelope.issues(payload)
    # Keyed by the login's own id where the issue names one of the listed
    # logins (the ids can differ by a provider prefix), else by the issue's.
    login_issue: dict[str, envelope.Issue] = {}
    for i in issues:
        if i.prefix == "con" and i.conn_id:
            named = envelope.login_of_issue(payload, i)
            login_issue[(named.conn_id if named else None) or i.conn_id] = i
    account_issue = {i.account_id: i for i in issues if i.prefix == "act" and i.account_id}
    ambiguous = envelope.duplicate_account_ids(payload)

    logins: dict[str | None, dict[str, Any]] = {}

    def login_for(institution: envelope.Institution | None) -> dict[str, Any]:
        key = (
            (institution.conn_id or institution.org_id or institution.name) if institution else None
        )
        if key not in logins:
            issue = login_issue.get(key) if key else None
            logins[key] = {
                "institution": institution.name if institution else None,
                "conn_id": None if redact or institution is None else institution.conn_id,
                "url": institution.org_url if institution else None,
                "issue": {"code": issue.code, "message": issue.msg} if issue else None,
                "accounts": [],
            }
        return logins[key]

    for institution in envelope.institutions(payload):
        login_for(institution)

    for sf_account in payload.get("accounts") or []:
        if not isinstance(sf_account, dict):
            continue
        login = login_for(envelope.institution_of(payload, sf_account))
        external_id = sf_account.get("id")
        account = mapped.get(external_id)
        balance_date = drift.parse_balance_date(sf_account.get("balance-date"))
        age = (today - balance_date).days if balance_date else None
        issue = account_issue.get(str(external_id)) if external_id else None
        name = sf_account.get("name")
        login["accounts"].append(
            {
                "name": redact_name(name) if redact else name,
                "external_id": None if redact else external_id,
                # How an agent names it in a mapping call (decision 126).
                "ref": crypto.feed_account_ref(connection.id, str(external_id))
                if external_id
                else None,
                "account": account.path if account else None,
                "connected": account is not None and account.closed_at is None,
                "closed": account is not None and account.closed_at is not None,
                "balance_date": balance_date,
                "days_since_balance": age,
                "stale": age is not None and age > stale_days,
                "holdings": len(sf_account.get("holdings") or []),
                "transactions": len(sf_account.get("transactions") or []),
                "issue": {"code": issue.code, "message": issue.msg} if issue else None,
                "ambiguous": external_id in ambiguous,
                "ignored": account is None and external_id in ignored,
            }
        )

    return {
        "connection_id": None if redact else connection.id,
        "status": connection.status,
        "last_sync_at": connection.last_fetch_at,
        "protocol_version": envelope.version(payload) if raw else None,
        "stale_days": stale_days,
        "logins": list(logins.values()),
    }


def feed_status(session: Session) -> dict[str, Any]:
    """The agent summary (MCP ``feed_status``): one line per bank login, and
    only the accounts that need attention — not connected, stale, failing or
    ambiguous — so a healthy setup answers in a few lines."""
    inventory = feed_inventory(session, redact=True)
    logins: list[dict[str, Any]] = []
    attention: list[dict[str, Any]] = []
    last_sync = None
    plaid_links = 0
    for connection in inventory:
        if connection["provider"] == "plaid":
            plaid_links += 1
        if connection["last_sync_at"] and (
            last_sync is None or connection["last_sync_at"] > last_sync
        ):
            last_sync = connection["last_sync_at"]
        for login in connection["logins"]:
            accounts = login["accounts"]
            problem = login["issue"]
            logins.append(
                {
                    "institution": login["institution"],
                    "provider": connection["provider"],
                    "status": "needs_login"
                    if problem and problem["code"].startswith("con.auth")
                    else ("error" if problem else "ok"),
                    **({"issue": problem["message"]} if problem else {}),
                    **({"action": login["action"]} if login.get("action") else {}),
                    **(
                        {
                            "not_read": f"{login['other_accounts']} bank or card account(s): "
                            "only investment accounts are read in this version"
                        }
                        if login.get("other_accounts")
                        else {}
                    ),
                    "accounts": len(accounts),
                    "connected": sum(1 for a in accounts if a["connected"]),
                    **({"history_pending": True} if login.get("history_pending") else {}),
                }
            )
            for account in accounts:
                reasons = []
                if not account["connected"] and not account["closed"] and not account["ignored"]:
                    reasons.append("not_connected")
                if account["connected"] and account["stale"]:
                    reasons.append(f"stale {account['days_since_balance']}d")
                if account["issue"]:
                    reasons.append(account["issue"]["code"])
                if account["ambiguous"]:
                    reasons.append("ambiguous_id")
                if account.get("cash_difference"):
                    # The provider's cash and the balance less the holdings
                    # disagree: no cash adjustment was posted (#688).
                    reasons.append(f"cash_mismatch {account['cash_difference']}")
                if account.get("unvested"):
                    reasons.append("unvested_holdings")
                if account.get("holdings_missing") and account["connected"]:
                    # The latest sync got no holdings for it (#688).
                    reasons.append("not_updated")
                if account.get("history_waiting") and account["connected"]:
                    # Its cash rows wait (its share movements are recorded):
                    # no opening cash could be set from the latest fetch
                    # (#688 slice 2).
                    reasons.append(f"history_waiting {account['history_waiting']}")
                if account.get("cash_other_currency"):
                    reasons.append(f"cash_other_currency {account['cash_other_currency']}")
                if account.get("rows_unreadable"):
                    reasons.append(f"rows_unreadable {account['rows_unreadable']}")
                if account.get("reconciliation_affected"):
                    reasons.append("reconciliation_affected")
                for why, n in sorted((account.get("movements_to_review") or {}).items()):
                    reasons.append(f"{why} {n}")
                if reasons:
                    attention.append(
                        {
                            "institution": login["institution"],
                            "name": account["name"],
                            **({"account": account["account"]} if account["account"] else {}),
                            # An account waiting to be mapped carries its
                            # ref for map_feed_accounts (decision 126).
                            **(
                                {"ref": account["ref"]}
                                if "not_connected" in reasons and account["ref"]
                                else {}
                            ),
                            "problems": reasons,
                        }
                    )
    out: dict[str, Any] = {
        "last_sync_at": last_sync.isoformat() if last_sync else None,
        "logins": logins,
        "attention": attention,
    }
    if plaid_links:
        # Purser's own count of the Plaid links it holds; the Plaid Dashboard
        # alone knows how many Items a plan has left (#688, amendment 1).
        out["plaid_links"] = plaid_links
    return out
