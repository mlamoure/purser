"""``purser import-quicken`` (issue #810, decision 168): import a Quicken for
Mac data file read from this machine's disk, for a file too large or too
private to send through a browser or a proxy.

The same service the REST routes call (``purser.quicken_import``): a dry run
by default, which writes nothing and prints what the commit would do, and
``--apply`` to commit. The options are the REST request as a JSON file;
``--write-request`` writes a starting one from the file, for a person or an
agent to edit: every account mapped to the Purser account its suggested path
or name already finds, or set to be created.

An operator command: whoever can run it has the database and the encryption
key already, so it asks for no token, and its audit rows carry no actor.
"""

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import typer
from pydantic import ValidationError
from sqlalchemy.exc import DataError

from purser import networth, quicken_import, quicken_investments, quicken_reader
from purser.core import quicken_mac
from purser.ledger import LedgerError


def _fail(message: str, code: int = 1) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code)


def _load_request(path: Path | None) -> Any:
    from purser.api.quicken import QuickenImportRequest

    if path is None:
        return QuickenImportRequest()
    try:
        return QuickenImportRequest.model_validate_json(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _fail(f"{path} cannot be read: {exc.strerror}") from None
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_url=False, include_input=False)
        )
        raise _fail(f"{path} is not a valid request: {problems}") from None


def starting_request(preview: dict[str, Any]) -> dict[str, Any]:
    """A request for every file account with register history: mapped to the
    Purser account its suggested path or its name already finds (#852), else
    created at the suggested type and path. Investment accounts are left out,
    as the import leaves their activity out; an account the given request
    already maps keeps its target. An account closed in the file whose
    uncleared rows would land expected gets its own rule posting them
    (#850): nobody will clear them now, and expected rows keep it open.

    A match the preview flags for ``review`` (#895: one of the two closed,
    the other open) is not written: the account is set to be created at its
    suggested path, as when nothing matched, or left out (null) when that
    path is the matched account's own. Each such account gets a note in
    ``review`` saying what was written and how to map it instead."""
    account_map: dict[str, Any] = {}
    account_options: dict[str, Any] = {}
    review: list[str] = []
    for account in preview["accounts"]:
        if account["closed"] and account["counts"]["uncleared"] and account["last_date"]:
            last = date.fromisoformat(account["last_date"])
            if account["closed_on"]:
                last = max(last, date.fromisoformat(account["closed_on"]))
            account_options[account["name"]] = {
                "uncleared": {"before": (last + timedelta(days=1)).isoformat(), "action": "post"}
            }
        if account["skipped"]:
            account_map[account["name"]] = None
        elif account["mapped"] is not None:
            account_map[account["name"]] = account["mapped"]["path"]
        elif account["will_create"] is not None:
            account_map[account["name"]] = {"create": account["will_create"]}
        elif account["investment"] or account["transactions"] == 0:
            continue
        elif (existing := account.get("existing_account")) is not None and not existing.get(
            "review"
        ):
            account_map[account["name"]] = existing["path"]
        elif existing is not None:
            creatable = existing["match"] == "name" and account["suggested_type"] is not None
            if creatable:
                account_map[account["name"]] = {
                    "create": {
                        "name": account["name"],
                        "type": account["suggested_type"],
                        "path": account["suggested_path"],
                    }
                }
            else:
                account_map[account["name"]] = None
            written = (
                f"set to be created at {account['suggested_path']}"
                if creatable
                else "left out (null)"
            )
            review.append(
                f"{account['name']}: {existing['review']}. Written {written}; map it to "
                f'"{existing["path"]}" instead if they are one account.'
            )
        elif account["suggested_type"] is None:
            # A Quicken type Purser does not know: the person decides. Left
            # out until they do, so the request is valid as written.
            account_map[account["name"]] = None
        else:
            account_map[account["name"]] = {
                "create": {
                    "name": account["name"],
                    "type": account["suggested_type"],
                    "path": account["suggested_path"],
                }
            }
    request: dict[str, Any] = {
        "account_map": account_map,
        "category_map": {},
        "category_overrides": [],
        "balance_only_categories": [],
        "account_options": account_options,
        "uncleared_older_than": None,
        "close_closed": False,
    }
    if review:
        request["review"] = review
    return request


