"""Agent-requested privacy (issue #613, DESIGN §9; first built in #437).

An agent that reads data into its conversation may send it to its model
provider, so an agent can ask Purser, per call, to leave out what the
question or action does not need. Nothing is withheld unless the call asks:
most financial questions need payees or amounts, and a total is the answer
when the question is about a total. ``withhold`` takes any of:

- ``payee``: payee names become stable references (``py_...``,
  ``crypto.payee_ref``) the agent can filter and act with.
- ``description``: descriptions, posting memos, schedule and suggestion
  names and rule text are omitted.
- ``amount``: single-transaction amounts (and running balances, which give
  them away by subtraction) are omitted. Aggregates (totals, balances, net
  worth, series) stay exact: calling an aggregate is the disclosure choice.

External account identifiers are a separate, security default: omitted for
every agent unless a call passes ``include: ["external_ids"]``.
Amounts are exact or omitted, never rounded or noised, and every omitted
field is NAMED in a ``withheld`` list: an agent that sees a field missing
concludes "unknown" and may try to fix it (#176 Q1).

The same engine serves MCP tools (``audited_tool``) and REST read routes
(``purser.api.disclosure``). Each declares what it emits (``Emits``), with
no default, like its scope. The wrapper scrubs centrally, after the result
is built and before it is serialized, so no tier leaks:

1. Declared key paths are dropped; the values dropped are remembered.
2. Every string is then scrubbed BY VALUE: payee names become references,
   and narrative (schedule and suggestion names, rule text, the descriptions
   dropped in step 1) and withheld amounts (the amounts dropped in step 1,
   and the dictionary's bill and rule amounts) become ``[withheld]``. A
   string that is itself a plain number is never value-scrubbed: it is a
   value the tool chose to return (an aggregate), and step 1 already dropped
   the single amounts by path.

Error messages get the full value scrub, plus every amount-shaped number
when amounts are withheld.

Inputs work by reference: a payee reference passed where a payee is named is
resolved to that payee server-side (also inside nested arguments, and as a
rule's whole match text); one written into free text (a description, a memo,
a note, a name) is refused, so a reference can never become a payee's real
name.
"""

import copy
import re
import threading
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any

PAYEE = "payee"
DESCRIPTION = "description"
AMOUNT = "amount"
EXTERNAL_IDS = "external_ids"
FIELDS = (PAYEE, DESCRIPTION, AMOUNT, EXTERNAL_IDS)
# What a call may ask to leave out, and what it may ask to add back.
WITHHOLDABLE = (PAYEE, DESCRIPTION, AMOUNT)
INCLUDABLE = (EXTERNAL_IDS,)
# Withheld when a call says nothing: external identifiers only.
DEFAULT_WITHHELD = frozenset({EXTERNAL_IDS})

WITHHELD_TEXT = "[withheld]"
REF_RE = re.compile(r"\bpy_[a-z2-7]{10}\b")
# Arguments that name a payee: a reference resolves to the payee's name.
PAYEE_ARGS = frozenset({"payee", "payee_name"})
PAYEE_LIST_ARGS = frozenset({"payees"})
# A rule's match text may BE a reference (payee equals X), never contain one.
WHOLE_REF_ARGS = frozenset({"match_text"})
# Free-text arguments: a reference inside one is refused.
FREE_TEXT_ARGS = frozenset({"description", "memo", "note", "notes", "text", "name"})
# A name is replaced inside a longer string from this length on (with word
# boundaries); an exact value is always replaced.
MIN_SUBSTRING = 2
_NUMBER_RE = re.compile(r"^[-+]?\d[\d,]*(\.\d+)?$")
# Identifiers are never value-scrubbed: an ltree path (``assets.mortgage``,
# ``expenses.housing.rent``), a URI, a UUID, a reference, or an ISO date or
# timestamp (the day of ``2026-12-15`` is no amount of 15, #1427). Accounts and
# categories stay (the user names them), and a rewritten path or daily_uri
# would break the agent's next call. A payee named exactly like one is
# still replaced (the exact lookup runs first).
_IDENTIFIER_RE = re.compile(
    r"^(?:[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+"
    r"|\[[A-Za-z0-9_.]+\]"
    r"|[a-z][a-z0-9+.-]*://\S*"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|py_[a-z2-7]{10}"
    r"|\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?)$"
)
# A real minus sign: an estimated amount in a headline reads "≈ 95.00"
# with U+2212 before the digits (#556), so the scrubbers know it as well as
# the hyphen.
MINUS_SIGN = "\u2212"
_AMOUNTISH_RE = re.compile(r"(?<![\w.])[-+\u2212]?\$?\d[\d,]*\.\d{2,4}(?!\d)")


