"""A small Core Data-shaped SQLite file for the tests of the Quicken for Mac
investment reader (issue #811): only the tables and columns the reader uses,
filled with synthetic rows. Nothing here comes from a real Quicken file.

Numbers go in as decimal text. The number columns are declared ``DECIMAL``,
as Core Data declares them, so SQLite itself stores a float (or an integer
for a whole number) exactly as a real file holds one, and no test handles a
float.

The entity numbers are deliberately not the ones any Quicken version uses:
the reader must find entities by name. The builder keeps the file's own lot
tables in step with the rows it adds (one lot per position), as Quicken does,
so the reader's check against them passes unless a test breaks it on purpose.

The file also carries what the register reader of the same store needs
(``purser.core.quicken_mac``): one synthetic file can go through both
imports. Its register rows are reconciled, so that import posts them.
"""

import plistlib
import sqlite3
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

CORE_DATA_EPOCH = 978307200

ENTITIES = {
    # name: (id, parent id)
    "Account": (4, 0),
    "Lot": (11, 0),
    "LotMod": (12, 0),
    "Position": (15, 0),
    "Security": (18, 0),
    "SecurityQuote": (19, 0),
    "SecuritySplit": (20, 0),
    "CashFlowTransactionEntry": (7, 0),
    "Tag": (30, 0),
    "CategoryTag": (32, 30),
    "UserTag": (23, 30),
    "UserPayee": (35, 0),
    "Transaction": (40, 0),
    "CashFlowTransaction": (41, 40),
    "SmartCashFlowTransaction": (42, 41),
    "InvestmentTransaction": (43, 40),
}

SCHEMA = """
CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER PRIMARY KEY, Z_NAME VARCHAR, Z_SUPER INTEGER,
  Z_MAX INTEGER);
CREATE TABLE Z_METADATA (Z_VERSION INTEGER PRIMARY KEY, Z_UUID VARCHAR(255), Z_PLIST BLOB);
CREATE TABLE ZACCOUNT (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZNAME VARCHAR,
  ZTYPENAME VARCHAR, ZCLOSED INTEGER, ZCLOSEDDATE TIMESTAMP, ZCURRENCY VARCHAR,
  ZDELETIONCOUNT INTEGER);
CREATE TABLE ZSECURITY (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZNAME VARCHAR,
  ZTICKER VARCHAR, ZDELETIONCOUNT INTEGER);
CREATE TABLE ZPOSITION (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZACCOUNT INTEGER,
  ZSECURITY INTEGER, ZDELETIONCOUNT INTEGER);
CREATE TABLE ZTRANSACTION (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZACCOUNT INTEGER,
  ZENTEREDDATE TIMESTAMP, ZPOSTEDDATE TIMESTAMP, ZAMOUNT DECIMAL, ZTYPE INTEGER,
  ZUNITS DECIMAL, ZPOSITION INTEGER, ZNUMERATOR DECIMAL, ZDENOMINATOR DECIMAL,
  ZORDERID INTEGER, ZDATASOURCE VARCHAR, ZDELETIONCOUNT INTEGER, ZUSERPAYEE INTEGER,
  ZCOSTBASIS DECIMAL, ZNOTE VARCHAR, ZCHECKNUMBER VARCHAR, ZRECONCILESTATUS INTEGER,
  ZTARGETACCOUNT INTEGER);
CREATE TABLE ZLOT (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZPOSITION INTEGER,
  ZLATESTUNITS DECIMAL, ZDELETIONCOUNT INTEGER);
CREATE TABLE ZLOTMOD (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZLOT INTEGER,
  ZTRANSACTION INTEGER, ZAFTERPOSITIONUNITS DECIMAL);
CREATE TABLE ZSECURITYQUOTE (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZSECURITY INTEGER,
  ZQUOTEDATE TIMESTAMP, ZCLOSINGPRICE DECIMAL, ZDELETIONCOUNT INTEGER);
CREATE TABLE ZSECURITYSPLIT (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZSECURITY INTEGER,
  ZSPLITDATE TIMESTAMP, ZNUMERATOR DECIMAL, ZDENOMINATOR DECIMAL, ZDELETIONCOUNT INTEGER);
CREATE TABLE ZUSERPAYEE (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZNAME VARCHAR,
  ZINTERNALNAME VARCHAR);
CREATE TABLE ZTAG (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZNAME VARCHAR,
  ZINTERNALNAME VARCHAR, ZTYPE INTEGER, ZPARENTCATEGORY INTEGER);
CREATE TABLE ZCASHFLOWTRANSACTIONENTRY (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER,
  ZPARENT INTEGER, ZQUICKENID INTEGER, ZSEQUENCENUMBER INTEGER, ZAMOUNT DECIMAL,
  ZCATEGORYTAG INTEGER, ZTRANSFER VARCHAR, ZDELETIONCOUNT INTEGER, ZNOTE VARCHAR);
"""

