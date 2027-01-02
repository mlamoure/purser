"""Lot, capture and award tools (issue #393, DESIGN sections 8/10, decision
107). Registered on import.

Reads are read scope and paged to the response budget (guardrail 6): a
position's lots with its lot summary (``list_lots``), awards with the
unvested total and next vest (``list_awards``), and realized gains by term
(``realized_gains``) — aggregates, never row dumps an agent must add up.

Writes are write scope and go through the REST paths' services:
``upsert_lots`` / ``upsert_awards`` are the bulk captures (dry run by
default; commit with the preview's ``plan_hash`` as ``expect_hash``),
``record_vest``, ``record_transfer_out``, ``void_lot``,
``correct_lot_basis`` and ``update_award_vest`` the single changes.

The broker's lot and grant references are account identifiers: always
withheld unless the call includes ``external_ids``; they are still accepted
as INPUT wherever a lot or award is named. Plan labels are narrative
(withheld when the call passes withhold=["description"]); per-lot basis,
proceeds and gains are single amounts (withheld with withhold=["amount"]).
"""

import json
import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from mcp.types import CallToolResult
from sqlalchemy.orm import Session

from purser import clock
from purser.mcp import presentation
from purser.mcp._registry import _principal, _run, _token_row, audited_tool
from purser.mcp.tools_holdings import _allocation_items, _cents, _decimal, _plain
from purser.mcp.toolschemas import (
    AwardUpdateResult,
    CaptureAwardInput,
    CapturePositionInput,
    CaptureResult,
    ClosedLotVoidResult,
    ListAwardsResult,
    ListLotsResult,
    LotAllocationInput,
    LotChangeResult,
    RealizedGainsResult,
    RecordVestResult,
    TransferOutResult,
    VestStatusResult,
)
from purser.privacy import NOTHING, Emits

_BUDGET = 1900  # characters of structuredContent JSON (< 500 tokens)
_FIRST = 5  # changes / conflicts itemized in a capture answer


def _date(raw: str, field: str) -> date_type:
    try:
        return date_type.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{field} must be YYYY-MM-DD, got {raw!r}") from exc


def _instant(raw: str) -> datetime:
    """captured_at is required: it is part of the request a commit must
    repeat exactly (a default of "now" would make every call a new one)."""
    try:
        value = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"captured_at must be an ISO instant, got {raw!r}") from exc
    if value.tzinfo is None:
        raise ValueError("captured_at needs a time zone (e.g. 2026-11-15T14:00:00Z)")
    return value


def _required(raw: str | None, field: str) -> Decimal:
    value = _decimal(raw, field)
    if value is None:
        raise ValueError(f"{field} is required")
    return value


def _fits(payload: dict[str, Any]) -> bool:
    return len(json.dumps(payload)) <= _BUDGET


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------


@audited_tool(
    kind="read",
    entity="lot",
    scope="read",
    emits=Emits(
        external_ids=("lots[].external_ref",),
        description=("lots[].plan",),
        # A lot's basis is a single amount: its per-share figure times its
        # remaining shares gives it away, so both go together.
        amount=("lots[].remaining_basis", "lots[].basis_per_share"),
    ),
)
async def list_lots(
    account: str,
    symbol: str,
    status: str = "open",
    cursor: str | None = None,
) -> Annotated[CallToolResult, ListLotsResult]:
    """A position's tax lots, on an account whose holdings are entered in
    Purser (read scope), oldest first, a page at a time, with its lot
    summary: shares held, shares in lots, unallocated shares (outside every
    lot), shares whose lot has no basis,
    and cost_basis — the lots' basis, null unless every share has one (never
    an average). capture says when the broker's lots were last captured
    (as_of, captured_at, completeness): capture freshness, distinct from
    price_as_of, the quote's date. Each lot: lot_id (to name it in
    record_sale, record_transfer_out or void_lot), acquired_on, acquisition,
    status, remaining, basis_per_share (null: unknown), and term_if_sold_today
    (long only after the one-year anniversary); linked_by is the buy event
    that records a captured lot's purchase (record_buy with lot), absent
    while none does. plan is the lot's label; plan_source says who named it:
    person (set with correct_lot_basis plan=..., kept by later captures) or
    capture (it came with the lot). status is open (default), closed,
    voided, reversed or all. next_cursor pages."""

    def op(session: Session) -> CallToolResult:
        from purser import appsettings
        from purser import ledger as ledger_service
        from purser.core import lots as core_lots
        from purser.holdings import lots as lot_service
        from purser.holdings import service as holdings_service

        today = clock.ledger_today()
        acct = ledger_service.resolve_account(session, account)
        normalized = holdings_service.symbol_of(symbol)
        position = holdings_service.open_position(session, acct.id, normalized)
        if position is None:
            raise ValueError(f"{acct.path} has no open {normalized} position")
        page = lot_service.list_lots(
            session, position.id, status=status, limit=lot_service.MAX_PAGE, cursor=cursor
        )
        state = holdings_service.position_state(
            session, position, stale_days=appsettings.effective().price_stale_days
        )
        s = page.summary
        summary: dict[str, Any] = {
            "position_id": str(position.id),
            "symbol": position.symbol,
            "quantity": _plain(s.quantity),
            "tracks_lots": s.tracks_lots,
            "open_lots": s.open_lots,
            "lots_quantity": _plain(s.lots_quantity),
            "unallocated": _plain(s.unallocated),
            "over_count": _plain(s.over_count),
            "count_source": s.count_source,
            "basis_unknown_quantity": _plain(s.basis_unknown_quantity),
            "cost_basis": _cents(s.cost_basis),
            "capture": (
                {
                    "as_of": s.freshness.as_of.isoformat(),
                    "captured_at": s.freshness.captured_at,
                    "completeness": s.freshness.completeness,
                }
                if s.freshness
                else None
            ),
            "price_as_of": (state.price.price_date.isoformat() if state and state.price else None),
        }
        start = int(cursor) if cursor else 0
        lines: list[dict[str, Any]] = []
        payload: dict[str, Any] = {
            "summary": summary,
            "lots": lines,
            "total": page.total,
            "next_cursor": None,
        }
        for i, view in enumerate(page.lots):
            lot = view.lot
            line: dict[str, Any] = {
                "lot_id": str(lot.id),
                "acquired_on": lot.acquired_on.isoformat(),
                "acquisition": lot.acquisition,
                "status": view.status,
                "remaining": _plain(view.remaining),
                "basis_per_share": (
                    _plain(Decimal(lot.basis_per_share))
                    if lot.basis_per_share is not None
                    else None
                ),
                "term_if_sold_today": core_lots.term(lot.acquired_on, today),
                "plan": _short(lot.plan),
                "external_ref": _short(lot.external_ref),
                "remaining_basis": _cents(view.remaining_basis),
            }
            if lot.plan_set_by_person:
                line["plan_source"] = "person"
            elif lot.plan is not None:
                line["plan_source"] = "capture"
            if view.award_vest_id is not None:
                line["vest_linked"] = True
            if view.linked_by is not None:
                line["linked_by"] = str(view.linked_by.event_id)
            lines.append(line)
            if not _fits(payload) and len(lines) > 1:
                lines.pop()
                payload["next_cursor"] = str(start + i)
                break
        else:
            if page.next_cursor is not None:
                payload["next_cursor"] = str(start + len(page.lots))
        shown = len(lines)
        headline = (
            f"{acct.path} {position.symbol}: {summary['quantity']} shares, "
            f"{s.open_lots} open lot(s) holding {summary['lots_quantity']}"
            + (f", {summary['unallocated']} unallocated" if s.unallocated else "")
            + (
                f", {summary['basis_unknown_quantity']} in lots with no basis"
                if s.basis_unknown_quantity
                else ""
            )
            + "."
            + (
                f" Lots last captured as of {summary['capture']['as_of']}."
                if summary["capture"]
                else " No capture of this position's lots yet."
            )
            + (
                f" This page lists {shown} of {page.total}; call again with cursor "
                f"{payload['next_cursor']!r}."
                if payload["next_cursor"]
                else ""
            )
        )
        return presentation.three_tier(headline, payload)

    return await _run(op)


