"""CSV import API (issue #138): the same mapping-first preview + commit as QIF,
for CSV bank exports (Amex activity, Quicken CSV). Rides the shared planner and
response models; adds an optional ``column_map`` (when auto-detect fails) and a
per-account skip (``account_map`` value null = "don't import").

Layout-detection failure is signalled distinctly: the preview returns 422 with
``detail = {code: "csv_layout_unrecognized", message, columns}`` so the UI can
render a column-mapping sub-form seeded with the detected headers, rather than a
generic parse error.
"""

from fastapi import APIRouter, BackgroundTasks, HTTPException, status
from pydantic import BaseModel, Field

from purser import clearing_open, import_mapping, networth
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, disclose
from purser.api.import_models import (
    BALANCE_ONLY_DOC,
    CATEGORY_MAP_DOC,
    UNCLEARED_DOC,
    AccountOptions,
    CategoryOverride,
    CreateTarget,
    ImportPreviewResponse,
    ImportResult,
    UnclearedOlderThan,
    service_options,
    service_overrides,
    service_targets,
    suggested_with,
    uncleared_options,
)
from purser.core.csv_import import CsvLayoutError, CsvParseError
from purser.core.qif import QifParseError
from purser.db import DbSession
from purser.ledger import LedgerError

router = APIRouter(prefix="/import/csv", tags=["import"])

LAYOUT_UNRECOGNIZED = "csv_layout_unrecognized"

_ACCOUNT_MAP_DOC = (
    'File account -> Purser account id or path, `{"create": {...}}` to create one at the '
    "commit, or null to leave it out (its rows count `skipped_unmapped`). A file whose rows "
    "name no account has one file account, `__default__`; a `create` for it needs a `name`."
)


class CsvPreviewRequest(BaseModel):
    content: str
    date_format: str = "mdy"
    # A null value marks a file account "don't import" (its rows count
    # skipped_unmapped); a missing key is simply unmapped-so-far.
    account_map: dict[str, str | CreateTarget | None] | None = Field(
        default=None, description=_ACCOUNT_MAP_DOC
    )
    account_options: dict[str, AccountOptions] = {}
    # Payee-level category overrides, first match wins (issue #812). The
    # preview reports what each would decide; the commit applies them.
    category_overrides: list[CategoryOverride] | None = None
    # Issue #983/#984: the commit's category_map, checked as the commit checks
    # it (a target the commit refuses is a 422 here too), and counted in the
    # balance-only report when it maps a category to the balance-adjustments
    # category.
    category_map: dict[str, str | None] | None = Field(default=None, description=CATEGORY_MAP_DOC)
    balance_only_categories: list[str] | None = Field(default=None, description=BALANCE_ONLY_DOC)
    uncleared_older_than: UnclearedOlderThan | None = Field(default=None, description=UNCLEARED_DOC)
    # Explicit {date, amount, payee, memo?, category?, account?} -> header names,
    # supplied by the UI when auto-detection fails.
    column_map: dict[str, str] | None = None


class CsvImportRequest(BaseModel):
    content: str
    date_format: str = "mdy"
    account_map: dict[str, str | CreateTarget | None] = Field(description=_ACCOUNT_MAP_DOC)
    category_map: dict[str, str | None] = Field(default={}, description=CATEGORY_MAP_DOC)
    account_options: dict[str, AccountOptions] = {}
    # Payee-level category overrides, first match wins (issue #812). The
    # preview reports what each would decide; the commit applies them.
    category_overrides: list[CategoryOverride] | None = None
    balance_only_categories: list[str] | None = Field(default=None, description=BALANCE_ONLY_DOC)
    uncleared_older_than: UnclearedOlderThan | None = Field(default=None, description=UNCLEARED_DOC)
    column_map: dict[str, str] | None = None


def _layout_error(exc: CsvLayoutError) -> HTTPException:
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={"code": LAYOUT_UNRECOGNIZED, "message": str(exc), "columns": exc.columns},
    )


# A read: the caller's own file as account names, categories, counts and
# per-account sign totals, no payee, narrative or single amount (#648 M3).
@router.post("/preview", dependencies=[disclose(NOTHING)])
def preview(body: CsvPreviewRequest, token: ReadToken, session: DbSession) -> ImportPreviewResponse:
    """DB-aware, read-only CSV mapping preview — identical contract to QIF's.
    A layout that can't be auto-detected returns 422 with a
    ``csv_layout_unrecognized`` code + the header columns for the mapping UI."""
    try:
        return ImportPreviewResponse.model_validate(
            suggested_with(
                import_mapping.preview_file(
                    session,
                    body.content,
                    fmt="csv",
                    date_format=body.date_format,
                    account_map=service_targets(body.account_map or {}),
                    account_options=service_options(body.account_options),
                    category_overrides=service_overrides(body.category_overrides),
                    balance_only_categories=body.balance_only_categories,
                    category_map=body.category_map or {},
                    **uncleared_options(body),
                    column_map=body.column_map,
                ),
                body,
            )
        )
    except CsvLayoutError as exc:
        raise _layout_error(exc) from exc
    except (CsvParseError, QifParseError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.post("")
def import_csv(
    body: CsvImportRequest,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> ImportResult:
    """Commit a CSV import through the shared content-hash dedup pipeline —
    re-running the same request is a no-op; file accounts mapped to null are
    skipped (counted skipped_unmapped)."""
    try:
        stats = import_mapping.import_file(
            session,
            body.content,
            fmt="csv",
            date_format=body.date_format,
            account_map=service_targets(body.account_map),
            account_options=service_options(body.account_options),
            category_overrides=service_overrides(body.category_overrides),
            balance_only_categories=body.balance_only_categories,
            category_map=body.category_map,
            **uncleared_options(body),
            column_map=body.column_map,
            token=token,
        )
    except CsvLayoutError as exc:
        raise _layout_error(exc) from exc
    except (CsvParseError, QifParseError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    session.commit()
    # Same as /import/qif: backdated history dirties net_worth_daily.
    background_tasks.add_task(networth.consume_watermark)
    background_tasks.add_task(clearing_open.settle)
    return ImportResult.model_validate(stats)
