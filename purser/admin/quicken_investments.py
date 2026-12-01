"""The investment half of ``purser import-quicken`` (issues #811 and #841,
decision 170): what the command prints for the investment accounts of the
file, and the part of the starting request that asks for them.

The command runs one request for the whole file (``purser.admin.quicken``):
with ``investments`` in it, the investment accounts named in ``account_map``
get their holdings, closes and cash in the same transaction as the
registers, so every transfer between a register and an investment account is
written with both its sides. An operator command: no token, so creating an
account or choosing its holdings source needs no admin token here.
"""

from decimal import Decimal
from pathlib import Path
from typing import Any

import typer
from sqlalchemy import select

from purser import quicken_investments, quicken_reader
from purser.core import quicken_mac_investments as quicken


def add_to_starting_request(request: dict[str, Any], path: Path) -> int:
    """Complete a starting request of the register import with the
    investment half: every investment account with history goes into
    ``account_map`` (the brokerage account at its suggested path when Purser
    has one, else created there as a brokerage account), unless the request
    already names it, and ``investments`` lists every held security the file
    gives no usable ticker with an empty symbol to fill in. Returns the
    accounts added; a file without investment history changes nothing."""
    from purser.db import get_sessionmaker
    from purser.models import Account

    try:
        source = quicken_reader.read_investments(path)
    except quicken.QuickenFileError:
        return 0  # a store without investment tables: there is no investment half
    with get_sessionmaker()() as session:
        preview = quicken_investments.preview(session, source)
        existing = set(
            session.execute(
                select(Account.path).where(
                    Account.type == "brokerage", Account.is_virtual.is_(False)
                )
            ).scalars()
        )
    added = 0
    for account in preview["accounts"]:
        name = account["file_account"]
        if not (account["share_changes"] or account["cash_lines"]):
            continue
        if request["account_map"].get(name) is not None:
            continue
        at = account["suggested_path"]
        if at is not None and at in existing:
            request["account_map"][name] = at
        else:
            create: dict[str, Any] = {"name": name, "type": "brokerage"}
            if at is not None:
                create["path"] = at
            request["account_map"][name] = {"create": create}
        added += 1
    if added:
        request["investments"] = {
            "security_map": {
                security["security"]: ""
                for security in preview["securities"]
                if security["symbol"] is None
            },
            "account_options": {},
            "price_dates": "all",
        }
    return added


def _print_plans(accounts: list[dict[str, Any]]) -> None:
    for account in accounts:
        plan = account["plan"]
        closed = f", closed {account['closed_on']}" if account["closed"] else ""
        if plan is None:
            typer.echo(
                f"  {account['file_account']} ({account['quicken_type']}{closed}): not mapped; "
                f"{account['securities']} securities, {account['cash_lines']} cash lines"
            )
            continue
        target = plan["account"] or f"create {plan['will_create']['path']}"
        typer.echo(f"  {account['file_account']} ({account['quicken_type']}{closed}) -> {target}")
        if plan["refusal"]:
            typer.echo(f"    refused: {plan['refusal']}")
            continue
        cash = plan["cash"]
        typer.echo(
            f"    holdings: {plan['quantities_to_record']} share counts and "
            f"{plan['splits_to_record']} splits to record, {plan['already_recorded']} already "
            f"there, over {plan['positions']} positions"
        )
        typer.echo(
            f"    cash: {cash['rows_to_record']} rows to record ({cash['securities_days']} trade "
            f"days, {cash['income_rows']} income), {cash['already_recorded']} already there; "
            f"{cash['register_transfers']} transfers with registers "
            f"({cash['register_transfers_total']}) are the registers'"
        )
        if cash.get("register_planned"):
            planned = cash["register_planned"]
            typer.echo(
                f"    the registers add {planned['rows']} rows ({planned['total']}) here in the "
                "same run"
            )
        if cash["handover"]:
            typer.echo(f"    cash before the feed, taken out on the cutoff: {cash['handover']}")
        check = plan.get("cutoff_check")
        if check:
            suggested = next(c for c in check["choices"] if c["suggested"])
            typer.echo(
                f"    suggested cash cutoff {suggested['cutoff']} (first row Purser holds); "
                f"before the first feed row {check['first_feed_date']} the file has "
                f"{check['file_balance']}, the ledger {check['ledger_balance']}"
            )
            for choice in check["choices"]:
                if choice["requested"] and choice["held"]["rows"]:
                    typer.echo(
                        f"    {choice['held']['rows']} rows Purser held before the cutoff "
                        f"({choice['held']['total']}) stay as they are"
                    )
        if cash.get("carries"):
            carries = cash["carries"]
            typer.echo(
                f"    the file's cash on {carries['as_of']} ({carries['file_cash']}) carries into "
                f"every later balance, beside {carries['held_rows']} rows Purser holds after it"
            )
        if cash["changed_days"]:
            typer.echo(f"    trade days booked with another amount: {len(cash['changed_days'])}")
        for name in plan["needs_symbol"]:
            typer.echo(f"    needs a symbol in investments.security_map: {name}")
        for conflict in plan["conflicts"]:
            typer.echo(f"    left out: {conflict['security']}: {conflict['detail']}")
        for count in plan.get("later_counts") or []:
            typer.echo(
                f"    {count['symbol']}: the file's last count {count['file_quantity']} "
                f"({count['file_on']}) is followed by Purser's {count['purser_quantity']} from "
                f"{count['purser_on']}"
            )
        closing = plan.get("closing")
        if closing:
            if closing["closes"]:
                typer.echo(f"    with close_closed: closes on {closing['closed_on']}")
            else:
                typer.echo(
                    f"    with close_closed: stays open ({closing['reason']}: {closing['detail']})"
                )