@dataclass(frozen=True)
class Emits:
    """What a tool's output carries that minimal disclosure governs.

    ``payee``/``narrative``/``rule_text``: the output can carry payee names,
    schedule or suggestion names, or rendered rules, anywhere (scrubbed by
    value). The path tuples name keys, dotted, with ``[]`` stepping into
    each element of a list (``items[].amount``; ``[].amount`` for a
    bare-list result); those keys are dropped when their field is withheld.
    ``balance`` paths are dropped with amounts (a running balance gives each
    row's amount away by subtraction) but, being aggregates, never used to
    scrub other strings."""

    payee: bool = False
    narrative: bool = False
    rule_text: bool = False
    description: tuple[str, ...] = ()
    amount: tuple[str, ...] = ()
    balance: tuple[str, ...] = ()
    external_ids: tuple[str, ...] = ()
    # Keys of static text (guidance) that is never value-scrubbed: a payee
    # named like a common word must not rewrite the conventions. A top-level
    # key, or a path in the same dotted ``[]`` form as the others
    # (``groups[].items[].actions``: a ready-made tool call whose arguments
    # and fixed label must reach the agent intact, #719).
    skip: tuple[str, ...] = ()
    # The body is scrubbed by what the tool calls (read_series -> the
    # purser:// resources, which honour the call's withhold and include): the
    # wrapper adds both parameters and leaves the body.
    passthrough: bool = False

    def withholdable(self) -> bool:
        """Whether a call can ask this output to leave something out."""
        return bool(self.fields() & set(WITHHOLDABLE))

    def includable(self) -> bool:
        """Whether this output can carry external identifiers."""
        return EXTERNAL_IDS in self.fields()

    def fields(self) -> set[str]:
        if self.passthrough:
            return set(FIELDS)
        out: set[str] = set()
        if self.payee:
            out.add(PAYEE)
        if self.narrative or self.description or self.rule_text:
            out.add(DESCRIPTION)
        if self.amount or self.balance or self.rule_text or self.narrative:
            out.add(AMOUNT)
        if self.external_ids:
            out.add(EXTERNAL_IDS)
        return out


# The fields withheld for the running tool call: the purser:// resources read
# it, so read_series honours the same choice as the call that wraps it.
current_withheld: ContextVar[set[str] | None] = ContextVar("current_withheld", default=None)


@dataclass
class CallNotes:
    """What one call's answer says in its own rendered text (#981): a
    transaction history's change detail ("Amount: -62.00 -> -64.18") is
    rendered withhold-aware by the service, so neither the declared paths nor
    the key inventory see it. ``observed`` are the fields its text returned
    with real values, ``left_out`` the ones it left out because the call
    withheld them. The MCP wrapper and the REST middleware open one per call
    and fold it into the answer's ``withheld`` and the call row's privacy
    record."""

    observed: set[str] = field(default_factory=set)
    left_out: set[str] = field(default_factory=set)


current_notes: ContextVar[CallNotes | None] = ContextVar("current_call_notes", default=None)


def note(*, observed: Iterable[str] = (), left_out: Iterable[str] = ()) -> None:
    """Record what the running call's rendered text returned or left out; a
    no-op outside a call (a CLI or a test calling the service directly)."""
    notes = current_notes.get()
    if notes is None:
        return
    notes.observed |= set(observed) & set(WITHHOLDABLE)
    notes.left_out |= set(left_out) & set(WITHHOLDABLE)


def with_left_out(value: Any, left_out: Iterable[str]) -> Any:
    """A scrubbed dict answer with ``left_out`` merged into its ``withheld``."""
    extra = set(left_out)
    if extra and isinstance(value, dict):
        value["withheld"] = sorted(set(value.get("withheld") or []) | extra)
    return value


