"""Quicken for Mac data-file import API (issue #810, decision 168): the same
pair as QIF and CSV, a read-only preview and a commit, over the planner all
three share.

The data file is tens or hundreds of megabytes of SQLite, so it is not a JSON
field: both routes take ``multipart/form-data`` with the file in a ``file``
part and the options as JSON text in a ``request`` part. Neither route
declares a body, so nothing is read until the caller is authenticated; the
upload then spools to disk, is copied to a private directory, read from
there and deleted before the response. Its size limit is
``PURSER_QUICKEN_MAX_FILE_BYTES`` (``BodyLimitMiddleware.upload_limits``),
not the 32 MiB of a JSON request.

Both routes need **read and write** scope. Write, the preview too, though it
changes nothing in the ledger: an upload spends the server's disk (the file
is on it twice while it is read), which a read-only token should not be able
to do. Read, the commit too: both answer with what the ledger holds (the
accounts a file account maps to, the categories that exist, the rows already
imported, and after the commit the ledger's balance at each year end), which
a write-only token may not see.
"""

import contextlib
import decimal
import fcntl
import math
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from psycopg import errors as pg_errors
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from purser import (
    clearing_open,
    import_mapping,
    networth,
    qif_import,
    quicken_import,
    quicken_investments,
)
from purser.admin import grants
from purser.admin.auth import WriteToken, require_read
from purser.api.disclosure import NOTHING, disclose
from purser.api.import_models import (
    BALANCE_ONLY_DOC,
    CATEGORY_MAP_DOC,
    AccountOptions,
    CategoryOverride,
    CreateTarget,
    ImportPreviewAccount,
    ImportPreviewResponse,
    ImportResult,
    UnclearedOlderThan,
    service_overrides,
    service_targets,
)
from purser.api.import_models import (
    SUGGESTED_DOC as _SUGGESTED_DOC,
)
from purser.api.quicken_investment_models import (
    InvestmentImportResult,
    InvestmentOptions,
    InvestmentPreviewResponse,
    investment_half,
)
from purser.core import quicken_mac
from purser.db import DbSession
from purser.ledger import LedgerError
from purser.models import ApiToken

router = APIRouter(prefix="/import/quicken", tags=["import"])


# The routes that take a file upload, for the body limit (purser.api.app).
UPLOAD_PATHS = ("/import/quicken", "/import/quicken/preview")

# The options part is JSON text: a mapping per account and per category.
_OPTIONS_LIMIT = 4 * 1024 * 1024


_ACCOUNT_MAP_DOC = (
    "Quicken account name -> an existing Purser account (id or path), "
    '`{"create": {...}}` to create one at commit, or null to leave the file account out. '
    "An investment account may simply be omitted: it is then left out, and bank-side "
    "transfers into it import as one-leg rows."
)


class QuickenAccountOptions(AccountOptions):
    """The shared per-account options, and one the data-file import adds:
    `left_out_category`, for an account the request leaves out (null in
    `account_map`, or an investment account it omits): the category path the
    one-leg rows of transfers into it take on the imported side instead of
    the uncategorized placeholder (#856). One that does not exist is created
    under `income` or `expenses`."""

    left_out_category: str | None = Field(default=None, min_length=1)


class QuickenPreviewRequest(BaseModel):
    account_map: dict[str, str | CreateTarget | None] = Field(
        default={}, description=_ACCOUNT_MAP_DOC
    )
    category_map: dict[str, str | None] = Field(default={}, description=CATEGORY_MAP_DOC)
    # Payee-level category overrides, first match wins (issue #812): exactly
    # as for QIF and CSV. The preview reports what each would decide.
    category_overrides: list[CategoryOverride] | None = None
    balance_only_categories: list[str] | None = Field(default=None, description=BALANCE_ONLY_DOC)
    account_options: dict[str, QuickenAccountOptions] = {}
    uncleared_older_than: UnclearedOlderThan | None = None
    # The investment half of the same file, in this request (issues #811 and
    # #841): holdings, closes and cash of the investment accounts account_map
    # names. Each account's cutoff above is its cash cutoff there.
    investments: InvestmentOptions | None = None
    # After the rows are in, close each Purser account whose file account is
    # closed and holds nothing, on the file's closing date. The preview takes
    # it too, so its `suggested_request` keeps what the request says.
    close_closed: bool = False
    review: list[str] = Field(
        default=[],
        description=(
            "Notes a starting request (`purser import-quicken --write-request`) leaves for "
            "the person: each file account it did not map to the account of the same name "
            "because one is closed and the other open (issue #895), and what it wrote "
            "instead. The import ignores them; delete them once decided."
        ),
    )