def _money(text: str) -> str:
    """A ledger amount (a four-decimal string) as a person reads it: cents,
    unless it holds more."""
    amount = Decimal(text)
    cents = amount.quantize(Decimal("0.01"))
    return str(cents) if cents == amount else text


def _print_file(file: dict[str, Any]) -> None:
    version = f" (data model {file['model_version']})" if file["model_version"] else ""
    typer.echo(
        f"Quicken for Mac data file{version}: {file['accounts']} accounts, "
        f"{file['transactions']} register rows, {file['reminders']} reminders, "
        f"{file['investment_transactions']} investment rows"
    )
    typer.echo(
        f"  transfers: {file['linked_transfers']} linked lines, "
        f"{file['unlinked_transfers']} that link nothing, "
        f"{file['transfer_categories']} categorized Transfer without a link"
    )
    typer.echo(
        f"  not read: {file['deleted_rows']} deleted rows, {file['deleted_lines']} deleted "
        f"lines, {file['unreadable_rows']} unreadable rows"
    )


def _print_warnings(warnings: list[dict[str, Any]]) -> None:
    for warning in warnings:
        typer.echo(f"  warning: {warning['message']}")


def _print_accounts(accounts: list[dict[str, Any]]) -> None:
    typer.echo("Accounts:")
    for account in accounts:
        counts = account["counts"]
        if account["skipped"]:
            target = "left out"
        elif account.get("found_created"):
            target = f"-> {account['found_created']} (created by an earlier run)"
        elif account["mapped"] is not None:
            target = f"-> {account['mapped']['path']}"
        elif account["will_create"] is not None:
            target = f"-> create {account['will_create']['path']}"
        elif account["investment"]:
            target = "left out (investment account)"
        else:
            target = "NOT MAPPED"
        closed = f", closed {account['closed_on'] or '(no date)'}" if account["closed"] else ""
        span = f"{account['first_date']}..{account['last_date']}" if account["first_date"] else "-"
        as_type = account["suggested_type"] or "UNKNOWN TYPE: choose one"
        typer.echo(
            f"  {account['name']} [{account['quicken_type']} as {as_type}"
            f"{closed}] {account['transactions']} rows, {span} {target}"
        )
        shown = {
            "would import": counts["would_import"],
            "transfer legs": counts["transfers"],
            "one-leg transfers": counts["one_leg_transfers"],
            "transfers completed": counts["completed_transfers"],
            "opening balances": counts["opening_balances"],
            "expected (uncleared)": counts["uncleared"],
            "old uncleared posted": counts["old_uncleared_posted"],
            "old uncleared left out": counts["skipped_old_uncleared"],
            "already imported": counts["skipped_dedup"],
            "other side left one-leg": counts["transfers_left_one_leg"],
            "after the cutoff": counts["skipped_cutoff"],
            "zero amount": counts["skipped_zero_amount"],
            "reminders": counts["skipped_scheduled"],
            "investment": counts["skipped_investment"],
            "left out": counts["skipped_unmapped"],
        }
        parts = [f"{label} {value}" for label, value in shown.items() if value]
        if parts:
            typer.echo(f"      {', '.join(parts)}")
        check = account.get("cutoff_check")
        if check:
            typer.echo(
                f"      feed from {check['first_feed_date']}: the file's balance the day before "
                f"{_money(check['file_balance'])}, the ledger's {_money(check['ledger_balance'])}"
            )
            for choice in check["choices"]:
                flags = (("suggested", choice["suggested"]), ("yours", choice["requested"]))
                marks = [label for label, on in flags if on]
                note = f" ({', '.join(marks)})" if marks else ""
                typer.echo(
                    f"        cutoff {choice['cutoff']}{note}: leaves out "
                    f"{choice['left_out']['rows']} row(s) {_money(choice['left_out']['total'])}"
                    f" before the feed, books {choice['overlap']['rows']} beside it"
                )