def scrub_amounts(value: str) -> str:
    """Free text with every amount-shaped number withheld, as errors lose
    them: a note can quote the row's amount."""
    return _AMOUNTISH_RE.sub(WITHHELD_TEXT, value)


NOTHING = Emits()
# Errors are scrubbed as if every narrative surface could appear in them.
EVERYTHING = Emits(payee=True, narrative=True, rule_text=True)


class DisclosureError(ValueError):
    """A bad ``withhold``/``include`` value or a payee reference used where it
    cannot be."""


def _split(values: Iterable[str] | None) -> set[str]:
    """Values as a set; REST may pass one comma-separated string."""
    return {v.strip() for raw in (values or ()) for v in str(raw).split(",") if v.strip()}


def parse_withhold(withhold: Iterable[str] | None) -> set[str]:
    chosen = _split(withhold)
    if EXTERNAL_IDS in chosen:
        chosen.discard(EXTERNAL_IDS)  # already withheld unless included
    unknown = chosen - set(WITHHOLDABLE)
    if unknown:
        raise DisclosureError(
            f"unknown withhold field(s) {sorted(unknown)}; expected any of {list(WITHHOLDABLE)}"
        )
    return chosen


def parse_include(include: Iterable[str] | None) -> set[str]:
    chosen = _split(include)
    returned = chosen & set(WITHHOLDABLE)
    if returned:
        raise DisclosureError(
            f"include takes only {list(INCLUDABLE)}: {sorted(returned)} are returned unless "
            "the call passes withhold"
        )
    unknown = chosen - set(INCLUDABLE)
    if unknown:
        raise DisclosureError(
            f"unknown include field(s) {sorted(unknown)}; expected any of {list(INCLUDABLE)}"
        )
    return chosen


def withheld_for(*, withhold: set[str], include: set[str]) -> set[str]:
    """The fields one call leaves out: what it asked to withhold, plus the
    external identifiers unless it included them."""
    return (set(DEFAULT_WITHHELD) - include) | withhold


def audit_record(*, requested: set[str], withheld: set[str], observed: set[str]) -> dict[str, Any]:
    """What a call row says about privacy, the same for MCP and REST:

    - ``requested``: the fields the call asked to withhold (the privacy
      feature in use);
    - ``withheld``: the fields this answer actually left out;
    - ``identifiable``: the payee, description and amount fields it returned
      with real values (the answer could identify purchases).

    The first and last are also stored as plain columns
    (``audit_log.privacy_requested``, ``audit_log.identifiable``) so the
    audit view can filter on them; the detail itself is encrypted."""
    return {
        "requested": sorted(requested & set(WITHHOLDABLE)),
        "withheld": sorted(withheld & set(FIELDS)),
        "identifiable": sorted((observed - withheld) & set(WITHHOLDABLE)),
    }


def needs_dictionary(withheld: set[str], emits: Emits) -> bool:
    """Whether scrubbing this call can need the names dictionary."""
    if withheld & {PAYEE, DESCRIPTION} and (emits.payee or emits.narrative or emits.rule_text):
        return True
    return AMOUNT in withheld and (emits.narrative or emits.rule_text)


# --------------------------------------------------------------------------
# The dictionary: names and single amounts to scrub by value
# --------------------------------------------------------------------------


@dataclass
class Dictionary:
    payees: dict[str, str] = field(default_factory=dict)  # name -> ref
    refs: dict[str, str] = field(default_factory=dict)  # ref -> name
    # Schedule names, open suggestions' draft names and labels.
    narratives: set[str] = field(default_factory=set)
    # Text that stands for a payee without being one's name: an open
    # transfer-link card's stem (decision 236), withheld with the payee.
    payee_texts: set[str] = field(default_factory=set)
    rule_texts: set[str] = field(default_factory=set)
    rule_amounts: set[str] = field(default_factory=set)
    # Single-item amounts narrative text quotes: schedule amounts and open
    # suggestions' draft amounts ("Gym: monthly ~-40.00 on ...").
    item_amounts: set[str] = field(default_factory=set)
    _compiled: dict[tuple[Any, ...], Any] = field(default_factory=dict)

    def replacer(self, key: tuple[Any, ...], build: Any) -> Any:
        if key not in self._compiled:
            self._compiled[key] = build()
        return self._compiled[key]


