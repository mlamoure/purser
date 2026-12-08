"""Shared account filter query parameters for spending and its transaction drill."""

from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Query

from purser.ledger import LedgerError, PostingAccountFilters


def _values(values: list[str] | None) -> list[str] | None:
    # A single blank query value distinguishes an explicit empty list from
    # an omitted inclusion. Blank entries mixed with values are invalid.
    return [] if values == [""] else values


def _ids(values: list[str] | None) -> tuple[UUID, ...] | None:
    values = _values(values)
    return None if values is None else tuple(UUID(value) for value in values)


def _posting_account_filters(
    include_accounts: Annotated[
        list[str] | None,
        Query(description="Repeated account UUIDs. Omit for all or send one blank for none."),
    ] = None,
    exclude_accounts: Annotated[
        list[str] | None, Query(description="Repeated owning account UUIDs to exclude.")
    ] = None,
    include_account_types: Annotated[
        list[str] | None,
        Query(description="Repeated real account types. Omit for all or send one blank for none."),
    ] = None,
    exclude_account_types: Annotated[
        list[str] | None, Query(description="Repeated real account types to exclude.")
    ] = None,
) -> PostingAccountFilters:
    try:
        return PostingAccountFilters(
            include_accounts=_ids(include_accounts),
            exclude_accounts=_ids(exclude_accounts) or (),
            include_account_types=(
                None
                if include_account_types is None
                else tuple(_values(include_account_types) or ())
            ),
            exclude_account_types=tuple(_values(exclude_account_types) or ()),
        )
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, "Account filters must contain valid account UUIDs") from exc


PostingAccountsQuery = Annotated[PostingAccountFilters, Depends(_posting_account_filters)]