class QuickenImportRequest(QuickenPreviewRequest):
    pass


class CutoffBlock(BaseModel):
    rows: int
    total: str


class CutoffChoice(BaseModel):
    """One candidate cutoff: the file's balance before it; `left_out`, the
    rows from it to the first feed row that neither the import nor the feed
    books; `overlap`, the rows from the first feed row up to it that the
    import books beside the feed's own."""

    cutoff: str
    suggested: bool
    requested: bool
    file_balance: str
    left_out: CutoffBlock
    overlap: CutoffBlock


class CutoffCheck(BaseModel):
    """For an account with a feed (#853): the file's balance on the day
    before the first feed row and the ledger's on that day, before this
    import. Equal, the first feed row's date (the suggested cutoff) leaves
    nothing out."""

    first_feed_date: str
    file_balance: str
    ledger_balance: str
    choices: list[CutoffChoice]


class QuickenPreviewAccount(ImportPreviewAccount):
    """A file account: the shared preview fields plus what the data file
    knows. ``type`` is the Purser type suggested for it, or ``unknown`` when
    ``suggested_type`` is null: a Quicken type Purser does not know, for
    which the request must give a type to create the account.
    ``found_created`` is the path of the account a ``create`` entry finds
    because an earlier run of this import created it for this file account
    (#859); ``existing_account`` the account the suggested path or the name
    already finds (#852); ``cutoff_check`` the cutoff numbers of a mapped
    account with a feed (#853)."""

    quicken_type: str
    suggested_type: str | None
    investment: bool
    closed: bool
    closed_on: str | None
    currency: str
    first_date: str | None
    last_date: str | None
    skipped: bool
    cutoff_check: CutoffCheck | None = None


class ReconciliationBalance(BaseModel):
    """One date of the reconciliation report. Money is a decimal string; the
    ledger side is null in a preview. ``difference`` = ledger - file;
    ``unexplained`` = difference + uncleared - transfer_timing +
    skipped_uncleared - starting_balance. ``kind`` is ``year_end``,
    ``last_row``, ``day_before_cutoff`` (the last day the ledger holds the
    file's rows and nothing the feed owns) or ``day_before_feed`` (the day
    before a starting balance's horizon, where the ledger is the bank's
    balance: the file's balance there counts the rows the cutoff left out,
    and ``starting_balance`` is 0, the entry being compared, not named)."""

    as_of: str
    kind: str  # year_end | last_row | day_before_cutoff | day_before_feed
    file_balance: str
    transfer_timing: str
    skipped_uncleared: str  # left out by `uncleared_older_than`, up to this date
    ledger_balance: str | None
    uncleared: str | None
    # The account's starting balance from the bank dated on or before as_of.
    starting_balance: str | None
    difference: str | None
    unexplained: str | None


class ReconciledAccount(BaseModel):
    id: str
    path: str


class LeftOut(BaseModel):
    """Rows of a file account the import does not book, and their total."""

    rows: int
    total: str


class LeftOutByReason(BaseModel):
    zero_amount: LeftOut
    reminders: LeftOut
    cutoff: LeftOut
    old_uncleared: LeftOut


class AccountReconciliation(BaseModel):
    file_account: str
    account: ReconciledAccount | None  # null in a preview of an account to create
    status: str | None  # matches | explained | differs; null in a preview
    balances: list[ReconciliationBalance]
    left_out: LeftOutByReason


