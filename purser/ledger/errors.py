"""Ledger errors and the caller-path check every path boundary runs (issue #214)."""

from datetime import date

import psycopg
from sqlalchemy.exc import DBAPIError

from purser.core import ledger as core


class HistoryPageNotFull(Exception):
    """The oldest-first history probe reached the end before its lookahead."""


class LedgerError(Exception):
    """Domain error -> 422 at the API layer."""


class NotFoundError(LedgerError):
    """Missing entity -> 404 at the API layer."""


def closed_account(path: str) -> str:
    """What a write refused by a closed account answers (DESIGN §3.4). One
    sentence for its three readers (#1714): a person in an app, an agent over
    MCP and a REST client each find their own way to reopen it. A caller
    whose refusal has a type of its own (``SplitError``) gives it this text."""
    return (
        f"account {path} is closed, so it cannot take this change. Reopen it first: "
        "Account options in the app, the reopen_account tool over MCP, or "
        "POST /accounts/{id}/reopen over REST."
    )


class AccountClosedError(LedgerError):
    """A write reached a closed account, which is read-only."""

    def __init__(self, path: str) -> None:
        super().__init__(closed_account(path))


class PathConflictError(LedgerError):
    """An account move's destination is taken -> 409 at the API layer."""


class RowChanged(LedgerError):
    """The row a write is about to change was corrected, merged or voided
    since the caller read it (#386 review): 422 at the API layer; an
    automatic pass skips the row and goes on."""


def refuse_out_of_range(day: date | None, what: str) -> None:
    """A date a caller gives a write that dates a ledger row or a record
    beside one (a reconciliation, a value change, a close, a schedule's start, a
    statement): refused outside ``core.EARLIEST_DATE`` .. ``LATEST_DATE``
    (#1013), in the same words as a transaction's date."""
    if day is not None and (problem := core.date_range_problem(day, what)) is not None:
        raise LedgerError(problem)


class RowBusy(LedgerError):
    """An automatic pass met a row another writer holds locked, or one a
    securities trade claimed after the pass read the trade-cash lineage
    (decision 103): it skips the row and takes it up on its next pass rather
    than wait while it may hold the balance watermark. Not ``RowChanged``:
    the row may be unchanged, only busy, so nothing is refused for it."""


# ---------------------------------------------------------------------------
# Path input (issue #214)
# ---------------------------------------------------------------------------


def check_path(path: str) -> str:
    """``core.validate_path`` as a LedgerError (422 at the API, an error result
    over MCP). Every caller-supplied path passes here before SQL casts it to
    ltree: account_by_path (so every "path or id" reference, bracket inner
    refs included), explicit create paths, and the subtree filters."""
    try:
        return core.validate_path(path)
    except core.InvalidPathError as exc:
        raise LedgerError(str(exc)) from exc


# SQLSTATE -> the primary-message prefix Postgres 16's ltree input parser
# uses. Matching both keeps the backstop to ltree refusing caller text: an
# unrelated syntax error (42601) in our own SQL must still surface as a 500.
_LTREE_REFUSALS = {
    "42601": "ltree syntax error",  # bad character, empty segment
    "42622": "label string is too long",  # a label over 1000 characters
    "54000": "number of ltree labels",  # more than 65535 labels
}


def ltree_input_refusal(exc: DBAPIError) -> str | None:
    """The 422 message when ``exc`` is Postgres refusing ltree input text,
    else None.

    BACKSTOP ONLY (issue #214): ``check_path`` runs at every path boundary,
    so this fires only for text the validator admits but the database's
    locale refuses (a non-ASCII label under a C-locale database, a
    non-alphabetic combining mark) — or a boundary that forgot to validate.
    Wired into the REST app as an exception handler and into the MCP
    session runner, so neither surface answers that with a 500/raw SQL.
    """
    orig = exc.orig
    if not isinstance(orig, psycopg.Error):
        return None
    prefix = _LTREE_REFUSALS.get(orig.sqlstate or "")
    primary = orig.diag.message_primary or ""
    if prefix is None or not primary.startswith(prefix):
        return None
    detail = orig.diag.message_detail
    reason = f"{primary}; {detail}" if detail else primary
    return f"invalid path: the database refused it ({reason})"


# SQLSTATEs of two transactions that met on the same rows and could not both
# go on: Postgres rolled this one back, and the same request may succeed now.
_CONCURRENT_CONFLICTS = {
    "40P01",  # deadlock_detected
    "40001",  # serialization_failure
}

CONCURRENT_CONFLICT_MESSAGE = (
    "another change to the same transactions was being saved at the same time, "
    "so nothing was saved; try again"
)


def concurrent_conflict(exc: DBAPIError) -> bool:
    """Whether ``exc`` is Postgres ending this transaction because another
    one held what it needed (a deadlock, a serialization failure): nothing
    was written, and repeating the request is the answer (#824 round 5).
    The REST app answers it 409 and the MCP session runner with
    ``CONCURRENT_CONFLICT_MESSAGE``, never a 500."""
    orig = exc.orig
    return isinstance(orig, psycopg.Error) and (orig.sqlstate or "") in _CONCURRENT_CONFLICTS
