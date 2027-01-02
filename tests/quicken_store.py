"""A small Core Data-shaped SQLite file for the Quicken for Mac reader's tests
(issue #810): only the tables and columns the reader uses, filled with
synthetic rows. Nothing here comes from a real Quicken file.

Amounts go in as decimal text. The amount columns are declared ``DECIMAL``, as
Core Data declares them, so SQLite itself stores a float (or an integer for a
whole amount) exactly as a real file holds one, and no test handles a float.

The entity numbers are deliberately not the ones any Quicken version uses:
the reader must find entities by name.
"""

import plistlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

CORE_DATA_EPOCH = 978307200

ENTITIES = {
    # name: (id, parent id)
    "Account": (3, 0),
    "CashFlowTransactionEntry": (7, 0),
    "QuickFillRuleSplitEntry": (9, 0),
    "Tag": (20, 0),
    "CashFlowTag": (21, 20),
    "CategoryTag": (22, 21),
    "UserTag": (23, 21),
    "Transaction": (30, 0),
    "CashFlowTransaction": (31, 30),
    "SmartCashFlowTransaction": (32, 31),
    "InvestmentTransaction": (33, 30),
    "UserPayee": (40, 0),
}

SCHEMA = """
CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER PRIMARY KEY, Z_NAME VARCHAR, Z_SUPER INTEGER,
  Z_MAX INTEGER);
CREATE TABLE Z_METADATA (Z_VERSION INTEGER PRIMARY KEY, Z_UUID VARCHAR(255), Z_PLIST BLOB);
CREATE TABLE ZACCOUNT (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZNAME VARCHAR,
  ZTYPENAME VARCHAR, ZCLOSED INTEGER, ZCLOSEDDATE TIMESTAMP, ZCURRENCY VARCHAR);
CREATE TABLE ZUSERPAYEE (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZNAME VARCHAR,
  ZINTERNALNAME VARCHAR);
CREATE TABLE ZTAG (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZNAME VARCHAR,
  ZINTERNALNAME VARCHAR, ZTYPE INTEGER, ZPARENTCATEGORY INTEGER, ZUSERDESCRIPTION VARCHAR,
  ZCOLORSTRING VARCHAR, ZHIDDEN INTEGER);
CREATE TABLE Z_7USERTAGS (Z_7CASHFLOWTRANSACTIONENTRIES INTEGER, Z_23USERTAGS INTEGER,
  PRIMARY KEY (Z_7CASHFLOWTRANSACTIONENTRIES, Z_23USERTAGS));
CREATE TABLE Z_9USERTAGS (Z_9QUICKFILLRULESPLITENTRIES INTEGER, Z_23USERTAGS1 INTEGER,
  PRIMARY KEY (Z_9QUICKFILLRULESPLITENTRIES, Z_23USERTAGS1));
CREATE TABLE ZTRANSACTION (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZACCOUNT INTEGER,
  ZTARGETACCOUNT INTEGER, ZENTEREDDATE TIMESTAMP, ZPOSTEDDATE TIMESTAMP, ZAMOUNT DECIMAL,
  ZUSERPAYEE INTEGER, ZNOTE VARCHAR, ZCHECKNUMBER VARCHAR, ZRECONCILESTATUS INTEGER,
  ZDATASOURCE VARCHAR, ZDELETIONCOUNT INTEGER);
CREATE TABLE ZCASHFLOWTRANSACTIONENTRY (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER,
  ZPARENT INTEGER, ZQUICKENID INTEGER, ZSEQUENCENUMBER INTEGER, ZAMOUNT DECIMAL,
  ZCATEGORYTAG INTEGER, ZTRANSFER VARCHAR, ZNOTE VARCHAR, ZDELETIONCOUNT INTEGER);
"""

UNCLEARED, CLEARED, RECONCILED = 0, 1, 2


def stamp(day: date | None) -> int | None:
    """A calendar day as Quicken stores it: 12:00 UTC, seconds from 2001."""
    if day is None:
        return None
    return int(datetime.combine(day, time(12), tzinfo=UTC).timestamp()) - CORE_DATA_EPOCH