_SUGGESTION_AMOUNT_KEYS = (
    "amount",
    "expected_amount",
    "posted_amount",
    "variance",
    "amount_exact",
)
_SUGGESTION_NAME_KEYS = ("name", "label", "memo")

_cache_lock = threading.Lock()
_cache: tuple[tuple[Any, ...], Dictionary] | None = None


# Per table: how many rows and an order-independent digest of every row's
# identity and version, the sum of a 64-bit hash of (id, xmin). An update
# gives a row a new xmin, an insert adds a row and a delete removes one, so
# the digest moves on every committed change the dictionary can see,
# whatever order the writers commit in. Keying on the newest xmin did not
# (#648 L3): a rename by an older transaction that committed after a newer
# one, and after a build, left count and max where they were, and the
# renamed payee went out in the clear under withhold=payee until a later
# write. A sum of the xmins alone could still cancel out across rows.
_FINGERPRINTED = (
    "payees",
    "schedules",
    "rules",
    "suggestions",
    "transactions WHERE status IN ('expected', 'pending')",
)
_FINGERPRINT_SQL = "SELECT " + ", ".join(
    f"(SELECT count(*) FROM {t}),"
    f" (SELECT sum(hashtextextended(id::text || ':' || xmin::text, 0)) FROM {t})"
    for t in _FINGERPRINTED
)


def _fingerprint(session: Any) -> tuple[Any, ...]:
    """Changes whenever a payee, schedule, rule or suggestion row (or a live
    expected or pending row) is added, changed or removed and committed:
    count plus a digest of the rows' versions per table. Read before the
    dictionary is built, so a build is never older than the key it is
    cached under (a commit in between only causes one more rebuild)."""
    from sqlalchemy import text

    return tuple(session.execute(text(_FINGERPRINT_SQL)).one())


def load_dictionary(session: Any) -> Dictionary:
    """The current dictionary, rebuilt only when the fingerprint moved (one
    cheap query per call otherwise): payees, schedules, rules and open
    suggestions are decrypted once, not on every tool call."""
    global _cache
    key = _fingerprint(session)
    with _cache_lock:
        if _cache is not None and _cache[0] == key:
            return _cache[1]
    built = _build_dictionary(session)
    with _cache_lock:
        _cache = (key, built)
    return built


def reset_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None


def _build_dictionary(session: Any) -> Dictionary:
    from sqlalchemy import select

    from purser import crypto
    from purser.core import rules as core_rules
    from purser.models import Payee, Rule, Schedule, Suggestion, Transaction

    out = Dictionary()
    for payee_id, name in session.execute(select(Payee.id, Payee.name)):
        ref = crypto.payee_ref(payee_id)
        out.refs[ref] = name
        if name:
            out.payees[name] = ref
            # The stem a link drafts a prefix rule with (decisions 236, 241)
            # is a payee's words: withheld like its name.
            stem = core_rules.payee_stem(name)
            if stem:
                out.payee_texts.add(stem)
    for payee_id, display_name in session.execute(
        select(Payee.id, Payee.display_name).where(
            Payee.display_name.is_not(None), Payee.merged_into_id.is_(None)
        )
    ):
        ref = crypto.payee_ref(payee_id)
        out.payees[display_name] = ref
        out.refs[ref] = display_name
    for name, memo, amount in session.execute(
        select(Schedule.name, Schedule.memo, Schedule.amount)
    ):
        if name:
            out.narratives.add(name)
        if memo:
            out.narratives.add(memo)
        if amount is not None:
            out.item_amounts.add(str(amount))
    for (draft,) in session.execute(select(Suggestion.draft).where(Suggestion.status == "open")):
        if not isinstance(draft, dict):
            continue
        for key in _SUGGESTION_NAME_KEYS:
            if isinstance(draft.get(key), str) and draft[key]:
                out.narratives.add(draft[key])
        for key in _SUGGESTION_AMOUNT_KEYS:
            if draft.get(key) is not None:
                out.item_amounts.add(str(draft[key]))
        # A split_backing card's headline quotes its rows' amount (one row's,
        # or a day's rows together, which is the line's amount; #627).
        if draft.get("line_amount") is not None:
            out.item_amounts.add(str(draft["line_amount"]))
        for row in draft.get("rows") or []:
            if isinstance(row, dict) and row.get("amount") is not None:
                out.item_amounts.add(str(row["amount"]))
    # Transfer links store payee stems. Schedule changes can quote a payee that
    # has no payee row. Decided cards and their events are still readable.
    for kind, draft in session.execute(
        select(Suggestion.kind, Suggestion.draft).where(
            Suggestion.kind.in_(("transfer_link", "schedule_update"))
        )
    ):
        if not isinstance(draft, dict):
            continue
        if kind == "schedule_update":
            for section, key in (
                ("current", "payee"),
                ("proposed", "payee"),
                ("_edit", "payee_name"),
            ):
                part = draft.get(section)
                if isinstance(part, dict) and isinstance(payee := part.get(key), str) and payee:
                    out.payee_texts.add(payee)
        elif isinstance(draft.get("payee_prefix"), str):
            out.payee_texts.update(
                t for t in (draft["payee_prefix"], draft.get("payee")) if isinstance(t, str) and t
            )
    # Forecast events and bill labels name live expected and pending rows by
    # their description when they have one; that set is small (what is
    # still to come), unlike the whole ledger's descriptions, which only
    # appear under declared keys.
    for (description,) in session.execute(
        select(Transaction.description).where(
            Transaction.status.in_(["expected", "pending"]),
            Transaction.superseded_by.is_(None),
        )
    ):
        if description:
            out.narratives.add(description)
    for rule in session.execute(select(Rule)).scalars():
        out.rule_texts |= {t for t in (rule.match_text, rule.payee_name, rule.note) if t}
        out.rule_amounts |= {
            str(a) for a in (rule.amount_exact, rule.amount_min, rule.amount_max) if a is not None
        }
    return out


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------