# Quicken's own categories for investment rows: (name, ZTAG.ZTYPE).
_ACTION_TAGS = {
    2: ("Add Shares", 0),
    3: ("Buy", 0),
    7: ("Uncategorized", 0),
    10: ("Dividend Income", 2),
    11: ("Interest Income", 2),
    13: ("Reinvest Long-term Capital Gain", 2),
    15: ("Dividend Income", 2),
    17: ("Remove Shares", 0),
    19: ("Sell", 0),
}
EXPENSE, INCOME = 1, 2

# ZTRANSACTION.ZTYPE of an investment row, as Quicken for Mac writes it.
ADD_SHARES = 2
BUY = 3
MISC_CASH = 7
DIVIDEND = 10
INTEREST = 11
REINVEST_GAIN = 13
REINVEST_DIVIDEND = 15
REMOVE_SHARES = 17
SELL = 19
# A code no Quicken version this reader knows uses.
UNKNOWN_ACTION = 91


def stamp(day: date | None) -> int | None:
    """A calendar day as Quicken stores it: 12:00 UTC, seconds from 2001."""
    if day is None:
        return None
    return int(datetime.combine(day, time(12), tzinfo=UTC).timestamp()) - CORE_DATA_EPOCH


class InvestmentStore:
    """Builds the file. Every ``add_*`` returns the new row's primary key."""

    def __init__(self, path: Path, *, model_version: str = "ModelBundle 1") -> None:
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        self.db.executemany(
            "INSERT INTO Z_PRIMARYKEY VALUES (?, ?, ?, 0)",
            [(ent, name, parent) for name, (ent, parent) in ENTITIES.items()],
        )
        self.db.execute(
            "INSERT INTO Z_METADATA VALUES (1, 'synthetic', ?)",
            (plistlib.dumps({"NSStoreModelVersionIdentifiers": [model_version]}),),
        )
        self._positions: dict[tuple[int, int], int] = {}
        self._lots: dict[int, int] = {}
        self._held: dict[int, Decimal] = {}
        self._order = 0
        self._tags: dict[str, int] = {}
        self._payees: dict[str, int] = {}
        self._next_quicken_id = 5000
        self.opening_payee = self._insert(
            "INSERT INTO ZUSERPAYEE (Z_ENT, ZNAME, ZINTERNALNAME) VALUES (?, ?, ?)",
            (ENTITIES["UserPayee"][0], "Opening Balance", "Opening Balance"),
        )

    def _insert(self, sql: str, params: tuple[object, ...]) -> int:
        cursor = self.db.execute(sql, params)
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def close(self) -> Path:
        self.db.commit()
        self.db.close()
        return self.path

    # -- reference rows ------------------------------------------------------

    def add_account(
        self,
        name: str,
        type_name: str = "BROKERAGENORMAL",
        *,
        closed_on: date | None = None,
        currency: str | None = "USD",
    ) -> int:
        return self._insert(
            "INSERT INTO ZACCOUNT (Z_ENT, ZNAME, ZTYPENAME, ZCLOSED, ZCLOSEDDATE, ZCURRENCY,"
            " ZDELETIONCOUNT) VALUES (?, ?, ?, ?, ?, ?, 0)",
            (
                ENTITIES["Account"][0],
                name,
                type_name,
                1 if closed_on else 0,
                stamp(closed_on),
                currency,
            ),
        )

    def add_security(self, name: str, ticker: str | None = None) -> int:
        return self._insert(
            "INSERT INTO ZSECURITY (Z_ENT, ZNAME, ZTICKER, ZDELETIONCOUNT) VALUES (?, ?, ?, 0)",
            (ENTITIES["Security"][0], name, ticker),
        )

    def add_category(
        self, name: str, kind: int = 0, *, parent: int | None = None, internal: str | None = None
    ) -> int:
        """A category (``kind``: 0 Quicken's own, ``EXPENSE``, ``INCOME``),
        added once per path."""
        key = f"{parent}:{name}"
        if key not in self._tags:
            self._tags[key] = self._insert(
                "INSERT INTO ZTAG (Z_ENT, ZNAME, ZINTERNALNAME, ZTYPE, ZPARENTCATEGORY)"
                " VALUES (?, ?, ?, ?, ?)",
                (ENTITIES["CategoryTag"][0], name, internal, kind, parent),
            )
        return self._tags[key]

    def add_payee(self, name: str) -> int:
        if name not in self._payees:
            self._payees[name] = self._insert(
                "INSERT INTO ZUSERPAYEE (Z_ENT, ZNAME) VALUES (?, ?)",
                (ENTITIES["UserPayee"][0], name),
            )
        return self._payees[name]

    def add_split(self, security: int, day: date, ratio: tuple[str, str]) -> int:
        """A split downloaded with the quotes (numerator, denominator)."""
        return self._insert(
            "INSERT INTO ZSECURITYSPLIT (Z_ENT, ZSECURITY, ZSPLITDATE, ZNUMERATOR, ZDENOMINATOR,"
            " ZDELETIONCOUNT) VALUES (?, ?, ?, ?, ?, 0)",
            (ENTITIES["SecuritySplit"][0], security, stamp(day), ratio[0], ratio[1]),
        )

    def _line(self, row: int, amount: str, category: int | None, sequence: int = 0) -> int:
        """A line of ``row``; returns its quicken id (what a transfer names)."""
        self._next_quicken_id += 1
        self._insert(
            "INSERT INTO ZCASHFLOWTRANSACTIONENTRY (Z_ENT, ZPARENT, ZQUICKENID, ZSEQUENCENUMBER,"
            " ZAMOUNT, ZCATEGORYTAG, ZDELETIONCOUNT) VALUES (?, ?, ?, ?, ?, ?, 0)",
            (
                ENTITIES["CashFlowTransactionEntry"][0],
                row,
                self._next_quicken_id,
                sequence,
                amount,
                category,
            ),
        )
        return self._next_quicken_id

    def add_transfer(
        self,
        from_account: int,
        to_account: int,
        day: date,
        amount: str,
        *,
        arrives: date | None = None,
    ) -> tuple[int, int]:
        """Money moved between two accounts: a register row on each side,
        their lines naming each other, as Quicken links a transfer. ``amount``
        is above zero; ``arrives`` is the receiving row's date when it
        differs. Returns the two rows."""
        out = self._cash_row(from_account, day, f"-{amount}")
        into = self._cash_row(to_account, arrives or day, amount)
        transfer = self.add_category("Transfer", internal="Transfer")
        out_line = self._line(out, f"-{amount}", transfer)
        in_line = self._line(into, amount, transfer)
        self.db.execute(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = ? WHERE ZQUICKENID = ?",
            (str(in_line), out_line),
        )
        self.db.execute(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = ? WHERE ZQUICKENID = ?",
            (str(out_line), in_line),
        )
        return out, into

    def _cash_row(
        self,
        account: int,
        day: date,
        amount: str,
        *,
        payee: int | None = None,
        reminder: bool = False,
    ) -> int:
        entity = "SmartCashFlowTransaction" if reminder else "CashFlowTransaction"
        self._order += 1
        return self._insert(
            "INSERT INTO ZTRANSACTION (Z_ENT, ZACCOUNT, ZENTEREDDATE, ZAMOUNT, ZORDERID,"
            " ZDELETIONCOUNT, ZUSERPAYEE, ZRECONCILESTATUS) VALUES (?, ?, ?, ?, ?, 0, ?, 2)",
            (ENTITIES[entity][0], account, stamp(day), amount, self._order, payee),
        )

    def add_quote(self, security: int, day: date, close: str) -> int:
        return self._insert(
            "INSERT INTO ZSECURITYQUOTE (Z_ENT, ZSECURITY, ZQUOTEDATE, ZCLOSINGPRICE,"
            " ZDELETIONCOUNT) VALUES (?, ?, ?, ?, 0)",
            (ENTITIES["SecurityQuote"][0], security, stamp(day), close),
        )

    def position(self, account: int, security: int) -> int:
        """The position of ``security`` in ``account``, added on first use
        with its one lot."""
        key = (account, security)
        if key not in self._positions:
            pk = self._insert(
                "INSERT INTO ZPOSITION (Z_ENT, ZACCOUNT, ZSECURITY, ZDELETIONCOUNT)"
                " VALUES (?, ?, ?, 0)",
                (ENTITIES["Position"][0], account, security),
            )
            self._positions[key] = pk
            self._held[pk] = Decimal(0)
            self._lots[pk] = self._insert(
                "INSERT INTO ZLOT (Z_ENT, ZPOSITION, ZLATESTUNITS, ZDELETIONCOUNT)"
                " VALUES (?, ?, '0', 0)",
                (ENTITIES["Lot"][0], pk),
            )
        return self._positions[key]

    # -- rows ----------------------------------------------------------------

    def add_cash(
        self,
        account: int,
        day: date,
        amount: str,
        *,
        category: int | None = None,
        payee: str | None = None,
        opening: bool = False,
        reminder: bool = False,
    ) -> int:
        """A register row of ``account`` with one line: a fee, interest, an
        opening balance (``opening``). Without a ``category`` it carries
        Quicken's own Uncategorized."""
        payee_pk = self.opening_payee if opening else (self.add_payee(payee) if payee else None)
        row = self._cash_row(account, day, amount, payee=payee_pk, reminder=reminder)
        if category is None:
            category = self.add_category("Uncategorized", internal="Uncategorized")
        self._line(row, amount, category)
        return row

    def add_action(
        self,
        account: int,
        security: int | None,
        day: date,
        action: int,
        *,
        units: str = "0",
        amount: str = "0",
        ratio: tuple[str, str] = ("1", "1"),
        moves_shares: bool | None = None,
        deleted: bool = False,
        order: int | None = None,
        cost_basis: str = "0",
    ) -> int:
        """An investment row. ``units`` is the signed share change, ``amount``
        the signed cash effect, ``ratio`` (numerator, denominator) a split's.
        ``moves_shares`` says whether the file's lot table records it (by
        default: the share-moving actions and any split do). ``cost_basis``
        is what a reinvestment spent on its shares."""
        position = self.position(account, security) if security is not None else None
        if order is None:
            self._order += 1
            order = self._order
        pk = self._insert(
            "INSERT INTO ZTRANSACTION (Z_ENT, ZACCOUNT, ZENTEREDDATE, ZAMOUNT, ZTYPE, ZUNITS,"
            " ZPOSITION, ZNUMERATOR, ZDENOMINATOR, ZORDERID, ZDELETIONCOUNT, ZCOSTBASIS)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ENTITIES["InvestmentTransaction"][0],
                account,
                stamp(day),
                amount,
                action,
                units,
                position,
                ratio[0],
                ratio[1],
                order,
                1 if deleted else 0,
                cost_basis,
            ),
        )
        # Its one line carries the row's amount under Quicken's own category
        # for the action (a reinvestment's line is zero).
        name, kind = _ACTION_TAGS.get(action, ("Uncategorized", 0))
        self._line(pk, amount, self.add_category(name, kind, internal=name))
        split = ratio[0] != ratio[1]
        if moves_shares is None:
            moves_shares = split or (
                action in (ADD_SHARES, BUY, REINVEST_GAIN, REINVEST_DIVIDEND, REMOVE_SHARES, SELL)
                and Decimal(units) != 0
            )
        if position is not None and moves_shares and not deleted:
            if split:
                self._held[position] = (
                    self._held[position] * Decimal(ratio[0]) / Decimal(ratio[1])
                ).quantize(Decimal("0.000001"))  # a split rounds to six places
            else:
                self._held[position] += Decimal(units)
            self.db.execute(
                "UPDATE ZLOT SET ZLATESTUNITS = ? WHERE Z_PK = ?",
                (str(self._held[position]), self._lots[position]),
            )
            self._insert(
                "INSERT INTO ZLOTMOD (Z_ENT, ZLOT, ZTRANSACTION, ZAFTERPOSITIONUNITS)"
                " VALUES (?, ?, ?, ?)",
                (ENTITIES["LotMod"][0], self._lots[position], pk, str(self._held[position])),
            )
        return pk

    def break_lots(self, account: int, security: int, units: str) -> None:
        """Make the file's lots say the position holds ``units``, whatever
        its rows add up to."""
        position = self.position(account, security)
        self.db.execute(
            "UPDATE ZLOT SET ZLATESTUNITS = ? WHERE Z_PK = ?", (units, self._lots[position])
        )