@dataclass(frozen=True)
class Line:
    """One line of a row to add: a category line, or a transfer line once
    :meth:`QuickenStore.link` has joined it to the other account's line."""

    amount: str
    category: int | None = None
    memo: str | None = None


class QuickenStore:
    """Builds the file. Every ``add_*`` returns the new row's primary key;
    :meth:`row` returns ``(transaction pk, [line quicken ids])``."""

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
        self._next_quicken_id = 1000
        self._payees: dict[str, int] = {}
        # Quicken's own categories, as every file has them.
        self.transfer_tag = self.add_category("Transfer", kind=None, internal="Transfer")
        self.adjustment_tag = self.add_category("Adjustment", kind=None, internal="Adjustment")
        self.uncategorized_tag = self.add_category(
            "Uncategorized", kind=None, internal="Uncategorized"
        )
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
        type_name: str = "CHECKING",
        *,
        closed_on: date | None = None,
        currency: str | None = "USD",
    ) -> int:
        return self._insert(
            "INSERT INTO ZACCOUNT (Z_ENT, ZNAME, ZTYPENAME, ZCLOSED, ZCLOSEDDATE, ZCURRENCY)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                ENTITIES["Account"][0],
                name,
                type_name,
                1 if closed_on else 0,
                stamp(closed_on),
                currency,
            ),
        )

    def add_category(
        self,
        name: str,
        *,
        parent: int | None = None,
        kind: str | None = "expense",
        internal: str | None = None,
    ) -> int:
        tag_type = {"expense": 1, "income": 2, None: 0}[kind]
        return self._insert(
            "INSERT INTO ZTAG (Z_ENT, ZNAME, ZINTERNALNAME, ZTYPE, ZPARENTCATEGORY)"
            " VALUES (?, ?, ?, ?, ?)",
            (ENTITIES["CategoryTag"][0], name, internal, tag_type, parent),
        )

    def add_user_tag(
        self, name: str, *, description: str | None = None, hidden: bool = False
    ) -> int:
        """A tag that is not a category (Quicken's free-form tags)."""
        return self._insert(
            "INSERT INTO ZTAG (Z_ENT, ZNAME, ZUSERDESCRIPTION, ZHIDDEN) VALUES (?, ?, ?, ?)",
            (ENTITIES["UserTag"][0], name, description, int(hidden)),
        )

    def tag(self, line: int, *tags: int) -> None:
        """Put user tags on a line (by quicken id), as Quicken does: in the
        table Core Data makes for the two entities, named by their numbers."""
        self.db.executemany(
            "INSERT INTO Z_7USERTAGS SELECT Z_PK, ? FROM ZCASHFLOWTRANSACTIONENTRY"
            " WHERE ZQUICKENID = ?",
            [(tag, line) for tag in tags],
        )

    def tag_rule(self, line_pk: int, tag: int) -> None:
        """A tag of one of Quicken's own rules, in the other table of that
        shape. ``line_pk`` can be the key of a register line too."""
        self._insert("INSERT INTO Z_9USERTAGS VALUES (?, ?)", (line_pk, tag))

    def payee(self, name: str | None) -> int | None:
        if name is None:
            return None
        if name not in self._payees:
            self._payees[name] = self._insert(
                "INSERT INTO ZUSERPAYEE (Z_ENT, ZNAME) VALUES (?, ?)",
                (ENTITIES["UserPayee"][0], name),
            )
        return self._payees[name]

    # -- rows ----------------------------------------------------------------

    def row(
        self,
        account: int,
        day: date,
        amount: str,
        *,
        payee: str | None = None,
        memo: str | None = None,
        check: str | None = None,
        status: int | None = RECONCILED,
        lines: list[Line] | None = None,
        category: int | None = None,
        entity: str = "CashFlowTransaction",
        posted: date | None = None,
        datasource: str | None = None,
        payee_pk: int | None = None,
    ) -> tuple[int, list[int]]:
        """A register row. Without ``lines`` it gets one line of the whole
        amount in ``category`` (Quicken's Uncategorized when None)."""
        Decimal(amount)  # a typo fails here, not as a silent NULL
        pk = self._insert(
            "INSERT INTO ZTRANSACTION (Z_ENT, ZACCOUNT, ZENTEREDDATE, ZPOSTEDDATE, ZAMOUNT,"
            " ZUSERPAYEE, ZNOTE, ZCHECKNUMBER, ZRECONCILESTATUS, ZDATASOURCE, ZDELETIONCOUNT)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (
                ENTITIES[entity][0],
                account,
                stamp(day),
                stamp(posted),
                amount,
                payee_pk if payee_pk is not None else self.payee(payee),
                memo,
                check,
                status,
                datasource,
            ),
        )
        if entity == "InvestmentTransaction":
            return pk, []
        if lines is None:
            lines = [Line(amount, category if category is not None else self.uncategorized_tag)]
        ids = []
        for sequence, line in enumerate(lines, start=1):
            Decimal(line.amount)
            self._next_quicken_id += 1
            self._insert(
                "INSERT INTO ZCASHFLOWTRANSACTIONENTRY (Z_ENT, ZPARENT, ZQUICKENID,"
                " ZSEQUENCENUMBER, ZAMOUNT, ZCATEGORYTAG, ZNOTE, ZDELETIONCOUNT)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    ENTITIES["CashFlowTransactionEntry"][0],
                    pk,
                    self._next_quicken_id,
                    sequence,
                    line.amount,
                    line.category,
                    line.memo,
                ),
            )
            ids.append(self._next_quicken_id)
        return pk, ids

    def link(self, line_a: int, line_b: int) -> None:
        """Join two lines (by quicken id) as the two sides of one transfer:
        each names the other, and both take Quicken's Transfer category."""
        for mine, other in ((line_a, line_b), (line_b, line_a)):
            self.db.execute(
                "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = ?, ZCATEGORYTAG = ?"
                " WHERE ZQUICKENID = ?",
                (str(other), self.transfer_tag, mine),
            )

    def transfer(
        self,
        source: int,
        target: int,
        day: date,
        amount: str,
        *,
        target_day: date | None = None,
        payee: str | None = None,
        memo: str | None = None,
        status: int | None = RECONCILED,
        target_status: int | None = None,
    ) -> None:
        """Move ``amount`` (positive) from ``source`` to ``target``: one row
        in each register, linked. ``target_day`` gives the receiving side its
        own date."""
        _, (out_line,) = self.row(source, day, f"-{amount}", payee=payee, memo=memo, status=status)
        _, (in_line,) = self.row(
            target,
            target_day or day,
            amount,
            payee=payee,
            memo=memo,
            status=status if target_status is None else target_status,
        )
        self.link(out_line, in_line)

    def opening(self, account: int, day: date, amount: str) -> int:
        pk, _ = self.row(
            account,
            day,
            amount,
            payee_pk=self.opening_payee,
            category=self.adjustment_tag,
            datasource="OPENING",
        )
        return pk

    def reminder(self, target: int, day: date, amount: str, *, payee: str) -> int:
        """A scheduled reminder: no register account, a target account."""
        pk, _ = self.row(
            target, day, amount, payee=payee, status=None, entity="SmartCashFlowTransaction"
        )
        self.db.execute(
            "UPDATE ZTRANSACTION SET ZACCOUNT = NULL, ZTARGETACCOUNT = ? WHERE Z_PK = ?",
            (target, pk),
        )
        return pk

    def investment(self, account: int, day: date, amount: str | None = None) -> int:
        pk, _ = self.row(
            account, day, amount or "0", status=CLEARED, entity="InvestmentTransaction"
        )
        if amount is None:
            self.db.execute("UPDATE ZTRANSACTION SET ZAMOUNT = NULL WHERE Z_PK = ?", (pk,))
        return pk

    def delete(self, transaction: int) -> None:
        """Leave a tombstone, as Quicken does: the row loses its account and
        its lines lose their parent."""
        self.db.execute(
            "UPDATE ZTRANSACTION SET ZDELETIONCOUNT = 1, ZACCOUNT = NULL WHERE Z_PK = ?",
            (transaction,),
        )
        self.db.execute(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZDELETIONCOUNT = 1, ZPARENT = NULL"
            " WHERE ZPARENT = ?",
            (transaction,),
        )

    def sql(self, statement: str, params: tuple[object, ...] = ()) -> None:
        """An escape hatch for the odd case a test needs (a float sum computed
        by SQLite, a dangling link)."""
        self.db.execute(statement, params)