class QuickenFileSummary(BaseModel):
    """What the reader met in the file, including what it left out."""

    model_version: str | None
    accounts: int
    transactions: int
    reminders: int
    investment_transactions: int
    deleted_rows: int
    deleted_lines: int
    linked_transfers: int
    unlinked_transfers: int
    transfer_categories: int
    unreadable_rows: int
    off_noon_dates: int
    amount_mismatches: int
    unknown_account_types: int
    duplicate_account_names: int


class FileWarning(BaseModel):
    """Something the reader met that a person should know before trusting the
    import. The import goes ahead; the message says where to look."""

    code: str
    count: int
    message: str


class OverlapMonth(BaseModel):
    month: str  # YYYY-MM
    rows: int  # what the import adds in the month
    held_rows: int  # rows the account already holds in it
    difference: str  # held + added - the file's total for the month


class ImportOverlap(BaseModel):
    """An account whose ledger already holds rows in months the import adds
    to, and whose months would then not hold what the file does: usually an
    earlier import of the same history in another shape (a CSV export's
    split, one row per line). Read before the commit."""

    file_accounts: list[str]
    account: ReconciledAccount
    rows: int
    held_rows: int
    months: list[OverlapMonth]
    cutoff: str = Field(
        description=(
            "YYYY-MM-DD: the first row the account already holds in those months. As "
            "`account_options.cutoff` for these file accounts, the import takes only the "
            "file's rows dated before it and leaves the months to what is held."
        )
    )


class QuickenPreviewResponse(ImportPreviewResponse):
    accounts: list[QuickenPreviewAccount]  # type: ignore[assignment]
    file: QuickenFileSummary
    warnings: list[FileWarning]
    overlaps: list[ImportOverlap]
    reconciliation: list[AccountReconciliation]
    # With `investments` in the request: the investment accounts' half.
    investments: InvestmentPreviewResponse | None = None
    suggested_request: "QuickenImportRequest" = Field(  # type: ignore[assignment]
        description=_SUGGESTED_DOC
    )


class ClosedAccount(BaseModel):
    file_account: str
    account: str
    closed_on: str
    file_closed_on: str | None


class LeftOpenAccount(BaseModel):
    file_account: str
    account: str
    reason: str  # balance | uncleared_rows | shared_account | refused
    balance: str
    detail: str | None = None


class QuickenImportResult(ImportResult):
    # Accounts `create` entries found because an earlier run created them.
    accounts_found: list[str] = Field(default_factory=list)
    warnings: list[FileWarning]
    overlaps: list[ImportOverlap]
    reconciliation: list[AccountReconciliation]
    closed: list[ClosedAccount]
    left_open: list[LeftOpenAccount]
    # With `investments` in the request: the investment accounts' half.
    investments: InvestmentImportResult | None = None


def _inline(node: Any, definitions: dict[str, Any]) -> Any:
    """A JSON schema with its ``#/$defs/...`` references replaced by what
    they name, so it can sit inside the OpenAPI document."""
    if isinstance(node, list):
        return [_inline(item, definitions) for item in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return _inline(definitions[ref.removeprefix("#/$defs/")], definitions)
    return {key: _inline(value, definitions) for key, value in node.items() if key != "$defs"}


def _multipart_body(model: type[BaseModel]) -> dict[str, Any]:
    """The OpenAPI request body of an upload route: the file part and the
    options part, whose JSON text follows ``model``."""
    schema = model.model_json_schema()
    return {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {
                            "type": "string",
                            "format": "binary",
                            "description": "The Quicken for Mac data file: the file named "
                            "`data` inside the `.quicken` bundle.",
                        },
                        "request": {
                            "type": "string",
                            "description": "The options, as JSON text. Omitted: no mapping yet.",
                            "contentMediaType": "application/json",
                            "contentSchema": _inline(schema, schema.get("$defs", {})),
                        },
                    },
                }
            }
        },
    }