def resolve_inputs(kwargs: dict[str, Any], dictionary: Dictionary) -> dict[str, Any]:
    """Payee references in payee arguments become the payee's name — at any
    depth (``edits={"payee": ...}``); one written into free text is refused.
    Returns the arguments to call the tool with."""

    def resolve(value: str) -> str:
        name = dictionary.refs.get(value.strip())
        if name is None:
            raise DisclosureError(f"unknown payee reference {value.strip()}")
        return name

    def walk(key: str | None, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: walk(k, v) for k, v in value.items()}
        if isinstance(value, list):
            inner = key if key in PAYEE_LIST_ARGS else None
            if inner is not None:
                return [
                    resolve(v) if isinstance(v, str) and REF_RE.fullmatch(v.strip()) else v
                    for v in value
                ]
            return [walk(None, v) for v in value]
        if not isinstance(value, str) or not REF_RE.search(value):
            return value
        whole = REF_RE.fullmatch(value.strip()) is not None
        if key in PAYEE_ARGS or key in WHOLE_REF_ARGS:
            if whole:
                return resolve(value)
            raise DisclosureError(
                f"{key} takes a payee reference on its own, not inside other text"
            )
        if key in FREE_TEXT_ARGS:
            raise DisclosureError(
                f"{key} cannot contain a payee reference: a reference names an existing "
                "payee and is never written as text"
            )
        return value

    return {k: walk(k, v) for k, v in kwargs.items()}


def has_ref(kwargs: Mapping[str, Any]) -> bool:
    def walk(value: Any) -> bool:
        if isinstance(value, str):
            return REF_RE.search(value) is not None
        if isinstance(value, list):
            return any(walk(v) for v in value)
        if isinstance(value, dict):
            return any(walk(v) for v in value.values())
        return False

    return any(walk(v) for v in kwargs.values())


# --------------------------------------------------------------------------
# Scrubbing
# --------------------------------------------------------------------------


