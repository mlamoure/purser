"""Allocation: a security's asset mix (#1345, decisions 326 and 348).

A security's mix is its share of each of eight asset classes, in percent,
summing to exactly 100 (``security_mixes``, CHECKed). It is keyed by the
symbol as holdings carry it (``mix_key``), so a plan fund a feed names by a
description can be classified as well as a ticker.

Where a holding's mix comes from, in one order for every read (``mix_of``):

1. the mix the person or their agent stored, which always wins;
2. a symbol typed crypto (decision 239) is all crypto;
3. account cash is all cash (``ACCOUNT_CASH``; it is not a security);
4. anything else is Unclassified. Purser does not guess: a ticker does not
   say it is one company's stock or where the company is, and no provider
   is asked for a fund's mix.

The person writes a mix through ``PUT /investments/allocation/mix``, an agent
through ``set_symbol_settings(mix=...)``; both call ``set_mix`` (audited
``price.symbol_mix``).

The reads (decision 349): ``mix`` is a scope's mix on a day, over
``portfolio()``'s accounts, each line and each account's cash split into
class parts that add up exactly to it, with the location grid by tax type
and by account group (``GET /investments/allocation``, MCP ``asset_mix``).

A target (decision 373): the person's own asset mix for a scope, all
investment accounts, an account group or one investment account
(``target_mixes``, one per scope, no scope inheriting another's), written
by ``set_target`` (``PUT /investments/allocation/target``, MCP
``set_target_mix``; audited ``allocation.target_mix``). The mix read for
exactly that scope carries it and each class's drift from it, in points and
in dollars (``with_target``). Purser shows the drift and never says what to
do about it.
"""

import dataclasses
import re
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Literal

from sqlalchemy import Date, and_, case, exists, func, literal, or_, select, text, true
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import ColumnElement

from purser import audit, clock, networth
from purser.core.holdings import SYMBOL_PATTERN
from purser.holdings.providers import CRYPTO
from purser.holdings.service import origin_of
from purser.ledger.errors import LedgerError, NotFoundError
from purser.models import (
    Account,
    ApiToken,
    HoldingsSnapshot,
    SecurityMix,
    SecuritySetting,
    TargetMix,
)

AssetClass = Literal[
    "us_stocks",
    "international_stocks",
    "bonds",
    "cash",
    "real_estate",
    "commodities",
    "crypto",
    "other",
]
# The eight classes, in display order (the columns of ``security_mixes``).
CLASSES: tuple[AssetClass, ...] = (
    "us_stocks",
    "international_stocks",
    "bonds",
    "cash",
    "real_estate",
    "commodities",
    "crypto",
    "other",
)
# The reads' ninth key: a holding whose mix Purser does not know. Never stored.
UNCLASSIFIED = "unclassified"
# Each class's name as the pages and the agent's facts give it.
ASSET_CLASS_NAMES = {
    "us_stocks": "US stocks",
    "international_stocks": "International stocks",
    "bonds": "Bonds",
    "cash": "Cash",
    "real_estate": "Real estate",
    "commodities": "Commodities",
    "crypto": "Crypto",
    "other": "Other",
    UNCLASSIFIED: "Unclassified",
}

HUNDRED = Decimal(100)
QUANTUM = Decimal("0.0001")  # a weight's and a part's places (NUMERIC(7,4), NUMERIC(20,4))
CENT = Decimal("0.01")  # the MCP answer's places
_WHITESPACE = " \t\n\r\x0b\x0c"
_TICKER = re.compile(SYMBOL_PATTERN)

Source = Literal["set", "crypto", "cash"]

# Where a session keeps the mixes it has read for the agent's anchors (the
# ``allocation`` kind's memo, decision 349); a write of a mix drops them.
MIX_READS = "allocation.mix_reads"


# ---------------------------------------------------------------------------
# The key
# ---------------------------------------------------------------------------


def mix_key(symbol: str) -> str:
    """The key a holding's symbol has in ``security_mixes``, a rule of its
    own: ASCII whitespace stripped (only ASCII, so the SQL in
    ``mix_key_sql`` can apply the same rule); then upper-cased and, when that
    reads as a ticker (``SYMBOL_PATTERN``), the upper-cased form; otherwise
    the stripped text as sent (a description). ``symbol_of`` strips any
    whitespace, so a symbol ending in a non-ASCII space (``"VTI\\xa0"``)
    prices as ``VTI`` but keys its mix as sent."""
    stripped = symbol.strip(_WHITESPACE)
    upper = stripped.upper()
    return upper if _TICKER.match(upper) else stripped


def mix_key_sql(column: Any) -> ColumnElement[str]:
    """``mix_key`` in SQL, for reads that join holdings to mixes (pinned to
    the Python rule by tests/test_allocation_mix.py). Postgres' ``upper``
    maps one character to one, so a symbol Python upper-cases into more
    characters (``ß``) keys differently here; no feed has sent one."""
    stripped = func.btrim(column, _WHITESPACE)
    upper = func.upper(stripped)
    return case((upper.regexp_match(SYMBOL_PATTERN), upper), else_=stripped)