# Uploaded data files wait here while they are read: a directory of Purser's
# own, readable by its user only, emptied of leftovers when the app starts.
_UPLOADS = "purser-quicken-uploads"
# Each running app holds a shared lock on this file in the directory from its
# start, so a starting app can tell whether another one is using it.
_LOCK = ".in-use"
# With another app using the directory, a file older than this at startup was
# left by a request that died. A request's file only has to last until the
# reader opens it, moments after the copy ends (the copy keeps its time
# fresh); once open, deleting it does not disturb the read.
_STALE_SECONDS = 600
# This process's descriptor of the lock file, once it holds the shared lock.
_in_use: int | None = None


def uploads_dir() -> Path:
    """The private directory for uploaded data files (mode 0700, owned by
    this process's user). Raises ``OSError`` when the name is taken by
    something that is not such a directory."""
    path = Path(tempfile.gettempdir()) / _UPLOADS
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError(f"{path} is not a directory this process owns")
    if stat.S_IMODE(info.st_mode) != 0o700:
        path.chmod(0o700)
    return path


def sweep_uploads(max_age_seconds: float = _STALE_SECONDS) -> int:
    """Delete uploaded files a dead request left behind; called at startup.

    When no other running app uses the directory (none holds the lock), every
    file in it was left by a request that died, and all of them go, however
    new: a restart straight after a crash leaves nothing behind. Otherwise
    only files older than ``max_age_seconds`` go, so a request another app is
    serving keeps its file. Then this process takes the shared lock for as
    long as it runs. Returns how many files it deleted."""
    global _in_use
    try:
        directory = uploads_dir()
    except OSError:
        return 0
    cutoff = time.time() - max_age_seconds
    lock: int | None = None
    if _in_use is None:
        with contextlib.suppress(OSError):
            lock = os.open(directory / _LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        if lock is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                cutoff = math.inf  # no other app: everything here is a leftover
    removed = 0
    for entry in directory.iterdir():
        with contextlib.suppress(OSError):
            if (
                entry.name != _LOCK
                and entry.is_file()
                and not entry.is_symlink()
                and entry.stat().st_mtime < cutoff
            ):
                entry.unlink()
                removed += 1
    if lock is not None:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH)
            _in_use = lock
        except OSError:
            os.close(lock)
    return removed


async def _receive[Body: BaseModel](request: Request, model: type[Body]) -> tuple[Body, Path]:
    """The request's options and its uploaded file, copied to a temporary
    file the caller deletes. Called after authentication."""
    content_type = request.headers.get("content-type", "")
    if content_type.split(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            "send the Quicken data file as multipart/form-data: a 'file' part holding the "
            "file and a 'request' part holding the options as JSON",
        )
    try:
        form = await request.form(max_files=1, max_fields=2, max_part_size=_OPTIONS_LIMIT)
    except MultiPartException as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from exc
    try:
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "the 'file' part is missing: attach the Quicken data file",
            )
        raw = form.get("request")
        if isinstance(raw, UploadFile):
            raw = (await raw.read()).decode("utf-8", "replace")
        try:
            body = model.model_validate_json(raw or "{}")
        except ValidationError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                [
                    {"loc": ["request", *error["loc"]], "msg": error["msg"], "type": error["type"]}
                    for error in exc.errors(include_url=False, include_input=False)
                ],
            ) from exc
        with tempfile.NamedTemporaryFile(
            prefix="upload-", suffix=".sqlite", delete=False, dir=uploads_dir()
        ) as target:
            path = Path(target.name)
            try:
                await run_in_threadpool(shutil.copyfileobj, upload.file, target)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        return body, path
    finally:
        await form.close()


# A number in the file inside the reader's bounds that the ledger's columns
# still cannot hold, alone or as a product or sum (#878).
TOO_LARGE = (
    "the file holds an amount, a share count or a price larger than Purser's ledger can "
    "hold: nothing was imported. Check the file's largest values in Quicken"
)


def too_large() -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, TOO_LARGE)