def _print_unmatched(result: dict[str, Any]) -> None:
    for entry in result.get("category_overrides") or []:
        parts = []
        if entry.get("left_out_by_amount"):
            parts.append(f"{entry['left_out_by_amount']} line(s) left out by its amount")
        if entry.get("left_out_by_dates"):
            parts.append(f"{entry['left_out_by_dates']} by its dates")
        if entry.get("paired_lines"):
            parts.append(
                f"{entry['paired_lines']} paired with the other side "
                f"(at most {entry['most_days_apart']} day(s) apart)"
            )
        if entry.get("unpaired_lines"):
            shown = ", ".join(entry["unpaired_dates"])
            more = "..." if entry["unpaired_lines"] > len(entry["unpaired_dates"]) else ""
            parts.append(
                f"{entry['unpaired_lines']} with no other side within {entry['within_days']} "
                f"day(s), booked on both sides alone: {shown}{more}"
            )
        if parts:
            typer.echo(f"  override {entry['index']} {entry['category']}: {'; '.join(parts)}")
    for entry in result.get("category_overrides_unmatched_detail") or []:
        typer.echo(f"  override {entry['index']} matches nothing: {entry['hint']}")


def _print_balance_only(result: dict[str, Any]) -> None:
    """What the request books as balance-only entries (#983), per account
    and year: neither spending nor income."""
    rows = result.get("balance_only") or []
    if rows:
        typer.echo(
            "Balance adjustments (to expenses.reconciliation_adjustments, never spending "
            "or income):"
        )
    for row in rows:
        held = row["already_imported"]
        earlier = (
            f"; {held['lines']} already imported under a category, "
            f"{_money(held['amount'])}, left as booked"
            if held["lines"]
            else ""
        )
        category = row["file_category"] if row["file_category"] is not None else "(none)"
        typer.echo(
            f"  {row['file_account']} {row['year']} {category}: {row['lines']} line(s), "
            f"{_money(row['amount'])}{earlier}"
        )
    for pair in result.get("balance_only_pairs") or []:
        out, into = pair["out"], pair["in"]
        typer.echo(
            f"  maybe a transfer: {out['file_account']} {out['date']} {_money(out['amount'])} "
            f"and {into['file_account']} {into['date']} {_money(into['amount'])}"
        )
    for name in result.get("balance_only_unused") or []:
        typer.echo(f"  balance_only_categories names {name!r}, which no line of the file carries")


def _print_reconciliation(report: list[dict[str, Any]]) -> None:
    if not report:
        return
    typer.echo("Reconciliation (the file's balance, then the ledger's):")
    for entry in report:
        status = f" [{entry['status']}]" if entry["status"] else ""
        typer.echo(f"  {entry['file_account']}{status}")
        for point in entry["balances"]:
            label = _POINT_LABELS.get(point["kind"], "")
            line = f"      {point['as_of']}{label}  file {_money(point['file_balance'])}"
            if point["ledger_balance"] is not None:
                line += (
                    f"  ledger {_money(point['ledger_balance'])}"
                    f"  difference {_money(point['difference'])}"
                )
                if point["difference"] != point["unexplained"]:
                    line += (
                        f" (uncleared {_money(point['uncleared'])}, transfer dates "
                        f"{_money(point['transfer_timing'])}, starting balance "
                        f"{_money(point['starting_balance'])}, unexplained "
                        f"{_money(point['unexplained'])})"
                    )
            typer.echo(line)


_POINT_LABELS = {
    "day_before_cutoff": " (day before the cutoff)",
    "day_before_feed": " (day before the feed)",
}


