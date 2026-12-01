"""Quicken for Mac investment-account import API (issues #811 and #841,
decision 170): a read-only preview and a commit of the investment accounts'
holdings, closes and cash from a Quicken for Mac data file.

The data file is SQLite, not text, so both routes take
``multipart/form-data`` with the file in a ``file`` part and the options as
JSON text in a ``request`` part, exactly as the register import of the same
file does (``purser.api.quicken``, whose upload handling this module uses):
nothing is read until the caller is authenticated, the upload spools to a
private directory, is read from there and is deleted before the response.
Its size limit is ``PURSER_QUICKEN_MAX_FILE_BYTES``, not the 32 MiB of a
JSON request.
"""

import contextlib
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session

from purser import networth, quicken_investments, quicken_reader
from purser.admin import security
from purser.admin.auth import WriteToken, require_read
from purser.api.disclosure import NOTHING, disclose
from purser.api.import_models import service_overrides
from purser.api.quicken import _file_error, _multipart_body, _receive, is_too_large, too_large
from purser.api.quicken_investment_models import (
    InvestmentImportRequest,
    InvestmentImportResult,
    InvestmentPreviewRequest,
    InvestmentPreviewResponse,
    _options,
    _targets,
    needs_admin,
)
from purser.core import quicken_mac_investments as quicken
from purser.db import get_session
from purser.ledger import LedgerError, NotFoundError
from purser.models import ApiToken

DbSession = Annotated[Session, Depends(get_session)]

router = APIRouter(prefix="/import/quicken/investments", tags=["import"])

# The routes that take a file upload, for the body limit (purser.api.app).
UPLOAD_PATHS = ("/import/quicken/investments", "/import/quicken/investments/preview")


def _ledger_error(exc: LedgerError) -> HTTPException:
    code = (
        status.HTTP_404_NOT_FOUND
        if isinstance(exc, NotFoundError)
        else status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    return HTTPException(code, str(exc))


def _preview(session: Session, path: Path, body: InvestmentPreviewRequest) -> dict[str, Any]:
    return quicken_investments.preview(
        session,
        quicken_reader.read_investments(path, standalone=True),
        account_map=_targets(body.account_map),
        security_map=body.security_map,
        category_map=body.category_map,
        category_overrides=service_overrides(body.category_overrides),
        balance_only_categories=body.balance_only_categories,
        account_options=_options(body.account_options),
        price_dates=body.price_dates,
    )


def _commit(
    session: Session, path: Path, body: InvestmentImportRequest, token: ApiToken
) -> dict[str, Any]:
    source = quicken_reader.read_investments(path, standalone=True)
    targets = _targets(body.account_map)
    options = _options(body.account_options)
    if not security.is_admin(token.scopes):
        # Choosing an account's holdings source is an admin's (decision 88).
        switching = quicken_investments.requires_admin(
            session, source, account_map=targets, account_options=options
        )
        if switching:
            raise needs_admin(switching)
    result = quicken_investments.commit(
        session,
        source,
        account_map=targets,
        security_map=body.security_map,
        category_map=body.category_map,
        category_overrides=service_overrides(body.category_overrides),
        balance_only_categories=body.balance_only_categories,
        account_options=options,
        price_dates=body.price_dates,
        close_closed=body.close_closed,
        token=token,
    )
    session.commit()
    return result


# A read of the ledger: read scope, and write for the upload, as the register
# import's preview (#878): an uploaded file spends the server's disk. It answers
# with the caller's own file as account and security names, share counts,
# counts of closes, and balances; no payee, narrative or single amount.
@router.post(
    "/preview",
    dependencies=[disclose(NOTHING), Depends(require_read)],
    openapi_extra={"requestBody": _multipart_body(InvestmentPreviewRequest)},
)
async def preview(
    request: Request, token: WriteToken, session: DbSession
) -> InvestmentPreviewResponse:
    """Read-only preview of the investment accounts in a Quicken for Mac data
    file. `multipart/form-data`: `file` is the data file (`data` inside the
    `.quicken` bundle), `request` the options as JSON text.

    Returns every investment account of the file (type, closed state, how
    many securities, share changes and cash lines) and, for each one the
    request maps, exactly what the commit would record: share counts, splits
    and cash rows, what is already recorded, the conflicts, and the cutoffs a
    feed account needs. Every held security comes with the symbol its
    position is recorded under (`needs_symbol` asks for one) and its closes;
    every category the cash rows use with the path it resolves to;
    `downloaded_splits` lists splits Quicken downloaded inside a held period
    with no split entered. The reconciliation compares the file's securities
    value, cash and total with Purser's at each year end. Writes nothing;
    needs read and write scope. A
    file that cannot be read answers 422 with a `code` (`not_quicken`,
    `not_a_database`, `unsupported_schema`, `in_use`, `damaged`, `too_large`) and
    a message saying what to do; 503 with `unavailable` when the server could
    not start the process that reads the file."""
    body, path = await _receive(request, InvestmentPreviewRequest)
    try:
        return InvestmentPreviewResponse.model_validate(
            await run_in_threadpool(_preview, session, path, body)
        )
    except quicken.QuickenFileError as exc:
        raise _file_error(exc, path) from exc
    except LedgerError as exc:
        raise _ledger_error(exc) from exc
    except (DataError, ArithmeticError) as exc:
        if not is_too_large(exc):
            raise
        raise too_large() from exc
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


# Write, and read: the result reports what Purser holds (#878).
@router.post(
    "",
    dependencies=[Depends(require_read)],
    openapi_extra={"requestBody": _multipart_body(InvestmentImportRequest)},
)
async def import_investments(
    request: Request,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> InvestmentImportResult:
    """Record the history of the mapped investment accounts from a Quicken
    for Mac data file. `multipart/form-data`: `file` is the data file,
    `request` the options as JSON text.

    For each mapped account it records what the account held of each
    security on every day the count changed (a position's share count, and a
    split where the file records one) and the file's closes for those
    securities, as holdings entered in Purser; and its cash as posted
    transactions: one per trade day against `equity.securities` (never
    spending or income), dividends and interest as income, other cash rows
    under the file's category, transfers between investment accounts as
    transfers. A transfer with a bank, card or loan account is left to the
    register import, so the two add up to the file's cash. No trade, tax lot
    or realized gain is recorded. The same request again records nothing. An
    account whose holdings come from the feed needs a `cutoff` at the feed's
    first holdings date or earlier and takes only the days before it. An
    account set to feed holdings that has no feed is switched to holdings
    entered in Purser, and an account the request creates is created that
    way: either needs the admin scope (403 otherwise, naming the accounts),
    as choosing an account's holdings source does everywhere. With
    `close_closed`, an account the file marks closed is closed on the file's
    closing date when its cash is zero. The result carries the
    reconciliation after the import. Needs read and write scope."""
    body, path = await _receive(request, InvestmentImportRequest)
    try:
        result = await run_in_threadpool(_commit, session, path, body, token)
    except quicken.QuickenFileError as exc:
        raise _file_error(exc, path) from exc
    except LedgerError as exc:
        raise _ledger_error(exc) from exc
    except (DataError, ArithmeticError) as exc:
        if not is_too_large(exc):
            raise
        raise too_large() from exc
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    # Backdated history dirties net_worth_daily, as for /import/qif.
    background_tasks.add_task(networth.consume_watermark)
    return InvestmentImportResult.model_validate(result)