# ---------------------------------------------------------------------------
# Where a mix comes from
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Mix:
    """A holding's mix: its non-zero weights by class (``unclassified`` when
    Purser does not know it), where it came from (None: Unclassified) and,
    for a stored mix, who set it (``manual`` or ``agent``)."""

    weights: dict[str, Decimal] = field(default_factory=dict)
    source: Source | None = None
    origin: str | None = None


ACCOUNT_CASH = Mix({"cash": HUNDRED}, "cash")
_CRYPTO = Mix({"crypto": HUNDRED}, "crypto")
_UNCLASSIFIED = Mix({UNCLASSIFIED: HUNDRED}, None)


def weights_of(row: SecurityMix | TargetMix) -> dict[str, Decimal]:
    """A stored mix's non-zero weights, in class order."""
    return {c: getattr(row, c) for c in CLASSES if getattr(row, c)}


def mixes(session: Session) -> dict[str, SecurityMix]:
    """Every stored mix by its key (one statement)."""
    return {m.symbol: m for m in session.execute(select(SecurityMix)).scalars()}


def crypto_keys(session: Session) -> frozenset[str]:
    """The keys of the symbols typed crypto (decision 239), matched through
    ``mix_key`` like every other read, so a feed's ``btc-usd`` is the
    ``BTC-USD`` typed crypto (one statement)."""
    return frozenset(
        mix_key(symbol)
        for symbol in session.execute(
            select(SecuritySetting.symbol).where(SecuritySetting.kind == CRYPTO)
        ).scalars()
    )


def mix_of(key: str, stored: Mapping[str, SecurityMix], crypto: frozenset[str]) -> Mix:
    """A holding's mix, in the order of decision 348: its stored mix, then
    a crypto symbol, else Unclassified. ``key`` is ``mix_key(symbol)``.
    Account cash is ``ACCOUNT_CASH``, which no symbol is."""
    row = stored.get(key)
    if row is not None:
        return Mix(weights_of(row), "set", row.origin)
    if key in crypto:
        return _CRYPTO
    return _UNCLASSIFIED


