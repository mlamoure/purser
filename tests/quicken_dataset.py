"""One synthetic household history, expressed three ways (issue #810): as a
Quicken for Mac data file, as QIF text and as the Quicken CSV export layout.
The import tests build all three from this one list, so "the data file
imports exactly as its text export does" is a comparison, not a claim.

Every name, date and amount is invented.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from tests.quicken_store import CLEARED, RECONCILED, UNCLEARED, Line, QuickenStore

CHECKING = "Example Bank Checking"
SAVINGS = "Example Bank Savings"
CARD = "Example Card"
OLD_CARD = "Example Old Card"

# file account -> (Quicken type, QIF type, Purser type, path, closed on)
ACCOUNTS: dict[str, tuple[str, str, str, str, date | None]] = {
    CHECKING: ("CHECKING", "Bank", "checking", "assets.example_bank_checking", None),
    SAVINGS: ("SAVINGS", "Bank", "savings", "assets.example_bank_savings", None),
    CARD: ("CREDITCARD", "CCard", "credit_card", "liabilities.example_card", None),
    OLD_CARD: (
        "CREDITCARD",
        "CCard",
        "credit_card",
        "liabilities.example_old_card",
        date(2023, 9, 30),
    ),
}
ACCOUNT_MAP = {name: spec[3] for name, spec in ACCOUNTS.items()}

# category path -> kind
CATEGORIES = {
    "Food:Groceries": "expense",
    "Food:Coffee": "expense",
    "Housing:Rent": "expense",
    "Taxes:Federal": "expense",
    "Salary:Gross": "income",
    "Interest": "income",
}


@dataclass(frozen=True)
class Part:
    """One line of a split row: a category line or a transfer line."""

    amount: str
    category: str | None = None
    transfer: str | None = None
    memo: str | None = None


@dataclass(frozen=True)
class Row:
    account: str
    day: date
    amount: str
    payee: str | None
    category: str | None = None
    transfer: str | None = None  # the other account of a transfer
    memo: str | None = None
    status: int = RECONCILED
    opening: bool = False
    check: str | None = None
    parts: tuple[Part, ...] = field(default=())


ROWS: tuple[Row, ...] = (
    # Checking.
    Row(CHECKING, date(2023, 1, 1), "2500.00", "Opening Balance", opening=True),
    Row(
        CHECKING,
        date(2023, 1, 5),
        "3000.00",
        "Synthetic Employer",
        memo="January pay",
        parts=(
            Part("4000.00", "Salary:Gross", memo="gross"),
            Part("-700.00", "Taxes:Federal"),
            Part("-300.00", transfer=SAVINGS, memo="automatic saving"),
        ),
    ),
    Row(CHECKING, date(2023, 1, 10), "-85.43", "Synthetic Grocer", "Food:Groceries", memo="weekly"),
    Row(CHECKING, date(2023, 2, 1), "-1200.00", "Synthetic Landlord", "Housing:Rent", check="101"),
    Row(CHECKING, date(2023, 2, 3), "-500.00", "Move to savings", transfer=SAVINGS),
    Row(CHECKING, date(2023, 3, 1), "-250.00", "Card payment", transfer=CARD),
    Row(CHECKING, date(2023, 3, 15), "0.00", "Synthetic Statement Note"),
    Row(CHECKING, date(2023, 4, 1), "-150.00", "Old card payoff", transfer=OLD_CARD),
    # Two identical rows on one day are two rows.
    Row(CHECKING, date(2023, 6, 1), "-12.50", "Synthetic Coffee", "Food:Coffee"),
    Row(CHECKING, date(2023, 6, 1), "-12.50", "Synthetic Coffee", "Food:Coffee"),
    Row(CHECKING, date(2024, 1, 4), "-40.00", "Synthetic Plumber", status=UNCLEARED, check="102"),
    # Savings.
    Row(SAVINGS, date(2023, 1, 1), "1000.00", "Opening Balance", opening=True),
    Row(SAVINGS, date(2023, 1, 5), "300.00", "Synthetic Employer", transfer=CHECKING),
    Row(SAVINGS, date(2023, 2, 3), "500.00", "Move to savings", transfer=CHECKING),
    Row(SAVINGS, date(2023, 12, 31), "1.50", "Example Bank", "Interest"),
    # Card.
    Row(CARD, date(2023, 2, 20), "-60.00", "Synthetic Grocer", "Food:Groceries", status=CLEARED),
    Row(CARD, date(2023, 2, 25), "-190.00", "Synthetic Hardware", status=CLEARED),
    Row(CARD, date(2023, 3, 1), "250.00", "Card payment", transfer=CHECKING, status=CLEARED),
    # A card that was paid off and closed.
    Row(OLD_CARD, date(2023, 1, 1), "-100.00", "Opening Balance", opening=True),
    Row(OLD_CARD, date(2023, 3, 1), "-50.00", "Synthetic Grocer", "Food:Groceries"),
    Row(OLD_CARD, date(2023, 4, 1), "150.00", "Old card payoff", transfer=CHECKING),
)


def balance(account: str, as_of: date, rows: tuple[Row, ...] = ROWS) -> Decimal:
    """The register balance of ``account`` on ``as_of``, straight from the
    row list: what the reconciliation report must reproduce."""
    return sum(
        (Decimal(r.amount) for r in rows if r.account == account and r.day <= as_of),
        Decimal(0),
    )


# ---------------------------------------------------------------------------
# As a Quicken for Mac data file
# ---------------------------------------------------------------------------


def build_store(path: Path, rows: tuple[Row, ...] = ROWS) -> Path:
    store = QuickenStore(path)
    account_pk = {
        name: store.add_account(name, spec[0], closed_on=spec[4]) for name, spec in ACCOUNTS.items()
    }
    category_pk: dict[str, int] = {}
    for name, kind in CATEGORIES.items():
        parent: int | None = None
        for depth, label in enumerate(name.split(":")):
            key = ":".join(name.split(":")[: depth + 1])
            if key not in category_pk:
                category_pk[key] = store.add_category(label, parent=parent, kind=kind)
            parent = category_pk[key]

    # (accounts, day, absolute amount) -> the line ids waiting for their peer.
    waiting: dict[tuple[frozenset[str], date, Decimal], list[tuple[str, int]]] = {}

    def pair(own: str, other: str, day: date, amount: str, line: int) -> None:
        key = (frozenset({own, other}), day, abs(Decimal(amount)))
        for index, (side, peer) in enumerate(waiting.get(key, [])):
            if side == other:
                store.link(line, peer)
                del waiting[key][index]
                return
        waiting.setdefault(key, []).append((own, line))

    for r in rows:
        account = account_pk[r.account]
        if r.opening:
            store.opening(account, r.day, r.amount)
            continue
        if r.parts:
            _, ids = store.row(
                account,
                r.day,
                r.amount,
                payee=r.payee,
                memo=r.memo,
                check=r.check,
                status=r.status,
                lines=[
                    Line(p.amount, category_pk[p.category] if p.category else None, p.memo)
                    for p in r.parts
                ],
            )
            for part, line in zip(r.parts, ids, strict=True):
                if part.transfer:
                    pair(r.account, part.transfer, r.day, part.amount, line)
            continue
        _, (line,) = store.row(
            account,
            r.day,
            r.amount,
            payee=r.payee,
            memo=r.memo,
            check=r.check,
            status=r.status,
            category=category_pk[r.category] if r.category else None,
        )
        if r.transfer:
            pair(r.account, r.transfer, r.day, r.amount, line)
    assert not any(waiting.values()), "a transfer row has no mirror in the dataset"
    return store.close()


# ---------------------------------------------------------------------------
# As QIF text
# ---------------------------------------------------------------------------

_QIF_MARK = {RECONCILED: "R", CLEARED: "*"}


def as_qif(rows: tuple[Row, ...] = ROWS) -> str:
    out: list[str] = []
    for name, spec in ACCOUNTS.items():
        out += ["!Account", f"N{name}", f"T{spec[1]}", "^", f"!Type:{spec[1]}"]
        for r in rows:
            if r.account != name:
                continue
            out += [f"D{r.day.month}/{r.day.day}/{r.day.year}", f"T{r.amount}"]
            if r.status in _QIF_MARK:
                out.append(f"C{_QIF_MARK[r.status]}")
            if r.check:
                out.append(f"N{r.check}")
            if r.payee:
                out.append(f"P{r.payee}")
            if r.memo:
                out.append(f"M{r.memo}")
            if r.opening:
                out.append(f"L[{name}]")
            elif r.parts:
                out.append("L--Split--")
                for part in r.parts:
                    out.append(
                        f"S[{part.transfer}]" if part.transfer else f"S{part.category or ''}"
                    )
                    if part.memo:
                        out.append(f"E{part.memo}")
                    out.append(f"${part.amount}")
            elif r.transfer:
                out.append(f"L[{r.transfer}]")
            elif r.category:
                out.append(f"L{r.category}")
            out.append("^")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# As the Quicken CSV export layout
# ---------------------------------------------------------------------------

_CSV_MARK = {RECONCILED: "R", CLEARED: "c"}


def _cell(value: str | None) -> str:
    text = value or ""
    return '"' + text.replace('"', '""') + '"' if ("," in text or '"' in text) else text


def as_csv(rows: tuple[Row, ...] = ROWS) -> str:
    """The layout ``core.csv_import`` reads as a Quicken CSV export. CSV has
    one row per register row, so a split is its total with no lines, and an
    opening balance is an ordinary row."""
    out = ["Date,Payee,Amount,Category,Memo,Account,Clr"]
    for r in rows:
        if r.opening:
            category = "Adjustment"
        elif r.parts:
            category = "Split"
        elif r.transfer:
            category = f"[{r.transfer}]"
        else:
            category = r.category or ""
        out.append(
            ",".join(
                _cell(v)
                for v in (
                    r.day.isoformat(),
                    r.payee,
                    r.amount,
                    category,
                    r.memo,
                    r.account,
                    _CSV_MARK.get(r.status, ""),
                )
            )
        )
    return "\n".join(out) + "\n"