class _Replacer:
    """One alternation regex over every name (case-insensitive) and one over
    every amount spelling, longest alternative first."""

    def __init__(
        self, names: dict[str, str], amounts: set[str], *, payee_texts: set[str] | None = None
    ) -> None:
        self.names = {k.casefold(): v for k, v in names.items()}
        # Folded text that is withheld as a payee, though it is no payee's
        # name: what a replacement of it is reported as.
        self.payee_texts = payee_texts or set()
        self.names_re = _alternation(
            [n for n in names if len(n) >= MIN_SUBSTRING],
            # Not inside a dotted token either: "mortgage" in assets.mortgage
            # is a path segment, not a mention.
            prefix=r"(?<![\w.])",
            suffix=r"(?!\w)(?!\.\w)",
            flags=re.IGNORECASE,
        )
        self.amounts_re = _alternation(sorted(amounts), prefix=r"(?<![\w.])", suffix=r"(?!\d)")

    def sub(self, value: str) -> tuple[str, set[str]]:
        """The scrubbed string and the fields it replaced."""
        kinds: set[str] = set()

        def name(m: re.Match[str]) -> str:
            found = m.group(0).casefold()
            replacement = self.names.get(found, WITHHELD_TEXT)
            payee = replacement.startswith("py_") or found in self.payee_texts
            kinds.add(PAYEE if payee else DESCRIPTION)
            return replacement

        def amount(_: re.Match[str]) -> str:
            kinds.add(AMOUNT)
            return WITHHELD_TEXT

        if self.names_re is not None:
            value = self.names_re.sub(name, value)
        if self.amounts_re is not None:
            value = self.amounts_re.sub(amount, value)
        return value, kinds


def _alternation(
    items: Iterable[str], *, prefix: str, suffix: str, flags: int = 0
) -> re.Pattern[str] | None:
    ordered = sorted(set(items), key=len, reverse=True)
    if not ordered:
        return None
    return re.compile(
        prefix + "(?:" + "|".join(re.escape(i) for i in ordered) + ")" + suffix, flags
    )