def is_too_large(exc: BaseException) -> bool:
    """Whether an error is a number the ledger cannot hold, and nothing else:
    Postgres refusing a value for its NUMERIC column, a decimal overflow, or
    a decimal operation whose result has more digits than the context holds
    (quantize). A division by zero or a malformed number is not one."""
    if isinstance(exc, DataError):
        return isinstance(exc.orig, pg_errors.NumericValueOutOfRange)
    if isinstance(exc, decimal.Overflow):
        return True
    if isinstance(exc, decimal.InvalidOperation):
        conditions = exc.args[0] if exc.args and isinstance(exc.args[0], list) else []
        return conditions == [decimal.InvalidOperation]
    return False


def _file_error(exc: quicken_mac.QuickenFileError, path: Path) -> HTTPException:
    """A file the reader refused: its message, without the server's temporary
    path, as a 422 carrying the case's ``code``."""
    message = str(exc).replace(str(path), "the uploaded file")
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT, detail={"code": exc.code, "message": message}
    )


def service_request(body: QuickenPreviewRequest) -> dict[str, Any]:
    """The service's keyword arguments for a request, shared by the routes
    and ``purser import-quicken``."""
    rule = body.uncleared_older_than
    return {
        "account_map": service_targets(body.account_map),
        "category_map": body.category_map,
        "category_overrides": service_overrides(body.category_overrides),
        "balance_only_categories": body.balance_only_categories,
        "account_options": {
            name: qif_import.QifAccountOptions(
                cutoff=opt.cutoff,
                invert=opt.invert,
                left_out_category=(
                    opt.left_out_category.strip() if opt.left_out_category else None
                ),
            )
            for name, opt in body.account_options.items()
        },
        "old_uncleared": None if rule is None else rule.service(),
        "uncleared_by_account": {
            name: opt.uncleared.service()
            for name, opt in body.account_options.items()
            if opt.uncleared is not None
        },
    }


def without_investments[Body: QuickenPreviewRequest](
    body: Body, source: quicken_mac.QuickenFile
) -> Body:
    """The request, with no investment half when the file has no investment
    account: there is nothing for it to read, and a file whose investment
    tables are of another Quicken version is then imported all the same."""
    if body.investments is None or any(account.investment for account in source.accounts):
        return body
    return body.model_copy(update={"investments": None})


def suggested_request(
    session: Session, body: QuickenPreviewRequest, result: dict[str, Any], *, admin: bool = True
) -> dict[str, Any]:
    """The preview's `suggested_request` (decision 204), as JSON: what the
    page, an agent and `purser import-quicken --write-request` start from.
    For a caller without the admin scope, the investment accounts are left
    out (decision 204 (7)): only an admin may create or switch hand-held
    holdings accounts."""
    given = body.model_dump(mode="json", exclude_unset=True)
    return QuickenImportRequest.model_validate(
        import_mapping.quicken_suggested_request(session, given, result, admin=admin)
    ).model_dump(mode="json")


def preview_file(
    session: Session,
    path: Path,
    body: QuickenPreviewRequest,
    *,
    standalone: bool = True,
    operator: bool = False,
    source: quicken_mac.QuickenFile | None = None,
    admin: bool = True,
) -> dict[str, Any]:
    """The preview of a data file under a request, both halves, with the
    request to start from. Shared with ``purser import-quicken``, which has
    read the file already (``source``)."""
    if source is None:
        source = quicken_mac.read(path, standalone=standalone)
    body = without_investments(body, source)
    result = quicken_import.preview(session, source, **service_request(body))
    result["investments"] = investment_half(
        session,
        path,
        body,
        token=None,
        apply=False,
        standalone=standalone,
        operator=operator,
        register_source=source,
    )
    quicken_investments.merge_override_report(result, result["investments"])
    quicken_investments.merge_balance_only(result, result["investments"])
    quicken_investments.merge_new_transactions(result, result["investments"])
    result["suggested_request"] = suggested_request(session, body, result, admin=admin)
    return result


def _preview(
    session: Session, path: Path, body: QuickenPreviewRequest, admin: bool
) -> dict[str, Any]:
    # The upload is the data file alone: whatever sat beside it is not here.
    return preview_file(session, path, body, admin=admin)