def split_parts(
    value: Decimal, weights: Mapping[str, Decimal], *, quantum: Decimal = QUANTUM
) -> dict[str, Decimal]:
    """``value`` split by ``weights`` (percent, summing to 100) into parts
    of ``quantum`` (four places; shares split at theirs) that add up to it
    exactly: each part is rounded down, and the quanta left over go one each
    to the largest remainders (a tie to the class listed first)."""
    units = int((value.quantize(quantum) / quantum).to_integral_value())
    exact = {c: Fraction(units) * Fraction(w) / 100 for c, w in weights.items()}
    floors = {c: x.numerator // x.denominator for c, x in exact.items()}
    left = units - sum(floors.values())
    order = sorted(exact, key=lambda c: -(exact[c] - floors[c]))
    for c in order[:left]:
        floors[c] += 1
    return {c: Decimal(floors[c]) * quantum for c in weights}


# ---------------------------------------------------------------------------
# The write
# ---------------------------------------------------------------------------


def _plain(value: Decimal) -> str:
    return format(value.quantize(QUANTUM), "f")


def _percent(total: Decimal) -> str:
    return f"{total.normalize():f}%"


def view(row: SecurityMix | TargetMix | None) -> dict[str, str] | None:
    """A stored mix as answers spell it: each non-zero class's percent as a
    four-place string, in class order; None without one."""
    if row is None:
        return None
    return {c: _plain(w) for c, w in weights_of(row).items()}


def parse(mix: Mapping[str, Any]) -> dict[str, Decimal]:
    """A mix as a caller sent it (strings or decimals by class) as decimals.
    An unknown class or a figure that is not a number is a LedgerError."""
    out: dict[str, Decimal] = {}
    for cls, raw in mix.items():
        if cls not in CLASSES:
            raise LedgerError(f"unknown asset class {cls!r}: one of {', '.join(CLASSES)}")
        try:
            value = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
        except InvalidOperation:
            raise LedgerError(f"the {cls} share {raw!r} is not a number") from None
        if not value.is_finite():
            raise LedgerError(f"the {cls} share {raw!r} is not a number")
        out[cls] = value
    return out


def _checked(mix: Mapping[str, Decimal]) -> dict[str, Decimal]:
    """Each class's share to four places, or a LedgerError: at most four
    decimal places, adding up to exactly 100, each between 0 and 100."""
    for cls, value in mix.items():
        try:
            places = value.quantize(QUANTUM)
        except InvalidOperation:  # too many digits for four places: far past 100
            raise LedgerError(f"the {cls} share must be between 0 and 100") from None
        if value != places:
            raise LedgerError(f"the {cls} share has more than 4 decimal places")
    total = sum(mix.values(), Decimal(0))
    if total != HUNDRED:
        raise LedgerError(f"the shares add up to {_percent(total)}, not 100%")
    for cls, value in mix.items():
        if not Decimal(0) <= value <= HUNDRED:
            raise LedgerError(f"the {cls} share must be between 0 and 100")
    return {c: mix.get(c, Decimal(0)).quantize(QUANTUM) for c in CLASSES}


def _audited(row: SecurityMix | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {"symbol": row.symbol, "mix": view(row), "origin": row.origin}


def set_mix(
    session: Session,
    *,
    symbol: str,
    mix: Mapping[str, Decimal] | Mapping[AssetClass, Decimal] | None,
    token: ApiToken | None,
) -> SecurityMix | None:
    """Set a security's mix (decision 348), keyed by ``mix_key(symbol)``:
    each class's percent (a class left out is 0), at most four places,
    adding up to exactly 100. None clears it: the holding is Unclassified
    again. ``origin`` is who wrote it (decision 24: a browser session is
    ``manual``, any other token ``agent``). Audited ``price.symbol_mix``,
    with nothing written when nothing changes. Returns the row (None when
    cleared)."""
    key = mix_key(symbol)
    if not key:
        raise LedgerError("symbol is empty")
    session.info.pop(MIX_READS, None)
    weights = _checked({str(c): w for c, w in mix.items()}) if mix is not None else None
    row = session.get(SecurityMix, key, with_for_update=True)
    before = _audited(row)
    origin = origin_of(token)
    if weights is None:
        if row is None:
            return None
        session.delete(row)
        after = None
        result = None
    else:
        if (
            row is not None
            and row.origin == origin
            and weights_of(row) == {c: w for c, w in weights.items() if w}
        ):
            return row
        if row is None:
            row = SecurityMix(symbol=key)
            session.add(row)
        for cls, weight in weights.items():
            setattr(row, cls, weight)
        row.origin = origin
        row.updated_at = datetime.now(UTC)
        after = _audited(row)
        result = row
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="price.symbol_mix",
        entity_type="price",
        before=before,
        after=after,
    )
    session.flush()
    return result


# ---------------------------------------------------------------------------
# The read: a scope's mix on a day (decision 349)
# ---------------------------------------------------------------------------

_SHARE = Decimal("0.1")  # a share's places: percent to one place
# The location grid's columns, in display order.
LOCATION_COLUMNS: dict[str, tuple[str, ...]] = {
    "tax_treatment": ("taxable", "tax_deferred", "tax_free"),
    "group": ("brokerage", "retirement", "other"),
}


@dataclass(frozen=True)
class HeldLine:
    """A holdings line as the mix reads it: its symbol as held, its name,
    its value (None: no value, which adds nothing) and the sale's cash
    inside that value that has not landed yet (decision 104), which the mix
    counts as cash, on a line with no value too (#1389)."""

    symbol: str
    name: str | None
    value: Decimal | None
    in_transit: Decimal | None = None


@dataclass(frozen=True)
class Holder:
    """An account as the mix reads it: where it sits, its cash and lines."""

    account_id: uuid.UUID
    tax_treatment: str
    group: str
    cash: Decimal
    lines: list[HeldLine]


@dataclass(frozen=True)
class MixPart:
    """A security's value counted in one class, summed over the accounts
    holding it, or the scope's account cash (``symbol`` None, source
    ``cash``). ``weight``: the percent of the security counted here;
    ``share``: of the scope's total; ``account_id``: its one holder, else
    None."""

    symbol: str | None
    name: str | None
    value: Decimal
    share: Decimal | None
    weight: Decimal
    source: Source | None
    origin: str | None
    account_id: uuid.UUID | None


@dataclass(frozen=True)
class MixClass:
    """One class of the mix: its value, its share of the total, its share
    of the positive classes' sum (``bar_share``, None for a class that is
    not positive), the parts behind it, largest first, and its drift from
    the scope's target when there is one. A class the target names that
    nothing is in has value 0 and no parts."""

    asset_class: str
    value: Decimal
    share: Decimal | None
    bar_share: Decimal | None
    holdings: int
    parts: list[MixPart]
    # With a target for the scope (decision 373; None without one, and on
    # Unclassified): the target's share at one place, as shares are shown;
    # the drift in points, the shown share less the shown target; and in
    # dollars, the value less the target's share of the total.
    target_share: Decimal | None = None
    drift_points: Decimal | None = None
    drift_value: Decimal | None = None


@dataclass(frozen=True)
class UnclassifiedSymbol:
    symbol: str
    name: str | None
    value: Decimal


@dataclass(frozen=True)
class Unclassified:
    """What Purser does not know the mix of: its value, its share of the
    total and its symbols, largest first."""

    value: Decimal
    share: Decimal | None
    symbols: list[UnclassifiedSymbol]


@dataclass(frozen=True)
class LocationCell:
    key: str
    value: Decimal
    share_of_class: Decimal | None


@dataclass(frozen=True)
class LocationRow:
    asset_class: str
    cells: list[LocationCell]


@dataclass(frozen=True)
class LocationTotal:
    key: str
    value: Decimal


@dataclass(frozen=True)
class Location:
    """Where each class sits: a row per class of the mix with a cell per
    tax type (``tax_treatment``) and per account group (``group``), and the
    columns' totals, which are their accounts' totals."""

    tax_treatment: list[LocationRow]
    group: list[LocationRow]
    totals: dict[str, list[LocationTotal]]


@dataclass(frozen=True)
class Target:
    """A scope's target (decision 373): the scope's keys (both None: all
    investment accounts), every class's percent to four places, who set it
    and when."""

    account_id: uuid.UUID | None
    group: str | None
    weights: dict[str, Decimal]
    origin: str
    updated_at: datetime | None

    @classmethod
    def of(cls, row: TargetMix) -> "Target":
        return cls(
            account_id=row.account_id,
            group=row.investment_group,
            weights={c: getattr(row, c) for c in CLASSES},
            origin=row.origin,
            updated_at=row.updated_at,
        )


@dataclass(frozen=True)
class AssetMix:
    as_of: date
    total: Decimal
    classes: list[MixClass]
    unclassified: Unclassified
    location: Location
    target: Target | None = None  # the scope's own target (decision 373)


def _share(part: Decimal, whole: Decimal) -> Decimal | None:
    """``part`` as a percent of ``whole`` to one place; None when ``whole``
    is not positive."""
    if whole <= 0:
        return None
    return (part / whole * HUNDRED).quantize(_SHARE)


def mix(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    group: str | None = None,
    tax_treatment: str | None = None,
    as_of: date | None = None,
    quantum: Decimal = QUANTUM,
) -> AssetMix:
    """The scope's asset mix on ``as_of`` (today when None): the accounts
    and figures of ``portfolio()`` for the same scope and day, so its total
    is the Holdings tab's, each line split by its mix (``mix_of``) and each
    account's cash, a sale's cash in transit included, counted as cash.
    Today's mixes count a past day's holdings. The scope is checked as the
    performance read checks it (``performance.scope_of``): an unknown
    account is a NotFoundError, an account that is no investment account or
    one given with a group or tax type a LedgerError. ``quantum``: the
    places every amount is rounded to (``CENT`` for the MCP answer), with
    every set still adding up. Today, with a target for exactly this scope
    (not a tax type, which never has one), ``with_target`` adds the drift; a
    past day has none, since only today's target is kept."""
    from purser.holdings.portfolio import portfolio
    from purser.investments.performance import scope_of

    if account_id is not None:
        scope_of(session, account_id=account_id, group=group, tax_treatment=tax_treatment)
    held = portfolio(
        session, account_id=account_id, group=group, tax_treatment=tax_treatment, as_of=as_of
    )
    # A target is today's: a tax type has none, nor has a past day (no target
    # history is kept); any other scope today has its own or none.
    today = as_of is None or as_of == clock.ledger_today()
    target = (
        target_of(session, account_id=account_id, group=group)
        if tax_treatment is None and today
        else None
    )
    holders = [
        Holder(
            account_id=a.account_id,
            tax_treatment=a.tax_treatment,
            group=a.investment_group,
            cash=a.summary.cash,
            lines=[
                HeldLine(pl.line.symbol, pl.line.name, pl.line.market_value, pl.line.in_transit)
                for pl in a.lines
            ],
        )
        for a in held.accounts
    ]
    answer = assemble(
        holders,
        as_of=held.as_of,
        stored=mixes(session),
        crypto=crypto_keys(session),
        quantum=quantum,
    )
    return with_target(answer, target, quantum=quantum) if target is not None else answer


def _round_summing(values: list[Decimal], target: Decimal, quantum: Decimal) -> list[Decimal]:
    """``values`` rounded to ``quantum`` so that they add up to ``target``
    (a rounding of their sum to ``quantum``): each rounded down, and the
    quanta left over one each to the largest remainders (a tie to the one
    listed first)."""
    exact = [Fraction(v) / Fraction(quantum) for v in values]
    floors = [x.numerator // x.denominator for x in exact]
    left = int(target / quantum) - sum(floors)
    order = sorted(range(len(values)), key=lambda i: -(exact[i] - floors[i]))
    for i in order[:left]:
        floors[i] += 1
    return [Decimal(f) * quantum for f in floors]


def assemble(
    holders: Sequence[Holder],
    *,
    as_of: date,
    stored: Mapping[str, SecurityMix],
    crypto: frozenset[str],
    quantum: Decimal = QUANTUM,
) -> AssetMix:
    """The mix of ``holders`` (no I/O). Each line's value less its cash in
    transit is split into class parts by ``split_parts``, so its parts add
    up to it exactly; an account's cash and every line's cash in transit
    are its one cash part, ``ACCOUNT_CASH``. Then, for ``quantum`` coarser
    than four places, the accounts' totals are rounded to add up to the
    rounded total, and each account's parts to add up to its rounded total
    (largest remainder both times), so the classes, each class's parts and
    the grid's rows and columns all add up in the answer's places. A
    security's parts are summed across lines and accounts, keyed by the
    symbol as held. The classes come in ``CLASSES`` order, Unclassified
    last, each that has a part."""
    order = (*CLASSES, UNCLASSIFIED)
    sources: dict[str | None, Mix] = {None: ACCOUNT_CASH}
    names: dict[str, str | None] = {}
    # Per account: (class, part key: a symbol, or None for account cash) -> value.
    atoms: list[tuple[Holder, dict[tuple[str, str | None], Decimal]]] = []
    for holder in holders:
        own: dict[tuple[str, str | None], Decimal] = defaultdict(Decimal)
        cash = holder.cash
        for line in holder.lines:
            # Cash in transit is cash, even on a line whose shares have no
            # value (#1389); those shares add nothing.
            transit = line.in_transit or Decimal(0)
            cash += transit
            if line.value is None:
                continue
            shares = line.value - transit
            if not shares:
                continue
            found = sources.setdefault(line.symbol, mix_of(mix_key(line.symbol), stored, crypto))
            if line.name and not names.get(line.symbol):
                names[line.symbol] = line.name
            for cls, part in split_parts(shares, found.weights).items():
                own[(cls, line.symbol)] += part
        if cash:
            own[("cash", None)] += cash
        atoms.append((holder, own))

    exact_totals = [sum(own.values(), Decimal(0)) for _h, own in atoms]
    total = sum(exact_totals, Decimal(0)).quantize(quantum)
    account_totals = _round_summing(exact_totals, total, quantum)
    values: dict[str, dict[str | None, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    holders_of: dict[tuple[str, str | None], set[uuid.UUID]] = defaultdict(set)
    cells: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
    column_totals: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for (holder, own), account_total in zip(atoms, account_totals, strict=True):
        keys = list(own)
        rounded = _round_summing([own[k] for k in keys], account_total, quantum)
        for (cls, key), value in zip(keys, rounded, strict=True):
            values[cls][key] += value
            holders_of[(cls, key)].add(holder.account_id)
            cells[("tax_treatment", cls, holder.tax_treatment)] += value
            cells[("group", cls, holder.group)] += value
        column_totals[("tax_treatment", holder.tax_treatment)] += account_total
        column_totals[("group", holder.group)] += account_total
    present = [c for c in order if c in values]
    class_values = {c: sum(values[c].values(), Decimal(0)) for c in present}
    positive = sum((v for v in class_values.values() if v > 0), Decimal(0))
    classes = []
    for cls in present:
        parts = []
        for key, value in values[cls].items():
            source = sources[key]
            held_by = holders_of[(cls, key)]
            parts.append(
                MixPart(
                    symbol=key,
                    name=names.get(key) if key is not None else None,
                    value=value,
                    share=_share(value, total),
                    weight=source.weights[cls].quantize(QUANTUM),
                    source=source.source,
                    origin=source.origin,
                    account_id=next(iter(held_by)) if len(held_by) == 1 else None,
                )
            )
        parts.sort(key=lambda p: (-p.value, p.symbol or ""))
        value = class_values[cls]
        classes.append(
            MixClass(
                asset_class=cls,
                value=value,
                share=_share(value, total),
                bar_share=_share(value, positive) if value > 0 else None,
                holdings=len(parts),
                parts=parts,
            )
        )

    unclassified_value = class_values.get(UNCLASSIFIED, Decimal(0))
    unclassified = Unclassified(
        value=unclassified_value,
        share=_share(unclassified_value, total),
        symbols=[
            UnclassifiedSymbol(p.symbol, p.name, p.value)
            for c in classes
            if c.asset_class == UNCLASSIFIED
            for p in c.parts
            if p.symbol is not None
        ],
    )

    def rows(by: str) -> list[LocationRow]:
        return [
            LocationRow(
                asset_class=c.asset_class,
                cells=[
                    LocationCell(
                        key=key,
                        value=cells[(by, c.asset_class, key)],
                        share_of_class=(
                            cells[(by, c.asset_class, key)] / c.value * HUNDRED
                        ).quantize(_SHARE)
                        if c.value
                        else None,
                    )
                    for key in LOCATION_COLUMNS[by]
                ],
            )
            for c in classes
        ]

    location = Location(
        tax_treatment=rows("tax_treatment"),
        group=rows("group"),
        totals={
            by: [LocationTotal(key, column_totals[(by, key)]) for key in keys]
            for by, keys in LOCATION_COLUMNS.items()
        },
    )
    return AssetMix(
        as_of=as_of, total=total, classes=classes, unclassified=unclassified, location=location
    )


# ---------------------------------------------------------------------------
# A target mix per scope and the drift from it (decision 373)
# ---------------------------------------------------------------------------


def with_target(answer: AssetMix, target: Target, *, quantum: Decimal = QUANTUM) -> AssetMix:
    """``answer`` with ``target`` (no I/O): every class the target names is
    listed, one nothing is in at value 0 with no parts (it stays out of the
    location grid, which is the classes with a value), and every class but
    Unclassified carries its target share (one place), its drift in points
    (the shown share less the shown target) and in dollars (its value less
    its target value: the total times the target percent, rounded to
    ``quantum`` by largest remainder so the target values add up to the
    total). Unclassified has no target, so the drifts in dollars and its
    value add up to 0. A total that is not positive has no drift."""
    present = {c.asset_class: c for c in answer.classes}
    total = answer.total
    target_values: dict[str, Decimal] = {}
    if total > 0:
        exact = [total * target.weights.get(c, Decimal(0)) / HUNDRED for c in CLASSES]
        target_values = dict(zip(CLASSES, _round_summing(exact, total, quantum), strict=True))
    classes = []
    for cls in (*CLASSES, UNCLASSIFIED):
        weight = target.weights.get(cls, Decimal(0))
        found = present.get(cls)
        if found is None:
            if not weight:
                continue
            found = MixClass(
                asset_class=cls,
                value=Decimal(0).quantize(quantum),
                share=_share(Decimal(0), total),
                bar_share=None,
                holdings=0,
                parts=[],
            )
        if cls == UNCLASSIFIED:
            classes.append(found)
            continue
        target_share = weight.quantize(_SHARE)
        classes.append(
            dataclasses.replace(
                found,
                target_share=target_share,
                drift_points=found.share - target_share if found.share is not None else None,
                drift_value=found.value - target_values[cls] if target_values else None,
            )
        )
    return dataclasses.replace(answer, classes=classes, target=target)


def scope_key(account_id: uuid.UUID | None, group: str | None) -> str:
    """A target's scope as answers and the audit name it: ``all``,
    ``group:<group>`` or ``account:<id>``."""
    if account_id is not None:
        return f"account:{account_id}"
    if group is not None:
        return f"group:{group}"
    return "all"


def _target_row(
    session: Session, account_id: uuid.UUID | None, group: str | None
) -> TargetMix | None:
    return session.execute(
        select(TargetMix).where(
            TargetMix.account_id == account_id
            if account_id is not None
            else TargetMix.account_id.is_(None),
            TargetMix.investment_group == group
            if group is not None
            else TargetMix.investment_group.is_(None),
        )
    ).scalar_one_or_none()


def target_of(
    session: Session, *, account_id: uuid.UUID | None = None, group: str | None = None
) -> Target | None:
    """The target for exactly this scope (both None: all investment
    accounts), or None. No scope inherits another's (one statement)."""
    row = _target_row(session, account_id, group)
    return Target.of(row) if row is not None else None


def _audited_target(row: TargetMix | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "scope": scope_key(row.account_id, row.investment_group),
        "mix": view(row),
        "origin": row.origin,
    }


def set_target(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    group: str | None = None,
    mix: Mapping[str, Decimal] | Mapping[AssetClass, Decimal] | None,
    token: ApiToken | None,
) -> TargetMix | None:
    """Set the person's target for a scope (decision 373): all investment
    accounts (no key), an account group, or one open investment account.
    The rules are ``set_mix``'s: a class left out is 0, at most four places,
    adding up to exactly 100; None clears it. A per-scope advisory lock
    comes first, so two first writes to one scope run one after the other
    and the audit's ``before`` is always the row a write replaced (the
    unique index is only the backstop). Audited ``allocation.target_mix``,
    nothing written when nothing changes. Returns the row (None when
    cleared)."""
    from purser.ledger.accounts import INVESTMENT_GROUPS

    if account_id is not None and group is not None:
        raise LedgerError("an account is its own scope: leave out group")
    if group is not None and group not in INVESTMENT_GROUPS:
        raise LedgerError(f"group must be one of {', '.join(INVESTMENT_GROUPS)}")
    if account_id is not None:
        account = session.get(Account, account_id)
        if account is None:
            raise NotFoundError("account not found")
        if account.type != "brokerage":
            raise LedgerError("not an investment account")
        if account.closed_at is not None:
            raise LedgerError(f"account {account.path} is closed (read-only)")
    weights = _checked({str(c): w for c, w in mix.items()}) if mix is not None else None
    session.info.pop(MIX_READS, None)
    scope = str(account_id) if account_id is not None else group or "all"
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"target_mix:{scope}"}
    )
    row = _target_row(session, account_id, group)
    before = _audited_target(row)
    origin = origin_of(token)
    if weights is None:
        if row is None:
            return None
        session.delete(row)
        after = None
        result = None
    else:
        if (
            row is not None
            and row.origin == origin
            and weights_of(row) == {c: w for c, w in weights.items() if w}
        ):
            return row
        if row is None:
            row = TargetMix(account_id=account_id, investment_group=group)
            session.add(row)
        for cls, weight in weights.items():
            setattr(row, cls, weight)
        row.origin = origin
        row.updated_at = datetime.now(UTC)
        after = _audited_target(row)
        result = row
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="allocation.target_mix",
        entity_type="target_mix",
        before=before,
        after=after,
    )
    session.flush()
    return result


# ---------------------------------------------------------------------------
# The read: a scope's mix over time (decision 349)
# ---------------------------------------------------------------------------

# Every surface built on ``history`` says this: each security's current mix is
# applied to every past day, since one mix is stored per security (decision 348).
TODAYS_MIXES = "today's mixes applied to past holdings"


@dataclass(frozen=True)
class PointClass:
    """One class on one day: its value, its share of the day's total and its
    share of the positive classes' sum (``bar_share``, None for a class that
    is not positive)."""

    asset_class: str
    value: Decimal
    share: Decimal | None
    bar_share: Decimal | None


@dataclass(frozen=True)
class MixPoint:
    """A day of the mix: the scope's value that day (the Performance chart's
    value) and each class with a value, in class order, Unclassified last."""

    on: date
    total: Decimal
    classes: list[PointClass]


@dataclass(frozen=True)
class MixHistory:
    """The mix over a period: the days it covers (``opening`` is the day
    before ``start``, the chart's first point), where a period asked from
    before the scope had a value was clamped from, the points, and each
    class's share on the last day (the legend)."""

    start: date
    end: date
    opening: date
    clamped_from: date | None
    points: list[MixPoint]
    end_shares: dict[str, Decimal | None]


def _set_classes(
    session: Session,
    account_ids: list[uuid.UUID],
    opening: date,
    last: date,
    days: list[date] | None,
) -> dict[uuid.UUID, list[tuple[date, dict[str, int]]]]:
    """Per account, each holdings set's value by class (in ``_fine`` units), oldest first: the
    sets from the one in effect on ``opening`` through ``last``, or with
    ``days`` only the sets in effect on one of them. Each row is valued as
    net worth values a set (``networth._row_market_value``), keyed by
    ``mix_key_sql`` to its stored mix and its crypto type, and summed into
    its classes by weight; a sale's cash in transit counts as cash. One
    statement."""
    if not account_ids:
        return {}
    h = aliased(HoldingsSnapshot, name="h")
    s = aliased(HoldingsSnapshot, name="s")
    # A sale's cash still in transit sits inside its row's value (decision
    # 104) and counts as cash, as ``mix`` counts it; the rest is the shares'.
    # A row whose shares have no value (no close) is worth that cash alone
    # (``_row_market_value``, #1389): its shares' part is 0.
    row_value = networth._row_market_value(h)
    in_transit = func.coalesce(h.in_transit, 0)
    value = (row_value - in_transit).label("value")
    transit = in_transit.label("transit")
    if days is not None:
        # The sets in effect on a sample day: per account and day, the
        # greatest as_of on or before it (a backward scan of the
        # (account_id, as_of) index), then each set's rows from the same
        # index. OFFSET 0 keeps the rows a lateral lookup per set rather
        # than a scan of every account's rows.
        ids = (
            func.unnest(literal(account_ids, ARRAY(UUID(as_uuid=True))))
            .table_valued("id")
            .render_derived(name="ids")
        )
        on = func.unnest(literal(days, ARRAY(Date))).table_valued("day").render_derived(name="days")
        in_effect = (
            select(func.max(s.as_of))
            .where(s.account_id == ids.c.id, s.as_of <= on.c.day)
            .scalar_subquery()
        )
        sets = (
            select(ids.c.id.label("account_id"), in_effect.label("as_of"))
            .select_from(ids.join(on, true()))
            .distinct()
            .cte("mix_sets")
        )
        rows_of = (
            select(h.symbol, value, transit)
            .where(h.account_id == sets.c.account_id, h.as_of == sets.c.as_of)
            .offset(0)
            .lateral("set_rows")
        )
        held = select(
            sets.c.account_id,
            sets.c.as_of,
            rows_of.c.symbol,
            rows_of.c.value,
            rows_of.c.transit,
        ).select_from(sets.join(rows_of, true()))
    else:
        # Every set, from the one in effect on the opening through the last day.
        floors = (
            select(s.account_id.label("account_id"), func.max(s.as_of).label("floor"))
            .where(s.account_id.in_(account_ids), s.as_of <= opening)
            .group_by(s.account_id)
            .cte("mix_floors")
        )
        held = (
            select(h.account_id, h.as_of, h.symbol, value, transit)
            .outerjoin(floors, floors.c.account_id == h.account_id)
            .where(
                h.account_id.in_(account_ids),
                h.as_of <= last,
                or_(floors.c.floor.is_(None), h.as_of >= floors.c.floor),
            )
        )
    rows_held = held.subquery("held")
    crypto = (
        select(mix_key_sql(SecuritySetting.symbol).label("key"))
        .where(SecuritySetting.kind == CRYPTO)
        .cte("crypto_keys")
    )
    # A row's mix, looked up by its symbol in a lateral subquery, which
    # Postgres memoizes by symbol: the key is worked out once per symbol,
    # not once per row.
    m = aliased(SecurityMix, name="m")
    key = mix_key_sql(rows_held.c.symbol)
    one = select(literal(1).label("one")).subquery("one")
    mix_row = (
        select(
            *(getattr(m, c) for c in CLASSES),
            m.symbol.label("mixed"),
            exists().where(crypto.c.key == key).correlate(rows_held).label("is_crypto"),
        )
        .select_from(one.outerjoin(m, m.symbol == key))
        .lateral("mix_row")
    )
    # Each class's value times its weight (a percent: 100 times the value
    # counted), then the crypto rows with no mix and the rows with neither
    # (Unclassified) at their value. A row with no value (no close) adds
    # nothing, as it adds nothing to its set's value.
    unmixed = mix_row.c.mixed.is_(None)
    rows = session.execute(
        select(
            rows_held.c.account_id,
            rows_held.c.as_of,
            *(func.sum(rows_held.c.value * getattr(mix_row.c, c)) for c in CLASSES),
            func.sum(rows_held.c.value).filter(and_(unmixed, mix_row.c.is_crypto)),
            func.sum(rows_held.c.value).filter(and_(unmixed, ~mix_row.c.is_crypto)),
            func.sum(rows_held.c.transit),
        )
        .select_from(rows_held.join(mix_row, true()))
        .group_by(rows_held.c.account_id, rows_held.c.as_of)
        .order_by(rows_held.c.account_id, rows_held.c.as_of)
    )
    out: dict[uuid.UUID, list[tuple[date, dict[str, int]]]] = defaultdict(list)
    for account_id, as_of, *sums in rows:
        by_class: dict[str, int] = defaultdict(int)
        for cls, weighted in zip(CLASSES, sums, strict=False):
            if weighted:
                by_class[cls] += _fine(Decimal(weighted).scaleb(-2))  # a percent
        crypto_extra, unclassified, in_transit = sums[len(CLASSES) :]
        if crypto_extra:
            by_class["crypto"] += _fine(Decimal(crypto_extra))
        if unclassified:
            by_class[UNCLASSIFIED] += _fine(Decimal(unclassified))
        if in_transit:
            by_class["cash"] += _fine(Decimal(in_transit))
        out[account_id].append((as_of, dict(by_class)))
    return out


# The history adds money up in integer units of 10^-10: a value of four
# places times a weight of four places, over 100, is exact there.
_FINE_PLACES = 10
_PER_QUANTUM = 10**6  # fine units in a ten-thousandth


def _fine(value: Decimal) -> int:
    return int(value.scaleb(_FINE_PLACES))


def _point(on: date, fine: Mapping[str, int]) -> MixPoint:
    """A day from its classes in fine units: each to four places, the
    ten-thousandths left over going to the largest remainders (a tie to the
    class listed first), so they add up to the day's total, which sets and
    postings make exact at four places."""
    order = [c for c in (*CLASSES, UNCLASSIFIED) if fine.get(c)]
    units = round(Fraction(sum(fine[c] for c in order), _PER_QUANTUM))
    floors = {c: fine[c] // _PER_QUANTUM for c in order}
    left = units - sum(floors.values())
    for c in sorted(order, key=lambda c: -(fine[c] % _PER_QUANTUM))[:left]:
        floors[c] += 1
    rounded = {c: Decimal(floors[c]).scaleb(-4) for c in order if floors[c]}
    total = Decimal(units).scaleb(-4)
    positive = sum((v for v in rounded.values() if v > 0), Decimal(0))
    return MixPoint(
        on=on,
        total=total,
        classes=[
            PointClass(
                asset_class=c,
                value=v,
                share=_share(v, total),
                bar_share=_share(v, positive) if v > 0 else None,
            )
            for c, v in rounded.items()
        ],
    )


def history(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    group: str | None = None,
    tax_treatment: str | None = None,
    period: str | None = "1y",
    start: date | None = None,
    end: date | None = None,
    daily: bool = False,
) -> MixHistory:
    """The scope's mix over a period, applying today's mixes to past holdings
    (``TODAYS_MIXES``): on each day, each account in scope that day (from its
    start day to the day before its close date, decision 342) counts its
    holdings set in effect, split into classes by each row's mix, plus its
    register cash as cash, so a day's classes add up to the Performance
    chart's value that day. The accounts, the period and its clamping are
    ``performance.compute``'s; the days are its chart's (at most
    ``CHART_MAX_POINTS``), or every day with ``daily``. A fixed number of
    statements whatever the period's length; no flows are read."""
    from purser.core import sampling
    from purser.investments import performance
    from purser.investments import series as inv

    today = clock.ledger_today()
    end = end or today
    if end > today:
        raise LedgerError("end cannot be after today")
    scope = performance.scope_of(
        session, account_id=account_id, group=group, tax_treatment=tax_treatment
    )
    accounts = scope.accounts
    ids = [a.id for a in accounts]
    starts = inv.start_days(session, ids)
    closes = {
        a.id: clock.ledger_date(a.closed_at) if a.closed_at is not None else None for a in accounts
    }
    first_value = min(starts.values()) if starts else None
    if start is not None:
        opening = start - timedelta(days=1)
    else:
        opening = performance.opening_of(period or "1y", end, first_value)
    clamped_from: date | None = None
    if first_value is not None and opening < first_value:
        clamped_from = opening + timedelta(days=1)
        opening = first_value
    if opening >= end:
        opening = end - timedelta(days=1)
    span = performance.own_dates(
        opening, end, [starts.get(a.id) for a in accounts], list(closes.values())
    )
    opening, last = span or (opening, end)
    if daily:
        days = [opening + timedelta(days=n) for n in range((last - opening).days + 1)]
    else:
        days = sampling.sample_dates(
            opening,
            last,
            intervals=networth.CHART_INTERVALS_DAYS,
            max_points=networth.CHART_MAX_POINTS,
        )
    sets = _set_classes(session, ids, opening, last, None if daily else days)
    cash = networth._postings_by_day(session, opening, last, account_ids=ids)
    walkers = [
        (
            starts.get(a.id),
            closes[a.id],
            networth._RunningSum(cash.get(a.id, [])),
            sets.get(a.id, []),
        )
        for a in accounts
    ]
    cursors = [0] * len(walkers)
    current: list[dict[str, int]] = [{} for _ in walkers]
    points = []
    for day in days:
        values: dict[str, int] = defaultdict(int)
        for i, (starts_on, closed_on, posted, mine) in enumerate(walkers):
            # Advance every account's walkers, in scope or not.
            balance = posted.at(day)
            while cursors[i] < len(mine) and mine[cursors[i]][0] <= day:
                current[i] = mine[cursors[i]][1]
                cursors[i] += 1
            if starts_on is None or day < starts_on or (closed_on is not None and day >= closed_on):
                continue
            for cls, value in current[i].items():
                values[cls] += value
            if balance:
                values["cash"] += _fine(balance)
        points.append(_point(day, values))
    return MixHistory(
        start=opening + timedelta(days=1),
        end=last,
        opening=opening,
        clamped_from=clamped_from,
        points=points,
        end_shares={c.asset_class: c.share for c in points[-1].classes} if points else {},
    )