@dataclass
class Scrubber:
    """Applies one call's withheld set to a tool result."""

    withheld: set[str]
    emits: Emits
    dictionary: Dictionary
    hits: set[str] = field(default_factory=set)
    dropped_texts: set[str] = field(default_factory=set)
    dropped_amounts: set[str] = field(default_factory=set)
    _call_replacer: "_Replacer | None" = None

    @property
    def named(self) -> list[str]:
        """The fields this response actually withheld: what it names."""
        return sorted(self.hits & self.withheld)

    def fork_item(self) -> "Scrubber":
        """A scrubber for one item of a bare-list result: its paths lose the
        leading ``[].``, which named the list itself."""

        def inner(paths: tuple[str, ...]) -> tuple[str, ...]:
            return tuple(p.removeprefix("[].") for p in paths)

        e = self.emits
        emits = replace(
            e,
            description=inner(e.description),
            amount=inner(e.amount),
            balance=inner(e.balance),
            external_ids=inner(e.external_ids),
        )
        return Scrubber(withheld=self.withheld, emits=emits, dictionary=self.dictionary)

    # -- by value ---------------------------------------------------------
    #
    # Two layers: the dictionary's names and amounts (compiled once per
    # dictionary and declaration, cached on the dictionary), and the values
    # this call dropped (few; compiled per call, or per item of a list).

    def _base(self) -> tuple[dict[str, str], dict[str, str], _Replacer]:
        key = (
            frozenset(self.withheld),
            self.emits.payee,
            self.emits.narrative,
            self.emits.rule_text,
        )

        def build() -> tuple[dict[str, str], dict[str, str], _Replacer]:
            names: dict[str, str] = {}
            if DESCRIPTION in self.withheld:
                if self.emits.narrative or self.emits.payee:
                    names.update(dict.fromkeys(self.dictionary.narratives, WITHHELD_TEXT))
                if self.emits.rule_text:
                    names.update(dict.fromkeys(self.dictionary.rule_texts, WITHHELD_TEXT))
            if PAYEE in self.withheld and self.emits.payee:
                names.update(dict.fromkeys(self.dictionary.payee_texts, WITHHELD_TEXT))
                names.update(self.dictionary.payees)  # payees win over a same-named bill
            amounts: set[str] = set()
            if AMOUNT in self.withheld:
                if self.emits.rule_text:
                    amounts |= self.dictionary.rule_amounts
                if self.emits.narrative:
                    amounts |= self.dictionary.item_amounts
            forms = amount_spellings(amounts)
            payee_texts = (
                {t.casefold() for t in self.dictionary.payee_texts}
                if PAYEE in self.withheld and self.emits.payee
                else set()
            )
            return (
                names,
                {k.casefold(): v for k, v in names.items()},
                _Replacer(names, forms, payee_texts=payee_texts),
            )

        built: tuple[dict[str, str], dict[str, str], _Replacer] = self.dictionary.replacer(
            key, build
        )
        return built

    def _call(self) -> _Replacer | None:
        if self._call_replacer is None and (self.dropped_texts or self.dropped_amounts):
            texts = (
                dict.fromkeys(self.dropped_texts, WITHHELD_TEXT)
                if DESCRIPTION in self.withheld
                else {}
            )
            forms = amount_spellings(self.dropped_amounts) if AMOUNT in self.withheld else set()
            self._call_replacer = _Replacer(texts, forms)
        return self._call_replacer

    def text(self, value: str) -> str:
        names, folded, base = self._base()
        stripped = value.strip()
        exact = names.get(value)
        if exact is None and folded:
            exact = folded.get(value.casefold())
        if exact is None and DESCRIPTION in self.withheld and value in self.dropped_texts:
            exact = WITHHELD_TEXT
        if exact is not None:
            payee = exact.startswith("py_") or value.casefold() in base.payee_texts
            self.hits.add(PAYEE if payee else DESCRIPTION)
            return exact
        if _NUMBER_RE.match(stripped) or _IDENTIFIER_RE.match(stripped):
            # A number the tool chose to return (path drops did the rest), or
            # an identifier the agent needs intact.
            return value
        scrubbed, kinds = base.sub(value)
        call = self._call()
        if call is not None:
            scrubbed, more = call.sub(scrubbed)
            kinds |= more
        self.hits |= kinds
        return scrubbed

    def error(self, message: str) -> str:
        """Errors get the full value scrub and, when amounts are withheld,
        lose every amount-shaped number."""
        full = Scrubber(withheld=self.withheld, emits=EVERYTHING, dictionary=self.dictionary)
        out, _ = full._base()[2].sub(message)
        if AMOUNT in self.withheld:
            out = _AMOUNTISH_RE.sub(WITHHELD_TEXT, out)
        return out

    # -- structure --------------------------------------------------------

    def _drop_paths(self) -> list[tuple[str, list[str]]]:
        paths: list[tuple[str, str]] = []
        if DESCRIPTION in self.withheld:
            paths += [(DESCRIPTION, p) for p in self.emits.description]
        if AMOUNT in self.withheld:
            paths += [(AMOUNT, p) for p in (*self.emits.amount, *self.emits.balance)]
        if EXTERNAL_IDS in self.withheld:
            paths += [(EXTERNAL_IDS, p) for p in self.emits.external_ids]
        return [(f, p.split(".")) for f, p in paths]

    def collect(self, value: Any) -> None:
        """Remember the values about to be dropped, so the strings that quote
        them (a headline, a label) are scrubbed of them too."""
        if DESCRIPTION in self.withheld:
            for path in self.emits.description:
                for found in _select(value, path.split(".")):
                    if isinstance(found, str) and found:
                        self.dropped_texts.add(found)
        if AMOUNT in self.withheld:
            for path in self.emits.amount:
                for found in _select(value, path.split(".")):
                    self.dropped_amounts |= _leaf_amounts(found)
        self._call_replacer = None

    def structure(self, value: Any) -> Any:
        for field_name, path in self._drop_paths():
            if _drop(value, path):
                self.hits.add(field_name)
        return self._strings(value, "", frozenset(self.emits.skip))

    def _strings(self, value: Any, at: str = "", skip: frozenset[str] = frozenset()) -> Any:
        """Scrub every string by value, except under a ``skip`` path: ``at``
        is where ``value`` sits, spelled like the declared paths."""
        if at and at in skip:
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self._strings(v, f"{at}[]", skip) for v in value]
        if isinstance(value, dict):
            return {
                k: self._strings(v, f"{at}.{k}" if at else str(k), skip) for k, v in value.items()
            }
        return value


def _leaf_amounts(value: Any) -> set[str]:
    if value is None or isinstance(value, bool):
        return set()
    if isinstance(value, dict):
        return {a for v in value.values() for a in _leaf_amounts(v)}
    if isinstance(value, list):
        return {a for v in value for a in _leaf_amounts(v)}
    return {str(value)}