def run_import(
    path: Path,
    *,
    request_file: Path | None,
    write_request: Path | None,
    apply: bool,
    as_json: bool,
) -> None:
    from purser.admin.quicken_investments import add_to_starting_request, print_half
    from purser.api.quicken import TOO_LARGE, is_too_large, service_request
    from purser.api.quicken_investment_models import investment_half
    from purser.db import get_sessionmaker

    if apply and request_file is None:
        raise _fail(
            "--apply needs --request FILE: the accounts to import into. Run without --apply "
            "and with --write-request FILE to get a starting one",
            code=2,
        )
    body = _load_request(request_file)
    try:
        source = quicken_reader.read_register(path)
    except quicken_mac.QuickenFileError as exc:
        raise _fail(str(exc)) from None
    options = service_request(body)
    with get_sessionmaker()() as session:
        try:
            if not apply:
                result = quicken_import.preview(session, source, **options)
            else:
                result = quicken_import.commit(
                    session,
                    source,
                    **options,
                    close_closed=body.close_closed,
                    # The investment half closes its accounts after both halves (#889).
                    closed_elsewhere=(
                        quicken_investments.investment_accounts(source, options["account_map"])
                        if body.investments is not None
                        else ()
                    ),
                    token=None,
                )
            # The investment half of the same request, in the same transaction.
            result["investments"] = investment_half(
                session,
                path,
                body,
                token=None,
                apply=apply,
                standalone=False,
                operator=True,
                register_source=source,
            )
            quicken_investments.merge_override_report(result, result["investments"])
            quicken_investments.merge_balance_only(result, result["investments"])
            if apply:
                session.commit()
        except LedgerError as exc:
            session.rollback()
            raise _fail(str(exc)) from None
        except (DataError, ArithmeticError) as exc:
            session.rollback()
            if not is_too_large(exc):
                raise
            raise _fail(TOO_LARGE) from None
    if apply:
        # Backdated history: re-materialize net worth now, as the API does
        # after its response.
        networth.consume_watermark()

    if not apply and write_request is not None:
        starting = starting_request(result)
        try:
            add_to_starting_request(starting, path)  # the investment accounts, if any
        except (DataError, ArithmeticError) as exc:
            if not is_too_large(exc):
                raise
            raise _fail(TOO_LARGE) from None
        write_request.write_text(
            json.dumps(starting, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    if as_json:
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        return
    if not apply:
        _print_file(result["file"])
        _print_warnings(result["warnings"])
        _print_accounts(result["accounts"])
        _print_unmatched(result)
        _print_balance_only(result)
        _print_reconciliation(result["reconciliation"])
        if result["investments"] is not None:
            print_half(result["investments"], apply=False)
        if write_request is not None:
            typer.echo(
                f"Wrote a starting request to {write_request}: edit it, then pass --request."
            )
            for note in starting.get("review", []):
                typer.echo(f"  review: {note}")
        typer.echo("Dry run: nothing was written. Re-run with --request FILE --apply to import.")
        return
    typer.echo(
        f"Imported {result['imported']} rows, {result['transfers_created']} transfers and "
        f"{result['opening_balances']} opening balances; {result['skipped']} were already "
        f"there. {result['uncleared']} uncleared rows landed expected."
    )
    if result["skipped_old_uncleared"] or result["old_uncleared_posted"]:
        typer.echo(
            f"  old uncleared rows: {result['old_uncleared_posted']} posted, "
            f"{result['skipped_old_uncleared']} left out"
        )
    _print_warnings(result["warnings"])
    for created in result["accounts_created"]:
        typer.echo(f"  created account {created}")
    for found in result.get("accounts_found") or []:
        typer.echo(f"  found account {found}, created by an earlier run")
    _print_unmatched(result)
    _print_balance_only(result)
    unpaired = result.get("transfers_unpaired") or {"count": 0, "rows": []}
    if unpaired["count"]:
        typer.echo(
            f"  {unpaired['count']} one-leg transfer row(s) the file links to an account were "
            "left unpaired (no opposite row there within 3 days):"
        )
        for row in unpaired["rows"]:
            found = (
                f"; nearest {row['candidate']['date']}: confirm_transfer "
                f"{row['confirm_transfer']['outgoing_id']} {row['confirm_transfer']['incoming_id']}"
                if row["candidate"]
                else "; no opposite row within 14 days"
            )
            typer.echo(
                f"    {row['file_account']} {row['date']} {_money(row['amount'])} -> "
                f"{row['names_account']}{found}"
            )
    _print_reconciliation(result["reconciliation"])
    for closed in result["closed"]:
        typer.echo(
            f"  closed {closed['file_account']} ({closed['account']}) on {closed['closed_on']}"
        )
    for left in result["left_open"]:
        detail = f": {left['detail']}" if left.get("detail") else ""
        typer.echo(
            f"  left open {left['file_account']} ({left['account']}): {left['reason']}, "
            f"balance {_money(left['balance'])}{detail}"
        )

    if result["investments"] is not None:
        print_half(result["investments"], apply=True)
