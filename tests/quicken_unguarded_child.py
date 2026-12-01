"""Test only (#878): the reader's child with its guards switched off, so the
tests can prove the outer layer (kernel limits, the deadline) holds when the
guards inside it are missing. The product's own connection settings are
applied, then views are enabled again, the authorizer, the value limits and
the time budget removed, and every name a reader uses taken as a plain
table: a view in the file then runs. ``--temp-file`` also moves SQLite's
scratch space back to a file, to prove the file-size limit. Run by
tests/test_quicken_reader.py in place of the real child; no code in
``purser/`` names this file."""

import sqlite3
import sys

temp_file = sys.argv[1] == "--temp-file"
if temp_file:
    sys.argv.pop(1)
sys.path.insert(0, sys.argv.pop(1))

from purser.core import quicken_mac  # noqa: E402

product_harden = quicken_mac._harden


def harden(connection: sqlite3.Connection, reads: object, budget: float) -> None:
    product_harden(connection, reads, budget)  # type: ignore[arg-type]
    connection.set_authorizer(None)
    connection.set_progress_handler(None, 0)
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, True)
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000_000)
    if temp_file:
        connection.execute("PRAGMA temp_store = FILE")


def refuse_nothing(_path: object, connection: object, names: object) -> None:
    plain = getattr(connection, "plain_tables")  # noqa: B009
    plain.update(quicken_mac._fold(name) for name in names)  # type: ignore[attr-defined]


quicken_mac._harden = harden  # type: ignore[assignment]
quicken_mac._refuse_what_is_not_a_table = refuse_nothing  # type: ignore[assignment]

from purser.quicken_reader import child_main  # noqa: E402

raise SystemExit(child_main(sys.argv[1:]))
