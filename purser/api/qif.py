"""QIF import API (wizard step 4 + the Import page): mapping-first preview and
commit with per-account cutoffs and sign inversion (issue #125). Shares the
preview/result response models and the planner with CSV import (issue #138)."""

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
from purser.core.qif import QifParseError
from purser.db import DbSession
from purser.ledger import LedgerError

router = APIRouter(prefix="/import/qif", tags=["import"])

_ACCOUNT_MAP_DOC = (
    'QIF account name -> Purser account id or path, `{"create": {...}}` to create one at '
    "the commit, or null to leave the file account out (its rows count `skipped_unmapped`). "
    "An investment account (one with a `!Type:Invst` section, or declared "
    "Invst/Port/401(k)/403(b)/Mutual) may simply be omitted: it is then left out, and "
    "bank-side transfers into it import as one-leg rows. Its investment records are counted "
    "`skipped_investment` either way."
)


class QifPreviewRequest(BaseModel):
    content: str
    date_format: str = "mdy"
    # Optional here (the preview is explorable before mapping is complete);
    # provided targets are resolved and 422 on unknown, exactly like import.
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


class QifImportRequest(BaseModel):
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


# A read: the caller's own file as account names, categories, counts and
# per-account sign totals, no payee, narrative or single amount (#648 M3).
@router.post("/preview", dependencies=[disclose(NOTHING)])
def preview(body: QifPreviewRequest, token: ReadToken, session: DbSession) -> ImportPreviewResponse:
    """DB-aware, read-only mapping preview: per-file-account target, suggested
    cutoff (feed earliest minus 3d), sign diagnostic, and REAL dedup/cutoff
    counts for the supplied options; the account each file account's name
    finds (`existing_account`), every file category with where it goes
    (`category_details`), and the request to start from
    (`suggested_request`). Writes nothing, creates no account."""
    try:
        return ImportPreviewResponse.model_validate(
            suggested_with(
                import_mapping.preview_file(
                    session,
                    body.content,
                    fmt="qif",
                    date_format=body.date_format,
                    account_map=service_targets(body.account_map or {}),
                    account_options=service_options(body.account_options),
                    category_overrides=service_overrides(body.category_overrides),
                    balance_only_categories=body.balance_only_categories,
                    category_map=body.category_map or {},
                    **uncleared_options(body),
                ),
                body,
            )
        )
    except QifParseError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.post("")
def import_qif(
    body: QifImportRequest,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> ImportResult:
    """Run the import through the same content-hash dedup pipeline as the
    feed — re-running the same request is a no-op; transfers link, never
    double; rows inside a per-account cutoff are left to the feed."""
    try:
        stats = import_mapping.import_file(
            session,
            body.content,
            fmt="qif",
            date_format=body.date_format,
            account_map=service_targets(body.account_map),
            account_options=service_options(body.account_options),
            category_overrides=service_overrides(body.category_overrides),
            balance_only_categories=body.balance_only_categories,
            category_map=body.category_map,
            **uncleared_options(body),
            token=token,
        )
    except QifParseError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    session.commit()
    # Historical imports backdate balances; re-materialize net_worth_daily
    # from the watermark without blocking the response (decision 38).
    background_tasks.add_task(networth.consume_watermark)
    background_tasks.add_task(clearing_open.settle)
    return ImportResult.model_validate(stats)
