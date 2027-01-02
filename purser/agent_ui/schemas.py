"""Typed request messages shared by REST, MCP and the live channels."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

type Mode = Literal["question", "change"]
type RequestStatus = Literal["queued", "claimed", "answered", "expired", "cleared"]
type Outcome = Literal["answered", "could_not"]
type AnchorKind = Literal[
    "transaction",
    "account",
    "budget_line",
    "schedule_item",
    "chart",
    "page",
    "figure",
    "performance_breakdown",
    "holding",
    "lot",
    "allocation",
    "tax_summary",
    "sale",
    "sell_estimate",
]
type ChartKind = Literal[
    "balance_history",
    "forecast",
    "net_worth",
    "spending",
    "budget",
    "investment_performance",
    "asset_mix",
]
type PerformancePeriod = Literal["1m", "3m", "6m", "ytd", "1y", "3y", "5y", "all"]
type InvestmentGroup = Literal["brokerage", "retirement", "other"]
type TaxTreatment = Literal["taxable", "tax_deferred", "tax_free"]
type Symbol = Annotated[str, StringConstraints(min_length=1, max_length=40)]
type FigureKind = Literal[
    "your_gain",
    "your_return",
    "benchmark_return",
    "investment_return",
    "gain_on_holding",
    "lot_return",
]
type BreakdownBy = Literal["steps", "account", "holding", "tax_treatment", "asset_class"]
# A built-in column set, or "custom" for one the person built (#1347, decision 372).
type HoldingColumns = Literal["simple", "performance", "tax", "custom"]
type AssetClassKey = Literal[
    "us_stocks",
    "international_stocks",
    "bonds",
    "cash",
    "real_estate",
    "commodities",
    "crypto",
    "other",
    "unclassified",
]
type TaxPart = Literal[
    "sold",
    "unsold",
    "income",
    "losses",
    "turning_long",
    "sold_table",
    "unsold_table",
    "unsold_holding",
]
type TaxYear = Annotated[int, Field(ge=1900, le=9999)]
type EntityKind = Literal[
    "transaction", "account", "budget", "schedule", "rule", "category", "holding", "lot"
]
type EntryKind = Literal["question", "reply", "activity", "answer", "system"]
type PersonText = Annotated[str, StringConstraints(min_length=1, max_length=4000)]
type ActivityText = Annotated[str, StringConstraints(min_length=1, max_length=300)]
type AnswerText = Annotated[str, StringConstraints(min_length=1, max_length=8000)]
type SuggestionText = Annotated[str, StringConstraints(max_length=300)]

ANCHOR_KINDS = (
    "transaction",
    "account",
    "budget_line",
    "schedule_item",
    "chart",
    "page",
    "figure",
    "performance_breakdown",
    "holding",
    "lot",
    "allocation",
    "tax_summary",
    "sale",
    "sell_estimate",
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


def instance_path(route: str) -> str:
    if (
        not route.startswith("/")
        or route.startswith("//")
        or any(marker in route for marker in ("\\", "?", "#"))
        or any(ord(char) < 32 for char in route)
    ):
        raise ValueError("use a path in the Purser UI")
    return route


class View(Input):
    route: str
    filters: dict[str, JsonValue] | None = None

    _local = field_validator("route")(instance_path)


class AnchorBase(Input):
    label: str | None = None


class TransactionAnchor(AnchorBase):
    kind: Literal["transaction"]
    transaction_id: UUID
    account_id: UUID | None = None
    filters: dict[str, JsonValue] | None = None


class AccountAnchor(AnchorBase):
    kind: Literal["account"]
    account_id: UUID
    field: str | None = None


class BudgetAnchor(AnchorBase):
    kind: Literal["budget_line"]
    budget_id: UUID
    category: str
    period: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}(-(0[1-9]|1[0-2]))?$")]

    @field_validator("period")
    @classmethod
    def _year(cls, value: str) -> str:
        if value.startswith("0000"):
            raise ValueError("use a calendar year or month")
        return value


class ScheduleAnchor(AnchorBase):
    kind: Literal["schedule_item"]
    schedule_id: UUID
    occurrence_date: date | None = None


class ChartDates(Input):
    start: date
    end: date


class ChartAnchor(AnchorBase):
    kind: Literal["chart"]
    chart: ChartKind
    account_id: UUID | None = None
    category: str | None = None
    budget_id: UUID | None = None
    range: str | ChartDates
    series: list[str] | None = None
    # The investment performance chart (#1344): its scope, the benchmarks
    # drawn (empty: none) and what it shows.
    group: InvestmentGroup | None = None
    tax_treatment: TaxTreatment | None = None
    symbol: Symbol | None = None
    benchmark: list[Symbol] | None = Field(default=None, max_length=2)
    mode: Literal["value", "growth", "price"] | None = None


class PerformanceAnchor(AnchorBase):
    """What an investment performance read was asked for (#1344): the
    scope (every investment account when none is named), the period, or
    a custom start and end (an end alone is "as of"), and the benchmarks
    (none named: the first configured; empty: none), as
    ``investment_performance`` takes them."""

    account_id: UUID | None = None
    group: InvestmentGroup | None = None
    tax_treatment: TaxTreatment | None = None
    symbol: Symbol | None = None
    lot_id: UUID | None = None
    period: PerformancePeriod = "1y"
    start: date | None = None
    end: date | None = None
    benchmark: list[Symbol] | None = Field(default=None, max_length=2)


class FigureAnchor(PerformanceAnchor):
    kind: Literal["figure"]
    figure: FigureKind


class BreakdownAnchor(PerformanceAnchor):
    """Where the change came from (``steps``) or the breakdown by account,
    holding, tax type or asset class; ``row`` picks one row: a step's kind,
    an account id, a symbol, a tax type, an asset class or ``other``."""

    kind: Literal["performance_breakdown"]
    by: BreakdownBy
    row: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None


class HoldingAnchor(AnchorBase):
    """A holding as the Holdings table shows it (#1341 step 2c): one
    account's (``account_id``), or the security across an account group, a
    tax type or every investment account; on ``as_of`` (none: today). With
    ``period``, its gain and return over the period against ``benchmark``
    (none named: the first configured; empty: none), as the Performance
    columns show them; ``columns`` is the column set on screen, ``custom``
    for one the person built (decision 372)."""

    kind: Literal["holding"]
    symbol: Symbol
    account_id: UUID | None = None
    group: InvestmentGroup | None = None
    tax_treatment: TaxTreatment | None = None
    period: PerformancePeriod | None = None
    as_of: date | None = None
    benchmark: list[Symbol] | None = Field(default=None, max_length=1)
    columns: HoldingColumns | None = None


class LotAnchor(AnchorBase):
    """One lot of an account's holding, or with no ``lot_id`` the holding's
    shares in no lot (#1341 step 2c). ``benchmark`` is the one the lot's
    return is compared with, as the lots read takes it (none named: the
    first configured; empty: none)."""

    kind: Literal["lot"]
    account_id: UUID
    symbol: Symbol
    lot_id: UUID | None = None
    benchmark: list[Symbol] | None = Field(default=None, max_length=1)


class AllocationAnchor(AnchorBase):
    """The Allocation tab (#1345): the asset mix of a scope (every open
    brokerage account, an account ``group``, a ``tax_treatment`` or one
    account) on ``as_of`` (none: today). ``view``: the mix, or one
    ``asset_class`` of it; where each class sits, by ``location_by`` (none:
    by tax type); or what is unclassified, or one unclassified fund
    (``symbol``, as holdings carry it)."""

    kind: Literal["allocation"]
    view: Literal["mix", "location", "unclassified"]
    account_id: UUID | None = None
    group: InvestmentGroup | None = None
    tax_treatment: TaxTreatment | None = None
    as_of: date | None = None
    asset_class: AssetClassKey | None = None
    symbol: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    location_by: Literal["tax_treatment", "group"] | None = None


class TaxSummaryAnchor(AnchorBase):
    """The Tax tab (#1346, decisions 331 and 369): the taxable accounts of a
    scope (every investment account, an account ``group`` or one account)
    and the tax ``year`` (none: this one). ``part`` is a tile (``sold``,
    ``unsold``, ``income``, ``losses``), the "Turning long-term soon" card,
    a table's totals (``sold_table``; ``unsold_table`` in its ``view``) or
    one By holding row of Not sold yet (``unsold_holding``: an account's
    ``symbol``); none is the whole tab."""

    kind: Literal["tax_summary"]
    year: TaxYear | None = None
    account_id: UUID | None = None
    group: InvestmentGroup | None = None
    part: TaxPart | None = None
    view: Literal["holding", "lot", "losses"] | None = None
    symbol: Symbol | None = None


class SaleAnchor(AnchorBase):
    """One row of "Sold in <year>" (#1346, decisions 331 and 369): a
    disposition (a lot sold by a sell recorded in Purser, or the broker's
    closed lot), or a sell with no live disposition (``event_id``), and the
    tax year it was picked in."""

    kind: Literal["sale"]
    disposition_id: UUID | None = None
    event_id: UUID | None = None
    year: TaxYear | None = None

    @model_validator(mode="after")
    def _one(self) -> "SaleAnchor":
        if (self.disposition_id is None) == (self.event_id is None):
            raise ValueError("name a disposition_id or an event_id")
        return self


# Shares as a decimal string: one schema for a request and an answer (a
# Decimal field would split the anchor's OpenAPI schema in two).
def _some_shares(value: str) -> str:
    if not any(char in "123456789" for char in value):
        raise ValueError("shares must be greater than zero")
    return value


type Shares = Annotated[
    str,
    StringConstraints(pattern=r"^\d{1,14}(\.\d{1,10})?$"),
    AfterValidator(_some_shares),
]


class SellEstimatePiece(Input):
    """A piece of a sale the person names: a lot, or ``unallocated`` for
    shares outside every lot."""

    lot_id: UUID | Literal["unallocated"]
    quantity: Shares


class SellEstimateAnchor(AnchorBase):
    """A "What if I sell" scenario (#1347, decisions 331 and 371): a
    position, the shares and a method (none: the account's) or the lots
    named. The scenario, never a figure: Purser estimates again when the
    request is sent."""

    kind: Literal["sell_estimate"]
    position_id: UUID
    quantity: Shares
    method: Literal["fifo", "lifo", "hifo"] | None = None
    lots: list[SellEstimatePiece] | None = Field(default=None, min_length=1, max_length=50)

    @model_validator(mode="after")
    def _either(self) -> "SellEstimateAnchor":
        if self.method is not None and self.lots:
            raise ValueError("give a method or lots, not both")
        return self


class PageAnchor(AnchorBase):
    kind: Literal["page"]
    route: str
    title: str
    filters: dict[str, JsonValue] | None = None

    _local = field_validator("route")(instance_path)


type Anchor = Annotated[
    TransactionAnchor
    | AccountAnchor
    | BudgetAnchor
    | ScheduleAnchor
    | ChartAnchor
    | PageAnchor
    | FigureAnchor
    | BreakdownAnchor
    | HoldingAnchor
    | LotAnchor
    | AllocationAnchor
    | TaxSummaryAnchor
    | SaleAnchor
    | SellEstimateAnchor,
    Field(discriminator="kind"),
]


class CreateIn(Input):
    mode: Mode
    text: PersonText
    anchors: list[Anchor] = Field(min_length=1, max_length=20)
    view: View | None = None


class ReplyIn(Input):
    text: PersonText
    mode: Mode | None = None


class SeenIn(Input):
    answer_id: UUID


class ClaimIn(Input):
    claim_id: UUID


class ReleaseIn(ClaimIn):
    reason: SuggestionText | None = None


class ActivityIn(ClaimIn):
    text: ActivityText


class Ref(Input):
    kind: EntityKind
    id: UUID


class Change(Input):
    kind: EntityKind | Literal["payee"]
    id: UUID
    note: str = Field(max_length=200)


class AnswerIn(ClaimIn):
    text: AnswerText
    changes: list[Change] | None = Field(default=None, max_length=200)
    refs: list[Ref] | None = Field(default=None, max_length=50)
    suggested_change: SuggestionText | None = None
    outcome: Outcome = "answered"


class ReportedChange(Change):
    label: str | None
    not_found: bool
    answer_id: UUID


class ResolvedRef(Ref):
    label: str


class RequestPreview(BaseModel):
    id: UUID
    mode: Mode
    status: RequestStatus
    kinds: list[AnchorKind]
    created_at: datetime
    queued_at: datetime
    text_preview: str | None
    follow_up: bool


class CompactItem(RequestPreview):
    subject: str | None = Field(description="The first anchor's label, as in the conversation.")
    subject_more: int = Field(description="Number of additional anchors.")
    last_text: str | None = Field(description="First 120 characters of the latest message.")
    last_from: Literal["person", "agent"]
    last_own: bool = Field(description="Whether the reader wrote the latest message.")
    last_at: datetime


class HoldingPin(BaseModel):
    """A holding a pinned thread is about: one account's, or with no
    account the security across the accounts."""

    account_id: UUID | None
    symbol: str


class PanelItem(CompactItem):
    transaction_ids: list[UUID]
    holdings: list[HoldingPin] = []
    answered_at: datetime | None
    seen_at: datetime | None


class Entry(BaseModel):
    id: UUID
    seq: int
    at: datetime
    kind: EntryKind
    author_name: str | None
    text: str | None
    refs: list[ResolvedRef]
    suggested_change: str | None
    mode: Mode | None
    outcome: Outcome | None
    own: bool | None = Field(description="Whether the reader wrote this question or reply.")
    worked_seconds: int | None = Field(
        description="Seconds from the producing claim to the answer."
    )
    in_reply_to: UUID | None = Field(description="The message this answer's claim worked on.")


class RequestOut(RequestPreview):
    anchors: list[Anchor]
    view: View | None
    asker_name: str | None
    prompt: str | None
    prompt_version: str
    claim_id: UUID | None
    working_on: UUID | None = Field(description="The message the current claim is working on.")
    claimed_by: UUID | None
    claimed_at: datetime | None
    lease_until: datetime | None
    answered_at: datetime | None
    outcome: Outcome | None
    seen_at: datetime | None
    entries: list[Entry]


class Agent(BaseModel):
    state: Literal["never", "connected", "disconnected"]
    name: str
    icon_url: str | None
    last_heard_at: datetime | None
    token_name: str | None


class Summary(BaseModel):
    queued: int
    claimed: int
    answered_unseen: int
    agent: Agent


class StatusOut(BaseModel):
    id: UUID
    status: RequestStatus


class AgentActivityOut(StatusOut):
    lease_until: datetime


class AnswerOut(StatusOut):
    dropped_refs: list[Ref]


class ClearOut(BaseModel):
    cleared: int


class EntityKey(BaseModel):
    kind: str
    id: UUID


class Undo(BaseModel):
    tool: str
    arguments: dict[str, JsonValue]


class Record(BaseModel):
    """Audited change. The before and after values can include a transaction's
    cleared mark and a schedule's estimate_basis and payment_amount modes."""

    audit_id: UUID
    seq: int | None
    at: datetime
    entity_type: str
    entity_id: UUID | None
    action: str
    before: dict[str, JsonValue] | None
    after: dict[str, JsonValue] | None
    undo: Undo | None
    answer_id: UUID | None = Field(description="The answer this change belongs to, if any yet.")
    label: str | None = Field(description="The entity's reference label, when it can be resolved.")


class ChangesOut(BaseModel):
    reported: list[ReportedChange]
    record: list[Record]
    unreported: list[EntityKey]
    overlap: bool


class PanelChangesOut(ChangesOut):
    answer_record_counts: dict[UUID, int]
    active_record_count: int
    answer_changed: dict[UUID, int] = Field(description="Distinct changed entities per answer.")
    active_changed: int = Field(description="Distinct changed entities still awaiting an answer.")
    overlap_answers: list[UUID] = Field(
        description="Answers whose claims overlapped another request."
    )


class StartingQuestions(BaseModel):
    """Text the popover offers for a kind, per mode, to send or edit
    (decision 331): shipped beside the prompt templates."""

    question: list[str]
    change: list[str]