def _commit(
    session: Session, path: Path, body: QuickenImportRequest, token: ApiToken
) -> dict[str, Any]:
    source = quicken_mac.read(path, standalone=True)
    body = without_investments(body, source)
    options = service_request(body)
    result = quicken_import.commit(
        session,
        source,
        **options,
        close_closed=body.close_closed,
        # The investment half closes its accounts once both halves are in (#889).
        closed_elsewhere=(
            quicken_investments.investment_accounts(source, options["account_map"])
            if body.investments is not None
            else ()
        ),
        token=token,
    )
    # The investment half, in the same transaction: nothing waits for a
    # later run to get a transfer's other side.
    result["investments"] = investment_half(
        session, path, body, token=token, apply=True, register_source=source
    )
    quicken_investments.merge_override_report(result, result["investments"])
    quicken_investments.merge_balance_only(result, result["investments"])
    quicken_investments.merge_new_transactions(result, result["investments"])
    session.commit()
    return result


# A read of the ledger (it writes nothing there; the audit records it as
# one): read scope, as the QIF and CSV previews, and write for the upload.
# It answers with the caller's own file as account and category names,
# counts, totals and balances; no payee, narrative or single amount (#648 M3).
@router.post(
    "/preview",
    dependencies=[disclose(NOTHING), Depends(require_read)],
    openapi_extra={"requestBody": _multipart_body(QuickenPreviewRequest)},
)
async def preview(
    request: Request, token: WriteToken, session: DbSession
) -> QuickenPreviewResponse:
    """Read-only preview of a Quicken for Mac data file. `multipart/form-data`:
    `file` is the data file (`data` inside the `.quicken` bundle), `request`
    the options as JSON text.

    Returns the shared import preview (per-account counts equal to the
    commit's for the same request) plus what the data file knows: each
    account's Quicken type, suggested type and path, closed state and date
    range; each category's lines, total and the path it resolves to; and the
    file's balance at each year end and at the last imported row; and
    `warnings`, what the reader met that deserves a look. Writes nothing to
    the ledger; needs read scope, and write because the file is uploaded to
    the server's disk. A file that cannot be read answers 422 with a `code`
    (`not_quicken`, `not_a_database`, `unsupported_schema`, `in_use`, `damaged`,
    `too_large`: reading it needed more memory than Purser allows) and a
    message saying what to do."""
    body, path = await _receive(request, QuickenPreviewRequest)
    try:
        return QuickenPreviewResponse.model_validate(
            # acts_as_admin may read the grant: off the event loop, like _preview.
            await run_in_threadpool(
                lambda: _preview(session, path, body, grants.acts_as_admin(session, token))
            )
        )
    except quicken_mac.QuickenFileError as exc:
        raise _file_error(exc, path) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except (DataError, ArithmeticError) as exc:
        if not is_too_large(exc):
            raise
        raise too_large() from exc
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


# Write, and read: the result reports the ledger's balances (#878).
@router.post(
    "",
    dependencies=[Depends(require_read)],
    openapi_extra={"requestBody": _multipart_body(QuickenImportRequest)},
)
async def import_quicken(
    request: Request,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> QuickenImportResult:
    """Import a Quicken for Mac data file. `multipart/form-data`: `file` is
    the data file, `request` the options as JSON text.

    Runs the shared import pipeline: the same request again creates nothing,
    and a ledger that already holds a QIF import of the same history dedups
    against it. Accounts named with `create` are created first. The result
    adds the reconciliation report (file balance, ledger balance and the
    difference per year end) and, with `close_closed`, the accounts closed on
    the file's closing date and the ones left open with the reason. Needs
    read and write scope."""
    body, path = await _receive(request, QuickenImportRequest)
    try:
        result = await run_in_threadpool(_commit, session, path, body, token)
    except quicken_mac.QuickenFileError as exc:
        raise _file_error(exc, path) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except (DataError, ArithmeticError) as exc:
        if not is_too_large(exc):
            raise
        raise too_large() from exc
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    # Backdated history dirties net_worth_daily, as for /import/qif.
    background_tasks.add_task(networth.consume_watermark)
    background_tasks.add_task(clearing_open.settle)
    return QuickenImportResult.model_validate(result)