def _select(value: Any, path: list[str]) -> list[Any]:
    if not path:
        return [value]
    head, rest = path[0], path[1:]
    if head == "[]":
        return [x for v in value for x in _select(v, rest)] if isinstance(value, list) else []
    if head.endswith("[]"):
        key = head[:-2]
        if isinstance(value, dict) and isinstance(value.get(key), list):
            return [x for v in value[key] for x in _select(v, rest)]
        return []
    if isinstance(value, dict) and head in value:
        return _select(value[head], rest)
    return []


def present_declared_fields(value: Any, emits: Emits) -> set[str]:
    """Fields with actual values in a final response, using the scrubber's paths.

    This supplements the general audit inventory for nonstandard names such as
    remainder, schedule name and running balance. Declarations alone are not evidence.
    """
    paths = {
        DESCRIPTION: emits.description,
        AMOUNT: (*emits.amount, *emits.balance),
        EXTERNAL_IDS: emits.external_ids,
    }
    return {
        field
        for field, selectors in paths.items()
        if any(
            found is not None
            and found != WITHHELD_TEXT
            and found != ""
            and found != []
            and found != {}
            for path in selectors
            for found in _select(value, path.split("."))
        )
    }


def _drop(value: Any, path: list[str]) -> bool:
    """Drop the key at ``path`` everywhere it occurs; True if any was."""
    head, rest = path[0], path[1:]
    if head == "[]":
        if isinstance(value, list):
            return any([_drop(v, rest) for v in value])
        return False
    if head.endswith("[]"):
        key = head[:-2]
        if isinstance(value, dict) and isinstance(value.get(key), list) and rest:
            return any([_drop(v, rest) for v in value[key]])
        return False
    if not isinstance(value, dict) or head not in value:
        return False
    if rest:
        return _drop(value[head], rest)
    del value[head]
    return True


def amount_forms(value: str) -> set[str]:
    """The spellings a headline, or text a person wrote, may use for one
    amount: as stored, unsigned, to the cent, without trailing zeros
    (``1200``, ``12.5``), with thousands separators either way (``1,200.00``,
    ``1,200``), and a negative one with a real minus sign (U+2212) too, as an
    estimate in a headline spells it (#556)."""
    try:
        d = Decimal(value)
    except InvalidOperation:
        return set()
    forms: set[str] = set()
    for x in (d, abs(d)):
        cents = x.quantize(Decimal("0.01"))
        bare = x.normalize()
        forms |= {str(x), str(cents), f"{cents:,}", format(bare, "f"), format(bare, ",f")}
    forms |= {MINUS_SIGN + f[1:] for f in forms if f.startswith("-")}
    return {f for f in forms if f.lstrip("-" + MINUS_SIGN) not in {"0", "0.00", "0E-4", "0.0000"}}


def amount_spellings(amounts: Iterable[Any]) -> set[str]:
    """Every :func:`amount_forms` spelling of each of ``amounts``."""
    return {form for v in amounts for form in amount_forms(str(v))}


class KnownAmounts:
    """Withholds known amounts from text in every spelling
    :func:`amount_forms` knows, by value: the scrub :class:`Scrubber` gives
    every string with the amounts a call dropped, for a caller that renders
    text itself (``purser.history``, #1003). ``sub`` returns the text and
    whether it withheld anything."""

    def __init__(self, amounts: Iterable[Any]) -> None:
        self._replacer = _Replacer({}, amount_spellings(amounts))

    def sub(self, value: str) -> tuple[str, bool]:
        out, kinds = self._replacer.sub(value)
        return out, AMOUNT in kinds


def scrub(value: Any, scrubber: Scrubber) -> Any:
    """Scrub a dict (naming what it withheld) or each item of a bare list
    (naming per item, so an item that lost nothing says nothing). Works on a
    copy; the caller's value is unchanged."""
    if isinstance(value, list):
        out = []
        for item in value:
            item_scrubber = scrubber.fork_item()
            item = copy.deepcopy(item)
            item_scrubber.collect(item)
            item = item_scrubber.structure(item)
            if item_scrubber.named and isinstance(item, dict):
                item["withheld"] = item_scrubber.named
            scrubber.hits |= item_scrubber.hits
            out.append(item)
        return out
    value = copy.deepcopy(value)
    scrubber.collect(value)
    value = scrubber.structure(value)
    if scrubber.named and isinstance(value, dict):
        value["withheld"] = scrubber.named
    return value