def _print_reconciliation(report: dict[str, Any]) -> None:
    for account in report["accounts"]:
        last = account["balances"][-1]
        name = " + ".join(account["file_accounts"])
        cash = "cash agrees" if account["cash_reproduced"] else "cash differs"
        if Decimal(last["booked_by_overrides"]) != 0:
            cash += (
                f" ({last['booked_by_overrides']} of it booked by category overrides with no "
                "row in the file's account)"
            )
        typer.echo(
            f"  {name}: file {last['file_total']} (securities {last['file_value']}, cash "
            f"{last['file_cash']}), Purser {last['purser_total']}; {cash}"
        )
    worth = report["net_worth"][-1]
    typer.echo(
        f"  net worth: file {worth['file_net_worth']}, Purser {worth['purser_net_worth']} "
        f"(difference {worth['difference']})"
    )
    if report.get("left_out_file_accounts"):
        typer.echo(
            f"    without the accounts left out ({', '.join(report['left_out_file_accounts'])}): "
            f"file {worth['file_net_worth_without_left_out']} "
            f"(difference {worth['difference_without_left_out']})"
        )


def print_half(result: dict[str, Any], *, apply: bool) -> None:
    """The investment half of a preview or a result, as the command prints
    it after the registers."""
    typer.echo("Investment accounts:")
    for warning in result["warnings"]:
        typer.echo(f"  warning: {warning['message']}")
    _print_plans(result["accounts"])
    for revalued in result.get("revalued_holdings") or []:
        typer.echo(
            f"  {revalued['account']} {revalued['symbol']} (feed, no price of its own): valued "
            f"{revalued['value_after'] or 'nothing'} from the file's closes, was "
            f"{revalued['value_before'] or 'nothing'} (change {revalued['change']})"
        )
    for override in result.get("category_overrides") or []:
        typer.echo(
            f"  category_overrides[{override['index']}] -> {override['category']}: "
            f"{override['rows']} investment cash rows ({override['amount']}), "
            f"{override['paired']} paired with a register transfer, {override['unpaired']} "
            "unpaired"
        )
    if not apply:
        for split in result["downloaded_splits"]:
            typer.echo(
                f"  downloaded split with none entered: {split['security']} {split['ratio']} on "
                f"{split['on']} in {split['file_account']}"
            )
        typer.echo("  (Purser's side of the comparison below is the ledger before this import)")
        _print_reconciliation(result["reconciliation"])
        return
    typer.echo(
        f"  recorded {result['quantities_recorded']} share counts, {result['splits_recorded']} "
        f"splits, {result['closes_recorded']} closes and {result['cash_rows_recorded']} cash "
        f"rows; created {result['positions_created']} positions"
    )
    _print_reconciliation(result["reconciliation"])
    for closed in result["closed"]:
        typer.echo(
            f"  closed {' + '.join(closed['file_accounts'])} ({closed['account']}) on "
            f"{closed['closed_on']}"
        )
    for left in result["left_open"]:
        typer.echo(
            f"  left open {' + '.join(left['file_accounts'])} ({left['account']}): "
            f"{left['reason']}: {left['detail']}"
        )
