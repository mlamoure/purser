"""Evidence for a ledger account's current bank mapping.

Only a provider's current, unfiltered account response comes through here.
A good row verifies an account even when it has no activity. A partial
answer can verify individual rows but never turns silence into an omission.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser.feed import envelope, importer
from purser.models import Account, Connection, RawFetch

NON_BLOCKING_ISSUES = frozenset({"gen.api", "con.auth.consent"})
PROVIDER_NAMES = {"simplefin": "SimpleFIN", "plaid": "Plaid"}


@dataclass(frozen=True)
class AccountList:
    accounts: dict[str, dict[str, Any]]
    complete: bool
    issues: list[envelope.Issue]
    payload: dict[str, Any]

    def institution(self, row: dict[str, Any]) -> envelope.Institution | None:
        return envelope.institution_of(self.payload, row)

    def problem(self, external_id: str, login: str | None) -> envelope.Issue | None:
        for issue in self.issues:
            if issue.code in NON_BLOCKING_ISSUES:
                continue
            if issue.account_id is not None:
                if issue.account_id == external_id:
                    return issue
            elif issue.conn_id is not None:
                if login is None or login == issue.conn_id or login.endswith(f"-{issue.conn_id}"):
                    return issue
            elif issue.prefix != "api":
                return issue
        return None

    def verify(self, external_id: str) -> dict[str, Any] | None:
        row = self.accounts.get(external_id)
        if row is None:
            return None
        institution = self.institution(row)
        login = institution.conn_id if institution else None
        # A v1 string does not identify which data was affected. It makes
        # the list incomplete for omissions, but an actual row still counts.
        if envelope.version(self.payload) == 2 and self.problem(external_id, login):
            return None
        return row


def listing(payload: dict[str, Any], *, complete: bool) -> AccountList:
    rows = payload.get("accounts")
    accounts: dict[str, dict[str, Any]] = {}
    if isinstance(rows, list):
        valid = [
            row
            for row in rows
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]
        ]
        counts = Counter(row["id"] for row in valid)
        accounts = {row["id"]: row for row in valid if counts[row["id"]] == 1}
        complete = complete and len(rows) == len(accounts)
    else:
        complete = False
    issues = envelope.issues(payload)
    blocking = any(issue.code != "con.auth.consent" for issue in issues)
    return AccountList(accounts, complete and not blocking, issues, payload)


def fact(
    listing_: AccountList, row: dict[str, Any], at: datetime, raw_id: object
) -> dict[str, Any]:
    institution = listing_.institution(row)
    return {
        "external_id": row["id"],
        "last_success_at": at.astimezone(UTC).isoformat(),
        "institution": institution.name if institution else None,
        "login": institution.conn_id if institution else None,
        "account_name": row.get("name"),
        "raw_id": str(raw_id),
        "cause": None,
    }


def evidence(session: Session, account: Account, sync_after: dict[str, Any]) -> dict[str, Any]:
    if not account.connection_id or not account.external_id:
        return {}
    if account.bank_link_evidence is not None:
        return account.bank_link_evidence

    # Legacy accounts can reuse a completed sync that included this account.
    # Never use discovery's fallback to an unclassified archive.
    raw_id = sync_after.get("raw_fetch_id")
    if not raw_id:
        return {}
    import uuid

    raw = session.get(RawFetch, uuid.UUID(raw_id))
    if raw is not None:
        current = listing(envelope.load(raw), complete=False)
        delivered = current.verify(account.external_id)
        if delivered is not None:
            return fact(current, delivered, raw.fetched_at, raw.id)
    return {}


def observe(
    session: Session,
    connection: Connection,
    accounts: AccountList,
    raw: RawFetch,
    previous: dict[str, Any],
    *,
    outside_scope: frozenset[str],
) -> None:
    for account in session.scalars(
        select(Account).where(
            Account.connection_id == connection.id,
            Account.external_id.is_not(None),
            Account.closed_at.is_(None),
        )
    ):
        external_id = account.external_id
        assert external_id is not None
        delivered = accounts.verify(external_id)
        if delivered is not None:
            entry = fact(accounts, delivered, raw.fetched_at, raw.id)
        else:
            entry = evidence(session, account, previous)
            issue = accounts.problem(external_id, entry.get("login"))
            cause = entry.get("cause")
            if (
                accounts.complete
                and external_id not in accounts.accounts
                and external_id not in outside_scope
            ):
                cause = "account_missing"
            elif issue and cause != "account_missing":
                cause = "provider_failure"
            entry = {**entry, "external_id": external_id, "cause": cause}
        account.bank_link_evidence = entry


def describe(provider: str, cause: str | None) -> str | None:
    name = PROVIDER_NAMES.get(provider, provider)
    return {
        "account_missing": f"{name} is no longer reporting this account",
        "unverified": f"{name} hasn't provided information for this account",
        "provider_failure": f"Purser couldn't retrieve updates from {name}",
    }.get(cause or "")


def _decimal(value: object) -> Decimal | None:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def amount_preview(currency: str, row: dict[str, Any]) -> dict[str, Any]:
    amount = next(
        (
            amount
            for tx in row.get("transactions") or []
            if isinstance(tx, dict) and (amount := _decimal(tx.get("amount"))) not in (None, 0)
        ),
        None,
    )
    return {
        "illustration": amount is None,
        "currency": currency,
        "bank_amount": amount if amount is not None else Decimal("-25.00"),
        "keep_amount": amount if amount is not None else Decimal("-25.00"),
        "reverse_amount": -amount if amount is not None else Decimal("25.00"),
    }


def cost_basis_preview(currency: str, row: dict[str, Any]) -> dict[str, Any]:
    def results(holding: dict[str, Any]) -> tuple[Any, Any]:
        return (
            importer.feed_holding(holding, cost_basis_is="total"),
            importer.feed_holding(holding, cost_basis_is="per_share"),
        )

    for holding in row.get("holdings") or []:
        if not isinstance(holding, dict) or not all(
            _decimal(holding.get(key)) is not None
            for key in ("shares", "cost_basis", "market_value")
        ):
            continue
        try:
            total, per_share = results(holding)
        except InvalidOperation:
            continue
        unknown = importer.feed_holding(holding, cost_basis_is="ignore")
        if (
            total.cost_basis is not None
            and per_share.cost_basis is not None
            and unknown.cost_basis is None
        ):
            break
    else:
        holding = {"shares": "10", "cost_basis": "50.00", "market_value": "600.00"}
        total, per_share = results(holding)
        return _cost_values(currency, holding, total.cost_basis, per_share.cost_basis, True)
    return _cost_values(currency, holding, total.cost_basis, per_share.cost_basis, False)


def _cost_values(
    currency: str,
    holding: dict[str, Any],
    total: Decimal,
    per_share: Decimal,
    illustration: bool,
) -> dict[str, Any]:
    market = Decimal(str(holding["market_value"]))
    return {
        "illustration": illustration,
        "currency": currency,
        "shares": holding["shares"],
        "reported_cost": holding["cost_basis"],
        "market_value": market,
        "total_cost": total,
        "total_gain": market - total,
        "per_share_cost": per_share,
        "per_share_gain": market - per_share,
    }


def link_status(
    session: Session, account: Account, connection: Connection
) -> tuple[dict[str, Any], str | None, str | None]:
    from purser.feed import health, service
    from purser.feed.inventory import login_action

    entry = evidence(session, account, service._latest_sync_after(session, connection.id))
    cause = entry.get("cause")
    if connection.status == "error":
        cause = "provider_failure"
    if cause is None and not entry.get("last_success_at"):
        cause = "unverified"
    recovery = None
    if cause == "provider_failure":
        for problem in health.login_problems(session):
            if (
                problem["connection_id"] == connection.id
                and problem.get("account_id") is None
                and problem["conn_id"] in (entry.get("login"), health.ACCESS_CODE)
            ):
                recovery = problem["action"]
                break
        if recovery is None:
            recovery = (
                login_action(connection.provider, health.ACCESS_CODE)
                if connection.provider == "plaid" and connection.status == "warning"
                else "retry"
            )
    elif cause is not None:
        recovery = "relink"
    return entry, cause, recovery


def eligible_accounts(
    session: Session, account: Account, *, show_mask: bool
) -> list[dict[str, Any]]:
    from purser.feed import service

    occupied = {
        (connection_id, external_id)
        for connection_id, external_id in session.execute(
            select(Account.connection_id, Account.external_id).where(
                Account.connection_id.is_not(None),
                Account.id != account.id,
            )
        )
    }
    result = []
    for connection in session.scalars(
        select(Connection)
        .where(Connection.status != "disabled")
        .order_by(Connection.created_at, Connection.id)
    ):
        raw = service.latest_sync_fetch(session, connection.id)
        if raw is None:
            continue
        current = listing(envelope.load(raw), complete=False)
        ignored = service.ignored_external_ids(session, connection.id)
        for external_id, row in current.accounts.items():
            if (
                (connection.id, external_id) in occupied
                or external_id in ignored
                or row.get("currency", "USD") != account.currency
            ):
                continue
            institution = current.institution(row)
            result.append(
                {
                    "connection_id": connection.id,
                    "external_id": external_id,
                    "provider": connection.provider,
                    "institution": institution.name if institution else None,
                    "name": row.get("name"),
                    "mask": row.get(envelope.MASK) if show_mask else None,
                }
            )
    return result
