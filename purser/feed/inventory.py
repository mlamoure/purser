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
import uuid
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import appsettings, clock, crypto
from purser.feed import drift, envelope, providers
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
# by where its provider fixes a login (``Provider.login_fix``, #688): sign in
# again at SimpleFIN Bridge, or repair the link from Purser (Plaid's update
# mode, the same Item), except one the provider no longer has, which can only
# be linked again.
REPAIR = "repair"
AT_SIMPLEFIN = "simplefin_bridge"
LINK_AGAIN = "link_again"


def login_action(provider: str, code: str | None) -> str | None:
    """The action a login's issue asks of the person, or None when it asks
    none (no issue, or a ``gen.*`` one that clears by itself)."""
    if not code or not code.startswith("con"):
        return None
    if providers.get(provider).login_fix == REPAIR:
        return LINK_AGAIN if code.startswith("con.removed") else REPAIR
    return AT_SIMPLEFIN


def feed_inventory(session: Session, *, redact: bool) -> list[dict[str, Any]]:
    """One entry per connection that is not disabled (SimpleFIN or Plaid): its
    provider, status and last sync, and its bank logins with their accounts.
    A login with a connection-level issue says what the person does about it
    (``action``: ``simplefin_bridge``, ``repair`` or ``link_again``). A
    connection whose service refused Purser's own access since its latest
    completed sync carries the provider's words for it (``access_refused``,
    #1098)."""
    from purser.feed import health

    today = clock.ledger_today()
    stale_days = appsettings.effective().feed_stale_days
    refused = health.access_refused(session)
    out = []
    for connection in session.execute(
        select(Connection).where(Connection.status != "disabled").order_by(Connection.created_at)
    ).scalars():
        entry = _with_provider_facts(
            session,
            connection,
            _connection_entry(
                session, connection, redact=redact, today=today, stale_days=stale_days
            ),
        )
        entry["access_refused"] = refused.get(connection.id)
        out.append(entry)
    return out


def attention_inventory(session: Session, *, redact: bool) -> list[dict[str, Any]]:
    """The bank problems the summary counted, without loading raw fetches."""
    from purser import attention
    from purser.feed import health

    stale_days = appsettings.effective().feed_stale_days
    connections: dict[uuid.UUID, dict[str, Any]] = {
        connection.id: {
            "connection_id": None if redact else connection.id,
            "provider": connection.provider,
            "status": connection.status,
            "last_sync_at": connection.last_fetch_at,
            "stale_days": stale_days,
            "logins": [],
        }
        for connection in session.scalars(
            select(Connection)
            .where(Connection.status != "disabled")
            .order_by(Connection.created_at)
        )
    }
    for problem in health.login_problems(session):
        entry = connections.get(problem["connection_id"])
        if entry is None:
            continue
        entry["logins"].append(
            {
                "attention_id": crypto.bank_login_ref(
                    problem["connection_id"], str(problem["conn_id"])
                ),
                "institution": problem["institution"],
                "account_id": problem.get("account_id"),
                "cause": (
                    "account_missing"
                    if problem.get("account_id")
                    else "provider_failure"
                    if problem["conn_id"] == health.ACCESS_CODE
                    else None
                ),
                "settings_url": (
                    attention.feed_settings_url(problem["account_id"])
                    if problem.get("account_id")
                    else None
                ),
                "issue": {"code": problem["code"] or "", "message": problem["message"] or ""},
                "action": problem["action"],
                "accounts": [],
            }
        )
    return list(connections.values())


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
    if gaps_by_id or unvested_ids:
        ids_paths = session.execute(
            select(Account.id, Account.path).where(Account.connection_id == connection.id)
        ).all()
        for account_id, path in ids_paths:
            if str(account_id) in gaps_by_id:
                gaps[str(path)] = gaps_by_id[str(account_id)]
            if str(account_id) in unvested_ids:
                unvested.add(str(path))
    # A connection that is one login (a Plaid link): its latest fetch says
    # how many accounts this version does not read, and any general issue
    # (history still arriving, the institution unavailable), which a
    # SimpleFIN login does not show (decision 97).
    other = 0
    general: envelope.Issue | None = None
    if providers.of_connection(connection).one_login:
        from purser.feed.service import latest_sync_fetch

        raw = latest_sync_fetch(session, connection.id)
        payload = envelope.load(raw) if raw else {}
        other = sum(
            int(c.get(envelope.OTHER_ACCOUNTS) or 0)
            for c in payload.get("connections") or []
            if isinstance(c, dict)
        )
        general = next((i for i in envelope.issues(payload) if i.prefix == "gen"), None)
    entry["provider"] = connection.provider
    for login in entry["logins"]:
        if login.get("issue") is None and general is not None:
            login["issue"] = {"code": general.code, "message": general.msg}
        issue = login.get("issue")
        login["action"] = login_action(connection.provider, issue["code"] if issue else None)
        login["other_accounts"] = other
        for account in login["accounts"]:
            account["cash_difference"] = gaps.get(account["account"] or "")
            # Holdings stored at their vested figures (decision 107): the
            # broker's balance counts units the person does not own yet.
            account["unvested"] = (account["account"] or "") in unvested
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
        balance_date = drift.balance_day(sf_account.get("balance-date"))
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
    for connection in inventory:
        if connection["last_sync_at"] and (
            last_sync is None or connection["last_sync_at"] > last_sync
        ):
            last_sync = connection["last_sync_at"]
        refused = connection.get("access_refused")
        if refused and not connection["logins"]:
            # Refused before any completed sync listed a login (#1098).
            logins.append(
                {
                    "provider": connection["provider"],
                    "status": "needs_login",
                    "issue": refused,
                    "action": login_action(connection["provider"], "con.access"),
                    "accounts": 0,
                    "connected": 0,
                }
            )
        for login in connection["logins"]:
            accounts = login["accounts"]
            problem = login["issue"]
            if refused:
                # The service refused Purser's own access since the latest
                # completed sync (#1098): every login of it waits on that.
                problem = {"code": "con.auth", "message": refused}
                login = {**login, "action": login_action(connection["provider"], "con.access")}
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
    return out