@audited_tool(
    kind="read",
    entity="award",
    scope="read",
    emits=Emits(external_ids=("awards[].grant_ref",), description=("awards[].plan",)),
)
async def list_awards(
    account: str,
    symbol: str | None = None,
    award: str | None = None,
    cursor: str | None = None,
) -> Annotated[CallToolResult, ListAwardsResult]:
    """Equity awards on a brokerage account (read scope), a page at a time:
    each award (award_id, granted, cancelled, vested, unvested,
    unvested_known, unscheduled — unvested units with no vest date yet — the
    next vest, due_unrecorded: scheduled vests on or before today not yet
    recorded with record_vest), and on the first page the unvested units per
    symbol, valued at the latest close — informational: unvested units are
    never in net worth, balances or holdings. Pass award (an award_id, or
    the grant reference) for that award's vest schedule (vest_id, date,
    units, status), paged the same way — the vest_id is what
    update_award_vest takes. unvested_known false means the broker gave no
    vested count and the schedule does not account for every unit: the
    figure is the scheduled units only, not the whole balance. plan is the
    award's name; plan_source says who named it: capture (the capture that
    recorded it) or person (renamed in Purser; later captures keep it).
    capture says when the broker's awards were last captured. next_cursor continues the
    same listing (same account, symbol and award)."""

    def op(session: Session) -> CallToolResult:
        from sqlalchemy import select

        from purser import ledger as ledger_service
        from purser.holdings import awards as award_service
        from purser.models import HoldingsCapture

        acct = ledger_service.resolve_account(session, account)
        views = award_service.award_views(session, acct, symbol=symbol)
        target = None
        if award is not None:
            target = award_service.resolve_award(session, award=award, account=account)
            views = [v for v in views if v.award.id == target.id]
        try:
            start = int(cursor) if cursor else 0
        except ValueError as exc:
            raise ValueError("cursor is the next_cursor of a previous call") from exc
        if start < 0:
            raise ValueError("cursor is the next_cursor of a previous call")
        cap = session.execute(
            select(HoldingsCapture)
            .where(HoldingsCapture.account_id == acct.id, HoldingsCapture.kind == "awards")
            .order_by(HoldingsCapture.as_of.desc(), HoldingsCapture.captured_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        unvested = award_service.unvested(session, acct) if start == 0 else []
        if target is not None or symbol is not None:
            wanted = {v.award.symbol for v in views}
            unvested = [u for u in unvested if u.symbol in wanted]
        lines: list[dict[str, Any]] = []
        payload: dict[str, Any] = {
            "unvested": [],
            "unvested_truncated": False,
            "awards": lines,
            "total": 0,
            "next_cursor": None,
            "capture": (
                {
                    "as_of": cap.as_of.isoformat(),
                    "captured_at": cap.captured_at.isoformat(),
                    "completeness": cap.completeness,
                }
                if cap
                else None
            ),
            "note": "Unvested units are not owned: never in net worth or holdings.",
        }

        def award_line(v: Any) -> dict[str, Any]:
            a = v.award
            return {
                "award_id": str(a.id),
                "symbol": a.symbol,
                "granted_on": a.granted_on.isoformat(),
                "granted": _plain(Decimal(a.granted_quantity)),
                "cancelled": _plain(Decimal(a.cancelled_quantity)),
                "vested": _plain(v.vested),
                "unvested": _plain(v.unvested),
                "unvested_known": v.unvested_known,
                "unscheduled": _plain(v.unscheduled) if v.unscheduled is not None else None,
                "next_vest_date": v.next_vest.vest_date.isoformat() if v.next_vest else None,
                "next_vest_units": _plain(Decimal(v.next_vest.quantity)) if v.next_vest else None,
                "due_unrecorded": v.due_unrecorded,
                "grant_ref": _short(a.grant_ref),
                "plan": _short(a.plan),
                **(
                    {"plan_source": "person" if a.plan_set_by_person else "capture"}
                    if a.plan_set_by_person or a.plan is not None
                    else {}
                ),
            }

        # The per-symbol summary first, as many symbols as fit half the
        # budget (largest first), so a page always has room for its items.
        for u in sorted(unvested, key=lambda u: (-u.units, u.symbol)):
            payload["unvested"].append(
                {
                    "symbol": u.symbol,
                    "units": _plain(u.units),
                    "value": _cents(u.value),
                    "price_as_of": u.price.price_date.isoformat() if u.price else None,
                    "next_vest_date": u.next_vest_date.isoformat() if u.next_vest_date else None,
                    "next_vest_units": (
                        _plain(u.next_vest_units) if u.next_vest_units is not None else None
                    ),
                    "unscheduled": _plain(u.unscheduled),
                    "complete": u.complete,
                }
            )
            if len(json.dumps(payload)) > _BUDGET // 2:
                payload["unvested"].pop()
                payload["unvested_truncated"] = True
                break

        if target is not None and views:
            # One award: its line, then its schedule, paged.
            lines.append(award_line(views[0]))
            schedule = views[0].vests
            vest_lines: list[dict[str, Any]] = []
            payload["vests"] = vest_lines
            payload["total"] = len(schedule)
            items: list[Any] = schedule
        else:
            payload["total"] = len(views)
            items = views
        for i, item in enumerate(items[start:]):
            if target is not None:
                payload["vests"].append(
                    {
                        "vest_id": str(item.id),
                        "vest_date": item.vest_date.isoformat(),
                        "ordinal": item.ordinal,
                        "quantity": _plain(Decimal(item.quantity)),
                        "status": item.status,
                        "lot_id": str(item.lot_id) if item.lot_id else None,
                    }
                )
                added = payload["vests"]
            else:
                lines.append(award_line(item))
                added = lines
            if not _fits(payload) and len(added) > 1:
                added.pop()
                payload["next_cursor"] = str(start + i)
                break

        units = [u for u in unvested]
        headline = f"{acct.path}: {len(views)} award(s)"
        if units:
            headline += "; " + ", ".join(
                f"{_plain(u.units)} {u.symbol} unvested"
                + (
                    f" (next {_plain(u.next_vest_units)} on {u.next_vest_date.isoformat()})"
                    if u.next_vest_date and u.next_vest_units is not None
                    else ""
                )
                for u in units[:3]
            )
            if len(units) > 3:
                headline += f" and {len(units) - 3} more symbol(s)"
        headline += ". Not owned until vested: never in net worth."
        unscheduled = sum((u.unscheduled for u in units), Decimal(0))
        if unscheduled:
            headline += f" {_plain(unscheduled)} unvested unit(s) have no vest date yet."
        if any(not u.complete for u in units):
            headline += (
                " Some awards' remaining units are unknown (no vested count from the broker): "
                "only their scheduled units are counted."
            )
        due = sum(v.due_unrecorded for v in views)
        if due:
            headline += f" {due} scheduled vest(s) are due and not recorded (record_vest)."
        if payload["next_cursor"]:
            what = "vests" if target is not None else "awards"
            shown = len(payload["vests"]) if target is not None else len(lines)
            headline += (
                f" This page lists {shown} of {payload['total']} {what} from #{start + 1}; call "
                f"again with cursor {payload['next_cursor']!r} for more."
            )
        return presentation.three_tier(headline, payload)

    return await _run(op)


def _short(text: str | None, limit: int = 60) -> str | None:
    """A label shortened for a budgeted answer (the full one is on REST)."""
    if text is None or len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


@audited_tool(kind="read", entity="lot", scope="read", emits=NOTHING)
async def realized_gains(
    account: str, year: int, symbol: str | None = None
) -> Annotated[CallToolResult, RealizedGainsResult]:
    """Realized gains of an account's lot dispositions in a calendar year
    (read scope), by term: short, or long (sold after the one-year
    anniversary). Totals sum only dispositions with both a basis and
    proceeds; shares lacking either are counted (unknown_basis_quantity,
    unknown_proceeds_quantity), never valued as 0, and shares sold from
    outside every lot are unallocated_quantity. Informational: Purser
    computes no tax."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import lots as lot_service

        r = lot_service.realized_gains(session, account_ref=account, year=year, symbol=symbol)

        def term(t: Any) -> dict[str, Any]:
            return {
                "disposals": t.disposals,
                "quantity": _plain(t.quantity),
                "proceeds": _cents(Decimal(t.proceeds)) or "0.00",
                "cost_basis": _cents(Decimal(t.cost_basis)) or "0.00",
                "realized_gain": _cents(Decimal(t.realized_gain)) or "0.00",
                "unknown_basis_quantity": _plain(t.unknown_basis_quantity),
                "unknown_proceeds_quantity": _plain(t.unknown_proceeds_quantity),
            }

        payload: dict[str, Any] = {
            "account": r.account.path,
            "year": year,
            "symbol": r.symbol,
            "short": term(r.by_term["short"]),
            "long": term(r.by_term["long"]),
            "unallocated_quantity": _plain(r.unallocated_quantity),
            "note": "Informational: Purser computes no tax.",
        }
        headline = (
            f"{r.account.path} {year}: short-term gain {payload['short']['realized_gain']} "
            f"over {payload['short']['disposals']} disposal(s), long-term "
            f"{payload['long']['realized_gain']} over {payload['long']['disposals']}."
        )
        unknown = (
            r.by_term["short"].unknown_basis_quantity + r.by_term["long"].unknown_basis_quantity
        )
        if unknown:
            headline += f" {_plain(unknown)} share(s) sold from lots with no basis are not in it."
        return presentation.three_tier(headline, payload)

    return await _run(op)


# tax_summary (#1346, decision 369): the no-section answer and each section
# list whole rows while the answer stays within TAX_SUMMARY_MAX_CHARS
# characters of JSON, at most TAX_SUMMARY_MAX_ROWS a list (DESIGN §10,
# #738); the rest are counted, with the offset the next page starts at.
TAX_SUMMARY_MAX_CHARS = 3000
TAX_SUMMARY_MAX_ROWS = 20
_TAX_NOTE = (
    "Purser reports gains and terms, not tax owed. The broker's 1099-B is the filing record."
)
_SALE_AMOUNTS = ("proceeds", "cost_basis", "realized_gain", "wash_sale_adjustment")
_HOLDING_AMOUNTS = (
    "market_value",
    "lots_cost_basis",
    "lots_value",
    "short_term_gain",
    "long_term_gain",
)
_LOT_AMOUNTS = ("cost_basis", "value", "gain")


def _money(value: Decimal | None) -> str | None:
    return _cents(Decimal(value)) if value is not None else None


def _lot_row(row: Any) -> dict[str, Any]:
    lot = row.lot
    return {
        "symbol": row.symbol,
        "account": row.account.path,
        "acquired_on": lot.acquired_on.isoformat(),
        "long_from": lot.long_from.isoformat(),
        "term": lot.term,
        "quantity": _plain(lot.quantity),
        "cost_basis": _money(lot.cost_basis),
        "value": _money(lot.value),
        "gain": _money(lot.gain),
    }


def _feed_rows(feed: Any) -> list[dict[str, Any]]:
    return [
        {
            "account": f.account.path,
            "lots_as_of": f.lots_as_of.isoformat() if f.lots_as_of else None,
        }
        for f in feed
    ]


def _gains(t: Any) -> dict[str, Any]:
    return {
        "gain": _cents(Decimal(t.short_term_gain + t.long_term_gain)),
        "short_term_gain": _cents(Decimal(t.short_term_gain)),
        "long_term_gain": _cents(Decimal(t.long_term_gain)),
        "lots": t.rows,
    }


def _fit(out: dict[str, Any], key: str, items: list[dict[str, Any]], offset: int = 0) -> None:
    from purser.mcp import fitting

    fitting.fit_items(
        out,
        out,
        key,
        items,
        offset,
        max_items=TAX_SUMMARY_MAX_ROWS,
        max_chars=TAX_SUMMARY_MAX_CHARS,
    )


@audited_tool(
    kind="read",
    entity="lot",
    scope="read",
    emits=Emits(
        amount=(
            *(f"turning_long[].{f}" for f in _LOT_AMOUNTS),
            *(f"rows[].{f}" for f in (*_SALE_AMOUNTS, *_HOLDING_AMOUNTS, *_LOT_AMOUNTS)),
        )
    ),
)
async def tax_summary(
    year: int | None = None,
    group: Literal["brokerage", "retirement", "other"] | None = None,
    account: str | None = None,
    section: Literal["sales", "unsold", "losses", "turning_long"] | None = None,
    offset: int = 0,
) -> CallToolResult:
    """The tax picture of the taxable investment accounts, computed by Purser (read
    scope): never add rows up yourself. Purser reports gains and terms, not tax
    owed, and detects no wash sale; the broker's 1099-B is the filing record.

    year is the calendar year of the sales and the dividends (default this
    year). Scope: every taxable investment account (default), an account group
    (group) or one account (UUID or path). Accounts that are not taxable are
    named in left_out.

    Without section: the totals by term (short: held a year or less; long only
    after the one-year anniversary): sold, not_sold, losses, income and
    turning_long (lots turning long-term within 90 days). For the lots
    themselves pass section: sales (one row per lot sold in the year), unsold
    (by holding), losses (the lots worth less than cost) or turning_long;
    *_next_offset is the offset of the next page.

    Before you call a figure complete, read what it leaves out: without_gain and
    excluded (lots with no cost or price, shares not in a lot; never counted as
    0), and feed_accounts: an account fed by its bank counts sales only once the
    broker's closed lots are imported (lots_as_of null: never).

    Details:

    years lists the years to choose from. Without section, the tiles. sold: the
    year's gain by term (unknown_term_gain: sales at the running average cost,
    with no term), sales, without_gain (lots sold with no proceeds or cost,
    never counted as 0) and without_term. not_sold and losses: today's lots'
    gain by term, all of them and those worth less than cost. income: dividends
    and interest, and uncategorized_rows (money that came in with no category,
    not added). excluded: what the lots' figures leave out (holdings with shares
    not in a lot or with lots beyond the account's count, holdings with no lots,
    lots with no cost or no price). The tiles list as many of turning_long and
    left_out as fit and count the rest (*_omitted): page every lot with
    section="turning_long", and read the accounts left out past the first few
    with list_accounts. feed_accounts: each taxable account whose holdings come
    from its bank feed, with lots_as_of, the day its lots were last imported
    from the broker (null: never).

    section="sales": the year's sales, one row per lot sold (by sale date), with
    totals by term. section="unsold": by holding (by value), each with its lots'
    basis, value and gain by term, and lots_without_gain. section="losses": the
    lots worth less than cost, by lot, largest loss first.
    section="turning_long": every lot turning long-term within 90 days, soonest
    first. Each list gives whole rows up to the answer's bound: *_omitted counts
    the rest."""

    def op(session: Session) -> CallToolResult:
        from purser import ledger
        from purser.investments import tax

        if offset < 0:
            raise ValueError("offset cannot be negative")
        account_id = ledger.resolve_account(session, account).id if account is not None else None
        scope = tax.scope(session, account_id=account_id, group=group)
        chosen = year if year is not None else clock.ledger_today().year
        out: dict[str, Any] = {"year": chosen}
        if section == "sales":
            found = tax.sales(session, scope, chosen)
            out["section"] = "sales"
            out["feed_accounts"] = _feed_rows(found.feed_accounts)
            out["totals"] = {
                term: {
                    "rows": t.rows,
                    "proceeds": _cents(Decimal(t.proceeds)),
                    "cost_basis": _cents(Decimal(t.cost_basis)),
                    "realized_gain": _cents(Decimal(t.realized_gain)),
                    "wash_sale_adjustment": _cents(Decimal(t.wash_sale_adjustment)),
                    "without_gain": t.without_gain,
                }
                for term, t in found.totals.items()
            }
            out["note"] = _TAX_NOTE
            rows = [
                {
                    "symbol": r.symbol,
                    "account": r.account.path,
                    "acquired_on": r.acquired_on.isoformat() if r.acquired_on else None,
                    "sold_on": r.disposed_on.isoformat(),
                    "quantity": _plain(r.quantity),
                    "term": r.term,
                    "proceeds": _money(r.proceeds),
                    "cost_basis": _money(r.cost_basis),
                    "cost_source": r.cost_source,
                    "realized_gain": _money(r.realized_gain),
                    **(
                        {"wash_sale_adjustment": _money(r.wash_sale_adjustment)}
                        if r.wash_sale_adjustment
                        else {}
                    ),
                }
                for r in found.rows
            ]
            _fit(out, "rows", rows, offset)
            headline = (
                f"{len(found.rows)} lot(s) sold in {chosen}: short-term gain "
                f"{out['totals']['short']['realized_gain']}, long-term "
                f"{out['totals']['long']['realized_gain']}."
            )
            return presentation.three_tier(headline, out)
        if section in ("unsold", "losses", "turning_long"):
            unsold = tax.unsold(session, scope)
            out = {"as_of": unsold.today.isoformat(), "section": section}
            if section == "unsold":
                counted = [lot for h in unsold.holdings for lot in h.lots]
                out["totals"] = _gains(tax.unsold_totals(counted))
                items = [
                    {
                        "symbol": h.symbol,
                        "account": h.account.path,
                        "quantity": _plain(h.quantity) if h.quantity is not None else None,
                        "market_value": _money(h.market_value),
                        "lots": len(h.lots),
                        "lots_cost_basis": _money(h.lots_cost_basis),
                        "lots_value": _money(h.lots_value),
                        "short_term_gain": _money(h.short_term_gain),
                        "long_term_gain": _money(h.long_term_gain),
                        "not_in_lot": _plain(h.not_in_lot),
                        "lots_without_gain": h.lots_without_gain,
                        **({"over_count": _plain(h.over_count)} if h.over_count else {}),
                    }
                    for h in unsold.holdings
                ]
            elif section == "losses":
                losses = unsold.losses()
                out["totals"] = _gains(tax.unsold_totals(row.lot for row in losses))
                items = [_lot_row(row) for row in losses]
            else:
                soon = unsold.turning_long()
                out["totals"] = _gains(tax.unsold_totals(row.lot for row in soon))
                items = [_lot_row(row) for row in soon]
            out["note"] = _TAX_NOTE
            _fit(out, "rows", items, offset)
            headline = (
                f"Not sold yet ({section}): short-term {out['totals']['short_term_gain']}, "
                f"long-term {out['totals']['long_term_gain']} over {out['totals']['lots']} lot(s)."
            )
            return presentation.three_tier(headline, out)
        found_summary = tax.summary(session, scope, chosen)
        t = found_summary.sold.totals
        ex = found_summary.excluded
        out.update(
            years=found_summary.years,
            accounts=len(scope.covered),
            sold={
                "gain": _cents(Decimal(t["short"].realized_gain + t["long"].realized_gain)),
                "short_term_gain": _cents(Decimal(t["short"].realized_gain)),
                "long_term_gain": _cents(Decimal(t["long"].realized_gain)),
                "unknown_term_gain": _cents(Decimal(t["unknown"].realized_gain)),
                "sales": found_summary.sold.sales,
                "without_gain": sum(x.without_gain for x in t.values()),
                "without_term": t["unknown"].rows,
            },
            not_sold=_gains(found_summary.not_sold),
            income={
                "total": _cents(
                    Decimal(found_summary.income.dividends + found_summary.income.interest)
                ),
                "dividends": _cents(Decimal(found_summary.income.dividends)),
                "interest": _cents(Decimal(found_summary.income.interest)),
                "uncategorized_rows": found_summary.income.uncategorized_rows,
            },
            losses=_gains(found_summary.losses),
            excluded={
                "not_in_lot": len(ex.not_in_lot),
                "over_count": len(ex.over_count),
                "without_lots": ex.without_lots,
                "no_cost_lots": ex.no_cost_lots,
                "no_price_lots": ex.no_price_lots,
            },
            feed_accounts=_feed_rows(found_summary.sold.feed_accounts),
            note=_TAX_NOTE,
        )
        from purser.mcp import fitting

        left_out = [
            {"account": a.path, "name": a.name, "tax_treatment": a.tax_treatment}
            for a in found_summary.scope.left_out
        ]
        # The lots turning long-term take room first; the accounts left out
        # are fitted after them, their room held meanwhile.
        fitting.reserve(out, "left_out", left_out)
        _fit(out, "turning_long", [_lot_row(row) for row in found_summary.turning_long])
        _fit(out, "left_out", left_out)
        # The tiles take no offset: their lists show the first that fit and
        # count the rest (removing keys only shortens the answer).
        out.pop("turning_long_next_offset", None)
        out.pop("left_out_next_offset", None)
        headline = (
            f"Taxable accounts, {chosen}: sold short-term {out['sold']['short_term_gain']}, "
            f"long-term {out['sold']['long_term_gain']}; not sold yet short-term "
            f"{out['not_sold']['short_term_gain']}, long-term "
            f"{out['not_sold']['long_term_gain']}. Purser computes no tax."
        )
        return presentation.three_tier(headline, out)

    return await _run(op)


# sell_estimate (#1347, decision 371): the lot rows are fitted whole within
# SELL_ESTIMATE_MAX_CHARS characters of JSON, at most SELL_ESTIMATE_MAX_ROWS
# (DESIGN §10, #738); the totals always come whole.
SELL_ESTIMATE_MAX_CHARS = 3000
SELL_ESTIMATE_MAX_ROWS = 20
_ESTIMATE_NOTE = (
    "An estimate at the latest price: it records nothing. Purser estimates no tax; "
    "the broker's 1099-B is the filing record."
)
_FEED_METHOD = "The broker's own lot method decides which shares the real sale uses."


@audited_tool(
    kind="read",
    entity="lot",
    scope="read",
    emits=Emits(
        description=("lots[].plan",),
        amount=("lots[].cost_basis", "lots[].proceeds", "lots[].gain", "unallocated.proceeds"),
    ),
)
async def sell_estimate(
    account: str,
    symbol: str,
    quantity: str,
    method: Literal["fifo", "lifo", "hifo"] | None = None,
    lots: list[LotAllocationInput] | None = None,
    offset: int = 0,
) -> CallToolResult:
    """What selling quantity shares of symbol on account today would draw, computed
    by Purser at the latest close (read scope). It records nothing and estimates
    no tax; the broker's 1099-B is the filing record. To compare methods, call
    it again with another method; never add rows up yourself.

    method: fifo (oldest lots first), lifo or hifo (highest basis per share
    first). Or name the pieces: lots [{lot, quantity}], adding up to quantity,
    where lot is a lot_id from list_lots, the broker's lot reference or
    'unallocated' (shares outside every lot). With neither, the account's
    lot_method.

    The answer: proceeds (no fees) at price, and terms short and long (held a
    year or less; long only after the one-year anniversary), each the gain that
    is known: an unknown gain is null, never 0, and no_basis_lots counts lots
    with no basis. not_in_lot and beyond_lots are shares the estimate could not
    draw from a lot: tell the person. On an account whose holdings come from the
    feed (holdings_source "feed"), the broker's own lot method decides which
    shares the real sale uses. lots_next_offset is the offset for the next page
    of lots.

    Details:

    A method draws on lots only: when the holding has shares outside every lot
    (not_in_lot, lots_only true) the estimate says so, and a sale recorded in
    Purser names which shares it sells. When the lots hold fewer shares than
    asked, the estimate covers them (beyond_lots is the rest). Shares named
    'unallocated' carry proceeds but no basis, gain or term. from_tomorrow
    counts shares in lots captured today, which a sale can draw on from
    tomorrow.

    proceeds is the whole estimate's; each term covers the lot pieces whose gain
    is known (null with no close yet). The lots drawn come in draw order, with
    each lot's long_from. Lots are listed whole up to the answer's bound:
    lots_omitted counts the rest. Refusals name their code: no_lots, over_count
    (the lots hold more than the account), more_than_held, allocation, coverage,
    overdrawn, before_lot, hifo_unknown_basis."""

    def op(session: Session) -> CallToolResult:
        from purser import ledger
        from purser.holdings import service as holdings_service
        from purser.investments import tax
        from purser.ledger import LedgerError
        from purser.mcp import fitting

        if offset < 0:
            raise ValueError("offset cannot be negative")
        shares = _required(quantity, "quantity")
        found_account = ledger.resolve_account(session, account)
        position = holdings_service.open_position(
            session, found_account.id, holdings_service.symbol_of(symbol)
        )
        if position is None:
            raise LedgerError(f"no open {symbol} position on {account}")
        if lots and method is not None:
            raise LedgerError("allocation: give method or lots, not both")
        try:
            pairs = None
            if lots:
                chosen = holdings_service.resolve_allocation(
                    session, position.id, method=None, items=_allocation_items(lots)
                )
                pairs = list(chosen.lots) if chosen is not None else None
            found = tax.sell_estimate(session, position, quantity=shares, method=method, lots=pairs)
        except holdings_service.LotRuleError as exc:
            raise LedgerError(f"{exc.code}: {exc}") from exc
        except LedgerError as exc:
            # A lot reference that names no live lot of this position.
            raise LedgerError(f"allocation: {exc}") from exc

        def term(t: Any) -> dict[str, Any]:
            return {
                "quantity": _plain(t.quantity),
                "proceeds": _cents(Decimal(t.proceeds)),
                "cost_basis": _cents(Decimal(t.cost_basis)),
                "gain": _cents(Decimal(t.gain)),
            }

        out: dict[str, Any] = {
            "account": found.account.path,
            "symbol": found.position.symbol,
            "holdings_source": found.holdings_source,
            "as_of": found.as_of.isoformat(),
            "method": found.method,
            "quantity": _plain(found.quantity),
            "estimated": _plain(found.estimated),
            "beyond_lots": _plain(found.beyond_lots),
            "count": _plain(found.count),
            "lot_shares": _plain(found.lot_shares),
            "not_in_lot": _plain(found.not_in_lot),
            "from_tomorrow": _plain(found.from_tomorrow),
            "lots_only": found.lots_only,
            "price": _plain(found.price) if found.price is not None else None,
            "price_as_of": found.price_as_of.isoformat() if found.price_as_of else None,
            "reason": found.reason,
            "proceeds": _money(found.proceeds),
            "cost_basis": _money(found.cost_basis),
            "gain": _money(found.gain),
            "terms": (
                {"short": term(found.terms["short"]), "long": term(found.terms["long"])}
                if found.terms is not None
                else None
            ),
            "unallocated": (
                {
                    "quantity": _plain(found.unallocated.quantity),
                    "proceeds": _money(found.unallocated.proceeds),
                }
                if found.unallocated is not None
                else None
            ),
            "no_basis_lots": found.no_basis_lots,
            "note": _ESTIMATE_NOTE
            + (f" {_FEED_METHOD}" if found.holdings_source == "feed" else ""),
        }
        rows = [
            {
                "lot_id": str(p.lot_id),
                "acquired_on": p.acquired_on.isoformat(),
                "long_from": p.long_from.isoformat(),
                "plan": p.plan,
                "quantity": _plain(p.quantity),
                "lot_quantity_left": _plain(p.lot_quantity_left),
                "term": p.term,
                "cost_basis": _money(p.cost_basis),
                "proceeds": _money(p.proceeds),
                "gain": _money(p.gain),
            }
            for p in found.lots
        ]
        fitting.fit_items(
            out,
            out,
            "lots",
            rows,
            offset,
            max_items=SELL_ESTIMATE_MAX_ROWS,
            max_chars=SELL_ESTIMATE_MAX_CHARS,
        )
        how = "the lots named" if found.method == "specific" else f"{found.method} among its lots"
        headline = f"Selling {out['estimated']} {out['symbol']} on {out['account']} by {how}: "
        known = [p for p in found.lots if p.gain is not None]
        if found.terms is None:
            headline += "no close yet, so no proceeds or gain."
        elif known:
            headline += (
                f"proceeds {out['proceeds']} at {out['price']} ({out['price_as_of']}); "
                f"short-term gain {out['terms']['short']['gain']}, long-term gain "
                f"{out['terms']['long']['gain']}."
            )
        else:
            headline += (
                f"proceeds {out['proceeds']} at {out['price']} ({out['price_as_of']}); "
                "no gain is known."
            )
        if found.no_basis_lots:
            lots_word = "lot" if found.no_basis_lots == 1 else "lots"
            verb = "is" if found.no_basis_lots == 1 else "are"
            headline += f" {found.no_basis_lots} {lots_word} with no cost basis {verb} left out."
        if found.beyond_lots:
            headline += f" Only {out['lot_shares']} shares are in lots that can be drawn on."
        if found.lots_only:
            headline += f" {out['not_in_lot']} shares are not in a lot."
        headline += " An estimate: it records nothing and works out no tax."
        return presentation.three_tier(headline, out)

    return await _run(op)


# --------------------------------------------------------------------------
# Captures
# --------------------------------------------------------------------------


def _capture_answer(
    *,
    dry_run: bool,
    applied: bool,
    retry: bool,
    repeat_of: uuid.UUID | None,
    plan_hash: str,
    capture_id: uuid.UUID | None,
    changes: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    unchanged: int,
    stale: list[str],
    skipped: list[str],
    what: str,
) -> CallToolResult:
    counts: dict[str, int] = {}
    for c in changes:
        counts[c["kind"]] = counts.get(c["kind"], 0) + 1
    payload: dict[str, Any] = {
        "dry_run": dry_run,
        "applied": applied,
        "retry": retry,
        "repeat_of": str(repeat_of) if repeat_of else None,
        "plan_hash": plan_hash,
        "capture_id": str(capture_id) if capture_id else None,
        "counts": counts,
        "conflicts": len(conflicts),
        "first_changes": changes[:_FIRST],
        "first_conflicts": conflicts[:_FIRST],
        "unchanged": unchanged,
        "stale_symbols": stale,
        "skipped_symbols": skipped,
    }
    while not _fits(payload) and (payload["first_changes"] or payload["first_conflicts"]):
        key = "first_changes" if payload["first_changes"] else "first_conflicts"
        payload[key] = payload[key][:-1]
    summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "no changes"
    if retry:
        headline = (
            f"This exact {what} capture was already applied (capture {capture_id}); "
            "nothing written."
        )
    elif dry_run:
        headline = f"Dry run, nothing written: {summary}; {len(conflicts)} conflict(s)."
        if conflicts:
            headline += (
                " Conflicts are never applied: resolve them (record the sale or transfer out, "
                "void a wrong lot, forfeit a vest) and capture again, or commit with "
                "skip_conflicts to apply what has none."
            )
        headline += f" To apply: call again with dry_run=false and expect_hash={plan_hash!r}."
    else:
        headline = f"Applied {what} capture {capture_id}: {summary}."
        if repeat_of:
            headline += " Same holdings as the previous capture: freshness recorded only."
        if skipped:
            headline += f" Skipped for conflicts: {', '.join(skipped)}."
    if stale:
        headline += (
            f" Older than a capture already applied ({', '.join(stale)}): compared, not applied."
        )
    return presentation.three_tier(headline, payload)


def _capture_error(exc: Exception) -> Exception:
    from purser.holdings import awards as award_service
    from purser.holdings import captures
    from purser.ledger import LedgerError

    if isinstance(exc, captures.PreviewStale | award_service.AwardPreviewStale):
        return LedgerError(
            f"preview_stale: {exc} New plan_hash: {exc.preview.plan_hash} (dry-run again to "
            "review it)."
        )
    if isinstance(exc, captures.CaptureConflicts | award_service.AwardCaptureConflicts):
        return LedgerError(f"capture_conflicts: {exc}")
    return exc


@audited_tool(kind="write", entity="lot", scope="write", emits=NOTHING)
async def upsert_lots(
    account: str,
    as_of: str,
    completeness: str,
    positions: list[CapturePositionInput],
    captured_at: str,
    source_note: str | None = None,
    basis_policy: str = "keep",
    dry_run: bool = True,
    expect_hash: str | None = None,
    skip_conflicts: bool = False,
) -> Annotated[CallToolResult, CaptureResult]:
    """Record a broker's tax lots as of a day on a brokerage account (write scope;
    safe to repeat). dry_run=true is the default: it returns the plan and
    plan_hash and writes nothing. Commit with the same arguments, dry_run=false
    and expect_hash=plan_hash.

    positions: [{symbol, lots: [{acquired_on, quantity (shares REMAINING on
    as_of), external_ref (the broker's lot reference, when shown),
    basis_per_share and/or cost_basis (omit when unknown, never 0), acquisition
    (buy, rsu_vest, plan_purchase, espp_purchase, transfer_in, drip, gift,
    unknown), plan, ordinal}], closed?}]. Decimal strings; dates YYYY-MM-DD.
    completeness: complete only when each symbol's list is the broker's whole
    list, else partial (one page of several). captured_at: when you read the
    page (ISO instant with zone), the same value on the commit.

    A conflict is never applied. A lot with fewer shares than before needs its
    sale or transfer out recorded first, naming that lot (record_sale,
    record_transfer_out): never invent one; ask the person when the page does
    not show it. Nor void the lot or pass skip_conflicts=true to get past it:
    that applies only the symbols without conflicts.

    Details:

    The account's holdings may be entered in Purser or come from the feed.
    external_ref is the lot's identity; ordinal (1, 2, ... in a stable order)
    tells lots of one date and plan apart when they have no reference. A lot's
    basis is that of its remaining shares. A partial capture infers nothing from
    what is missing. source_note says where you read it (no personal data).

    A commit is refused with preview_stale if anything changed since the plan.
    Re-sending the exact same request is a no-op (retry); the same holdings read
    again later only record freshness. closed (per symbol, optional): the
    broker's closed lots from its realized gains report, [{acquired_on, sold_on,
    quantity, proceeds (omit when the shares left with no sale), cost_basis or
    basis_per_share, external_ref/plan/ordinal naming the lot, occurrence (1,
    2... for identical sales), term, wash_sale_adjustment}]. Each is recorded as
    a sale of the lot Purser held then, or as a closed lot of its own; never
    stale, never a share count or cash (the feed has those); send partial when
    only closed rows are listed. A sale already recorded is skipped; one
    recorded with other figures is closed_differs (void it with void_closed_lot,
    capture again); closed_exceeds_lot and basis_differs are conflicts, and so
    is ambiguous_identity (give the lot's ordinal or external_ref). Closed rows
    are taken on accounts whose holdings come from the feed; an account whose
    holdings are entered in Purser takes sales as record_sale events. When the
    open lot list you have is older than one already captured, send the closed
    rows on their own (an older open list is a stale conflict). New lots are
    adopted; a complete capture recounts the position up to the broker's total.
    On an account whose holdings come from the feed, the feed stays the share
    count: the capture never recounts, its lots must fit in the feed's count on
    as_of (else insufficient_unallocated: capture as of a day the feed's set
    includes them), and shares the feed holds beyond the lots are not in a lot.
    A row that matches no lot meets a purchase recorded earlier halfway: the one
    lot a buy opened on its acquired_on with no reference and no plan, holding
    exactly its quantity, takes the row's reference and plan instead of a second
    lot being adopted. A buy recorded after the capture links the captured lot
    (record_buy with lot). Always conflicts: a lot with fewer remaining shares,
    more shares, a lot missing from a complete list, a differing basis
    (basis_policy='replace' takes the broker's when nothing drew on the lot), an
    ambiguous identity, a partial capture whose new lots exceed the unallocated
    shares or would sit beside a lot a buy opened that day (possible_duplicate),
    or a capture older than one applied."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import captures

        principal = _principal()
        capture = captures.LotCaptureIn(
            account=account,
            as_of=_date(as_of, "as_of"),
            captured_at=_instant(captured_at),
            completeness=completeness,
            source_note=source_note,
            basis_policy=basis_policy,
            positions=tuple(
                captures.SymbolIn(
                    symbol=p["symbol"],
                    name=p.get("name"),
                    lots=tuple(
                        captures.LotIn(
                            acquired_on=_date(r["acquired_on"], "acquired_on"),
                            quantity=_required(r.get("quantity"), "quantity"),
                            external_ref=r.get("external_ref"),
                            plan=r.get("plan"),
                            ordinal=r.get("ordinal"),
                            basis_per_share=_decimal(r.get("basis_per_share"), "basis_per_share"),
                            cost_basis=_decimal(r.get("cost_basis"), "cost_basis"),
                            acquisition=r.get("acquisition") or "unknown",
                        )
                        for r in p["lots"]
                    ),
                    closed=tuple(
                        captures.ClosedIn(
                            acquired_on=_date(r["acquired_on"], "acquired_on"),
                            sold_on=_date(r["sold_on"], "sold_on"),
                            quantity=_required(r.get("quantity"), "quantity"),
                            proceeds=_decimal(r.get("proceeds"), "proceeds"),
                            cost_basis=_decimal(r.get("cost_basis"), "cost_basis"),
                            basis_per_share=_decimal(r.get("basis_per_share"), "basis_per_share"),
                            external_ref=r.get("external_ref"),
                            plan=r.get("plan"),
                            ordinal=r.get("ordinal"),
                            occurrence=r.get("occurrence"),
                            term=r.get("term"),
                            wash_sale_adjustment=_decimal(
                                r.get("wash_sale_adjustment"), "wash_sale_adjustment"
                            ),
                        )
                        for r in p.get("closed") or ()
                    ),
                )
                for p in positions
            ),
        )
        try:
            if dry_run:
                preview = captures.preview(session, capture)
                applied = None
            else:
                if not expect_hash:
                    raise ValueError("a commit needs expect_hash: the plan_hash of a dry run")
                applied = captures.commit(
                    session,
                    capture,
                    expect_hash=expect_hash,
                    skip_conflicts=skip_conflicts,
                    token=_token_row(session, principal),
                )
                preview = applied.preview
        except Exception as exc:
            raise _capture_error(exc) from exc
        changes = [
            {
                "kind": c.kind,
                "symbol": s.symbol,
                "row": c.row,
                "lot_id": str(c.lot_id) if c.lot_id else None,
                "quantity": _plain(c.quantity) if c.quantity is not None else None,
            }
            for s in preview.symbols
            for c in s.plan.changes
        ]
        conflicts = [
            {
                "kind": c.code,
                "symbol": s.symbol,
                "row": c.row,
                "lot_id": str(c.lot_id) if c.lot_id else None,
                "message": c.message,
            }
            for s in preview.symbols
            for c in s.plan.conflicts
        ]
        if dry_run:
            session.rollback()
        return _capture_answer(
            dry_run=dry_run,
            applied=applied is not None and not applied.retry,
            retry=(applied.retry if applied else preview.already_applied is not None),
            repeat_of=(applied.capture.repeat_of if applied else preview.repeat_of),
            plan_hash=preview.plan_hash,
            capture_id=(
                applied.capture.id
                if applied
                else (preview.already_applied.id if preview.already_applied else None)
            ),
            changes=changes,
            conflicts=conflicts,
            unchanged=sum(s.plan.unchanged for s in preview.symbols),
            stale=[s.symbol for s in preview.symbols if s.stale],
            skipped=list(applied.skipped_symbols) if applied else [],
            what="lot",
        )

    return await _run(op)


@audited_tool(kind="write", entity="award", scope="write", emits=NOTHING)
async def upsert_awards(
    account: str,
    as_of: str,
    completeness: str,
    awards: list[CaptureAwardInput],
    captured_at: str,
    source_note: str | None = None,
    dry_run: bool = True,
    expect_hash: str | None = None,
    skip_conflicts: bool = False,
) -> Annotated[CallToolResult, CaptureResult]:
    """Bulk, idempotent input of equity awards and their vest schedules
    (write scope): awards [{grant_ref (the broker's grant id: the award's
    identity), symbol, granted_on, granted_quantity, cancelled_quantity,
    vested_quantity (as the broker reports it), plan, schedule: [{vest_date,
    quantity, ordinal (only for two vests on one date)}] — the vests not
    yet delivered}]. Same contract as upsert_lots: dry_run=true by default,
    commit with expect_hash, exact retries are no-ops, conflicts are never
    applied. Awards never touch holdings or net worth: a vest becomes shares
    only through record_vest. More granted units (dividend units), a
    re-estimated scheduled quantity, new vests, more cancelled units and a
    new reported vested count are applied; fewer granted units, fewer
    cancelled units, or (complete) a scheduled
    future vest the broker no longer lists is a conflict — forfeit it with
    update_award_vest if it is gone. A scheduled vest on or before as_of
    that the broker no longer lists is counted as due: record it."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import awards as award_service

        principal = _principal()
        capture = award_service.AwardCaptureIn(
            account=account,
            as_of=_date(as_of, "as_of"),
            captured_at=_instant(captured_at),
            completeness=completeness,
            source_note=source_note,
            awards=tuple(
                award_service.AwardIn(
                    grant_ref=a["grant_ref"],
                    symbol=a["symbol"],
                    granted_on=_date(a["granted_on"], "granted_on"),
                    granted_quantity=_required(a.get("granted_quantity"), "granted_quantity"),
                    cancelled_quantity=_decimal(a.get("cancelled_quantity"), "cancelled_quantity"),
                    vested_quantity=_decimal(a.get("vested_quantity"), "vested_quantity"),
                    plan=a.get("plan"),
                    schedule=tuple(
                        award_service.VestIn(
                            _date(v["vest_date"], "vest_date"),
                            _required(v.get("quantity"), "quantity"),
                            v.get("ordinal"),
                        )
                        for v in a.get("schedule", [])
                    ),
                )
                for a in awards
            ),
        )
        try:
            if dry_run:
                preview = award_service.preview_awards(session, capture)
                applied = None
            else:
                if not expect_hash:
                    raise ValueError("a commit needs expect_hash: the plan_hash of a dry run")
                applied = award_service.commit_awards(
                    session,
                    capture,
                    expect_hash=expect_hash,
                    skip_conflicts=skip_conflicts,
                    token=_token_row(session, principal),
                )
                preview = applied.preview
        except Exception as exc:
            raise _capture_error(exc) from exc
        changes = [
            {
                "kind": c.kind,
                "row": c.award,
                "quantity": _plain(c.quantity) if c.quantity is not None else None,
                "before": _plain(c.before) if c.before is not None else None,
            }
            for c in preview.plan.changes
        ]
        conflicts = [
            {"kind": c.code, "row": c.award, "message": c.message} for c in preview.plan.conflicts
        ]
        if dry_run:
            session.rollback()
        return _capture_answer(
            dry_run=dry_run,
            applied=applied is not None and not applied.retry,
            retry=(applied.retry if applied else preview.already_applied is not None),
            repeat_of=(applied.capture.repeat_of if applied else preview.repeat_of),
            plan_hash=preview.plan_hash,
            capture_id=(
                applied.capture.id
                if applied
                else (preview.already_applied.id if preview.already_applied else None)
            ),
            changes=changes,
            conflicts=conflicts,
            unchanged=preview.plan.unchanged,
            stale=["awards"] if preview.stale else [],
            skipped=[],
            what="award",
        )

    return await _run(op)


# --------------------------------------------------------------------------
# Single writes
# --------------------------------------------------------------------------


@audited_tool(kind="write", entity="award", scope="write", emits=NOTHING)
async def record_vest(
    account: str,
    award: str,
    vest_date: str,
    gross_quantity: str,
    withheld_quantity: str,
    fmv: str | None = None,
    lot: str | None = None,
    lot_ref: str | None = None,
    ordinal: int | None = None,
    note: str | None = None,
    dry_run: bool = False,
) -> Annotated[CallToolResult, RecordVestResult]:
    """Record an award vest (write scope): award is the award_id or the broker's
    grant reference (list_awards), vest_date YYYY-MM-DD, gross_quantity the
    units that vested. withheld_quantity is REQUIRED: units withheld for tax,
    explicitly "0" only when known (net = gross - withheld). Never infer it from
    sold/withdrawn totals; leave the historical vest unrecorded until evidence
    is available. fmv is the fair market value per share at vest. withheld =
    gross records a vest that delivered no shares. dry_run=true writes nothing.

    When the broker's lot list was already captured (upsert_lots), the vest's
    lot is already there: pass lot (its lot_id or reference) to LINK it, or its
    shares count twice. On an account whose holdings come from the feed, capture
    the lot list first and pass lot; without it the vest (net shares above 0) is
    refused. Otherwise a vest event adds the net shares to the position and
    opens their lot (basis = fmv; lot_ref = the broker's lot reference, if
    shown).

    Recording the same vest again with the same figures is a no-op
    (already_recorded); with other figures it is refused: reverse the vest event
    (reverse_position_event) first.

    Details:

    A linked vest adds no shares; the lot must be acquired on vest_date with the
    net shares (fewer if some were sold before the capture) and fmv as its
    basis. Unlinked, a vest the captured list already shows is refused
    (coverage) when a complete capture dated later already counts its shares,
    and otherwise adds them again."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import awards as award_service

        principal = _principal()
        try:
            out = award_service.record_vest(
                session,
                award=award,
                account=account,
                vest_date=_date(vest_date, "vest_date"),
                ordinal=ordinal,
                gross_quantity=_required(gross_quantity, "gross_quantity"),
                withheld_quantity=_required(withheld_quantity, "withheld_quantity"),
                fmv=_decimal(fmv, "fmv"),
                lot=lot,
                lot_ref=lot_ref,
                note=note,
                token=_token_row(session, principal),
                dry_run=dry_run,
            )
        except award_service.VestConflict as exc:
            from purser.ledger import LedgerError

            raise LedgerError(f"vest_conflict: {exc}") from exc
        remaining = None
        if not dry_run:
            for u in award_service.unvested(session, _account(session, out.award)):
                if u.symbol == out.award.symbol:
                    remaining = _plain(u.units)
        payload = {
            "award_id": str(out.award.id),
            "vest_id": str(out.vest.id) if out.vest is not None else None,
            "lot_id": str(out.lot_id) if out.lot_id else None,
            "event_id": str(out.event_id) if out.event_id else None,
            "position_id": str(out.position_id) if out.position_id else None,
            "linked": out.linked,
            "already_recorded": out.already_recorded,
            "dry_run": out.dry_run,
            "gross": _plain(out.gross),
            "withheld_units": _plain(out.withheld),
            "net": _plain(out.net),
            "unvested_after": remaining,
        }
        if out.already_recorded:
            headline = "This vest is already recorded with these figures; nothing written."
        elif out.net == 0 and not out.dry_run:
            headline = (
                f"Recorded the {vest_date} vest of {out.award.symbol}: every unit was withheld, "
                "so no shares and no lot"
                + (f"; {remaining} units still unvested." if remaining else ".")
            )
        elif out.dry_run:
            headline = (
                "Dry run, nothing written: the vest would "
                + ("link the existing lot" if out.linked else f"add {_plain(out.net)} shares")
                + "."
            )
        else:
            headline = (
                f"Recorded the {vest_date} vest of {out.award.symbol}: "
                + (
                    "linked the existing lot (no shares added)"
                    if out.linked
                    else f"{_plain(out.net)} net shares in a new lot"
                )
                + (f"; {remaining} units still unvested." if remaining else ".")
            )
        return presentation.three_tier(headline, payload)

    return await _run(op)


def _account(session: Session, award: Any) -> Any:
    from purser import ledger as ledger_service

    return ledger_service.get_account(session, award.account_id)


@audited_tool(kind="write", entity="position", scope="write", emits=NOTHING)
async def record_transfer_out(
    account: str,
    symbol: str,
    quantity: str,
    occurred_on: str,
    lots: list[LotAllocationInput] | None = None,
    lot_method: str | None = None,
    note: str | None = None,
) -> Annotated[CallToolResult, TransferOutResult]:
    """Record shares that left a position entered in Purser with no price and no
    cash (write scope): a transfer to another broker, or a decrease the
    broker shows that is not a sale you can price. Never use it for a sale
    (record_sale). On a position that tracks lots, name the lots: lots
    [{lot, quantity}] (lot_id, the broker's reference, or 'unallocated') or
    lot_method fifo/lifo/hifo. Undo with reverse_position_event."""

    def op(session: Session) -> CallToolResult:
        from purser import ledger as ledger_service
        from purser.holdings import service as svc

        principal = _principal()
        acct = ledger_service.resolve_account(session, account)
        position = svc.open_position(session, acct.id, svc.symbol_of(symbol))
        if position is None:
            raise ValueError(f"{acct.path} has no open {symbol} position")
        allocation = svc.resolve_allocation(
            session, position.id, method=lot_method, items=_allocation_items(lots)
        )
        written = svc._record_event(
            session,
            position_id=position.id,
            kind="transfer_out",
            occurred_on=_date(occurred_on, "occurred_on"),
            quantity=_required(quantity, "quantity"),
            note=note,
            token=_token_row(session, principal),
            allocation=allocation,
        )
        held = svc.quantity_on(session, position, clock.ledger_today())
        payload = {
            "position_id": str(position.id),
            "symbol": position.symbol,
            "event_id": str(written.event.id),
            "quantity_after": _plain(held),
            "lots": len([d for d in written.dispositions if d.lot_id is not None]),
        }
        return presentation.three_tier(
            f"Recorded {quantity} {position.symbol} leaving {acct.path} on {occurred_on} (no "
            f"cash); {_plain(held)} shares held today.",
            payload,
        )

    return await _run(op)


def _lot_answer(session: Session, lot_id: uuid.UUID, verb: str) -> CallToolResult:
    from purser.holdings import lots as lot_service

    detail = lot_service.lot_detail(session, lot_id)
    lot = detail.view.lot
    payload = {
        "lot_id": str(lot.id),
        "position_id": str(lot.position_id),
        "status": detail.view.status,
        "remaining": _plain(detail.view.remaining),
        "basis_per_share": (
            _plain(Decimal(lot.basis_per_share)) if lot.basis_per_share is not None else None
        ),
        "cost_basis_known": lot.cost_basis is not None,
    }
    return presentation.three_tier(f"Lot {lot.id} {verb}.", payload)


@audited_tool(kind="write", entity="lot", scope="write", emits=NOTHING)
async def void_lot(
    lot_id: str, note: str | None = None
) -> Annotated[CallToolResult, LotChangeResult]:
    """Void a lot that a capture adopted wrongly (write scope): it stops
    counting and stays as read-only history. Refused while a sale or
    transfer out draws on it (reverse those first with
    reverse_position_event, then record them again against the right
    lots), while an award vest is linked to it, and for a lot opened by an
    event (reverse that event instead). Then capture again (a new
    captured_at: the exact same request is a no-op) to record the right
    lot."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import lots as lot_service

        principal = _principal()
        target = uuid.UUID(lot_id)
        lot_service.void_lot(
            session, lot_id=target, note=note, token=_token_row(session, principal)
        )
        return _lot_answer(session, target, "voided")

    return await _run(op)


@audited_tool(kind="write", entity="lot", scope="write", emits=NOTHING)
async def void_closed_lot(
    disposition_id: str, note: str | None = None
) -> Annotated[CallToolResult, ClosedLotVoidResult]:
    """Void a closed lot a capture recorded wrongly (write scope): it counts
    for nothing from now on and stays as read-only history, and the lot it
    drew on has its shares back. Capture the closed lot again (a new
    captured_at) to record it right. A sale recorded as an event is undone
    with reverse_position_event instead."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import lots as lot_service

        principal = _principal()
        row = lot_service.void_closed(
            session,
            disposition_id=uuid.UUID(disposition_id),
            note=note,
            token=_token_row(session, principal),
        )
        payload = {
            "disposition_id": str(row.id),
            "position_id": str(row.position_id),
            "lot_id": str(row.lot_id) if row.lot_id else None,
            "sold_on": row.disposed_on.isoformat(),
            "quantity": _plain(Decimal(row.quantity)),
            "voided": True,
        }
        return presentation.three_tier(f"Closed lot {row.id} voided.", payload)

    return await _run(op)


@audited_tool(kind="write", entity="lot", scope="write", emits=NOTHING)
async def correct_lot_basis(
    lot_id: str,
    basis_per_share: str | None = None,
    cost_basis: str | None = None,
    note: str | None = None,
    plan: str | None = None,
) -> Annotated[CallToolResult, LotChangeResult]:
    """Set or correct a lot's basis (write scope): per share, total for the
    lot's quantity, or both agreeing; neither sets it back to unknown.
    Refused while a disposition drew on the lot (its basis came from it):
    reverse those, correct, record them again.
    This tool also sets a lot's NAME: plan is the lot's plan label, what the
    person calls it ("" clears it). Send plan alone to rename a lot: the
    basis stays as it is, and a rename is not refused when dispositions drew
    on the lot. The name is the person's, so later captures keep it, and the
    broker's next capture still matches the lot. To rename an award, use
    update_award."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import lots as lot_service

        principal = _principal()
        target = uuid.UUID(lot_id)
        token = _token_row(session, principal)
        if plan is not None:
            lot_service.name_lot(session, lot_id=target, plan=plan, note=note, token=token)
        if plan is None or basis_per_share is not None or cost_basis is not None:
            lot_service.correct_basis(
                session,
                lot_id=target,
                basis_per_share=_decimal(basis_per_share, "basis_per_share"),
                cost_basis=_decimal(cost_basis, "cost_basis"),
                note=note,
                token=token,
            )
            return _lot_answer(session, target, "basis corrected")
        return _lot_answer(session, target, "named")

    return await _run(op)


@audited_tool(kind="write", entity="award", scope="write", emits=NOTHING)
async def update_award(
    award: str,
    plan: str | None = None,
    note: str | None = None,
    account: str | None = None,
) -> Annotated[CallToolResult, AwardUpdateResult]:
    """Rename an award or set its note (write scope). plan is the award's
    name, the title of its Vesting card ("" clears it): the name is the
    person's, so later captures keep it (plan_source person). Rename only
    when the person asks. award is an award_id from list_awards, or its
    grant reference with account. note="" clears the note. The answer says
    whether the award has a name (named) and who gave it (plan_source)."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import awards as award_service

        if plan is None and note is None:
            raise ValueError("nothing to change: pass plan or note")
        principal = _principal()
        target = award_service.resolve_award(session, award=award, account=account)
        updated = award_service.update_award(
            session,
            award_id=target.id,
            note=note,
            plan=plan,
            plan_set=plan is not None,
            token=_token_row(session, principal),
        )
        source = (
            "person"
            if updated.plan_set_by_person
            else ("capture" if updated.plan is not None else None)
        )
        payload = {
            "award_id": str(updated.id),
            "symbol": updated.symbol,
            # The name itself is what the caller sent: not repeated.
            "named": updated.plan is not None,
            "plan_source": source,
        }
        return presentation.three_tier(f"Award {updated.id} ({updated.symbol}) updated.", payload)

    return await _run(op)


@audited_tool(kind="write", entity="award", scope="write", emits=NOTHING)
async def update_award_vest(
    vest_id: str, status: str, note: str | None = None
) -> Annotated[CallToolResult, VestStatusResult]:
    """Forfeit a scheduled vest (status 'forfeited'), reinstate a forfeited
    one, or set a vest that was LINKED to an existing lot back to
    'scheduled' (write scope). A vest recorded as an event goes back by
    reversing that event (reverse_position_event). vest_id comes from
    list_awards(award=...)."""

    def op(session: Session) -> CallToolResult:
        from purser.holdings import awards as award_service

        principal = _principal()
        vest = award_service.update_vest(
            session,
            vest_id=uuid.UUID(vest_id),
            status=status,
            note=note,
            token=_token_row(session, principal),
        )
        payload = {"vest_id": str(vest.id), "award_id": str(vest.award_id), "status": vest.status}
        return presentation.three_tier(
            f"Vest {vest.id} on {vest.vest_date.isoformat()} is now {vest.status}.", payload
        )

    return await _run(op)
