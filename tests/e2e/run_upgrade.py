"""Disposable cross-version upgrade and rollback drill (#428).

Run via:
  uv run --group e2e python tests/e2e/run_upgrade.py \
      --old-image ghcr.io/mlamoure/purser:v2026.12.6 --new-image purser:dev

For a pre-write-scope image, add --legacy-scopes to exercise conversion from
the retired propose scope. Current-release upgrades preserve read/write scopes.

1. The OLD image takes first-run setup and real writes over REST: accounts, a
   category, posted and pending transactions (encrypted narrative), a schedule,
   and an agent token with the scopes accepted by that version.
2. A pre-upgrade logical backup is taken (the documented rollback point).
3. The NEW image's API and worker start at the same moment against that
   database: startup migrations must run once, and both must come up healthy.
4. The upgraded data must answer exactly as before (balances, rows, decrypted
   narrative); the old agent token keeps working with read/write scopes.
   For the 2026.12.0 baseline (``--backed-splits``, #1042) the old image also holds
   split backing (decisions 118/180): a posted backer, two pending backers
   of one line, an automatic attach and a rejected card. The upgrade turns
   each backed line into a merge: every account's and every category's total
   must be identical, and the conversion must have made exactly those
   merges.
5. Rollback rehearsal: the pre-upgrade backup restores into a fresh database
   and the OLD image serves it, with the same key, exactly as before.

Only uniquely named, labelled test resources are created and removed. Never
point this at production volumes, credentials or databases.
"""

import argparse
import http.cookiejar
import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from run_docker import docker, setup_code, snapshot, wait_app, wait_database

ADMIN = {"email": "upgrade@example.com", "password": "synthetic-upgrade-password"}
NARRATIVE = "Upgrade drill encrypted narrative"


class Client:
    def __init__(self, url: str, token: str | None = None) -> None:
        self.url = url
        self.token = token
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=20) as response:
                return response.status, _body(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, _body(exc.read())

    def ok(self, method: str, path: str, body: Any = None) -> Any:
        status, payload = self.call(method, path, body)
        if status not in (200, 201):
            raise RuntimeError(f"{method} {path} -> {status}: {payload}")
        return payload


def _body(raw: bytes) -> Any:
    """JSON when the server sent JSON; an error page (a 500 during a database
    outage, say) comes back as text."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace")


def seed(
    url: str, code: str | None, *, legacy_scopes: bool = False, narrative_field: str = "description"
) -> str:
    """First-run setup and writes; returns the agent token. ``code`` is the
    setup code the instance printed to its log at start (#657); a version
    that predates the code printed none and takes none. A baseline older than
    2026.12.6 takes the narrative as description; later ones take memo."""
    admin = Client(url)
    admin.ok("POST", "/auth/setup", {**ADMIN, "setup_code": code} if code else ADMIN)
    for account in (
        {"name": "Upgrade Checking", "type": "checking", "path": "assets.upgrade_checking"},
        {"name": "Upgrade Card", "type": "credit_card", "path": "liabilities.upgrade_card"},
    ):
        admin.ok("POST", "/accounts", account)
    admin.ok(
        "POST",
        "/categories",
        {"name": "Upgrade Groceries", "type": "category_expense", "path": "expenses.upgrade_food"},
    )
    for amount, status, account in (
        ("-41.27", "posted", "assets.upgrade_checking"),
        ("-12.09", "pending", "assets.upgrade_checking"),
        ("-88.40", "posted", "liabilities.upgrade_card"),
    ):
        admin.ok(
            "POST",
            "/transactions",
            {
                "account": account,
                "category": "expenses.upgrade_food",
                "amount": amount,
                "date": "2026-07-15",
                "status": status,
                "payee": "Example Grocer",
                narrative_field: NARRATIVE,
            },
        )
    admin.ok(
        "POST",
        "/schedules",
        {
            "name": "Upgrade rent",
            "account": "assets.upgrade_checking",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=1",
            "amount": "-1200.00",
            "category": "expenses.upgrade_food",
        },
    )
    minted = admin.ok(
        "POST",
        "/tokens",
        {"name": "upgrade-agent", "scopes": ["read", "propose" if legacy_scopes else "write"]},
    )
    return str(minted["token"])


# Split backing in the old image (#1042's upgrade): written by the old
# image's own code, run inside its container. Synthetic names only.
BACKED_SPLITS_SEED = """
import uuid
from datetime import timedelta
from decimal import Decimal as D

from purser import appsettings, clock, ledger, split_backing, splits, suggestions
from purser.core import ledger as core
from purser.db import get_sessionmaker
from purser.models import ApiToken, Suggestion

S = get_sessionmaker()()
token = S.query(ApiToken).filter(ApiToken.name == "upgrade-agent").one()
today = clock.ledger_today()
pay_acct = ledger.create_account(
    S, name="Upgrade Pay", type_="checking", path="assets.upgrade_pay", actor_token_id=None
)
plan = ledger.create_account(
    S, name="Upgrade Plan", type_="savings", path="assets.upgrade_plan", actor_token_id=None
)
salary = ledger.ensure_category_path(S, "income.upgrade_salary", actor_token_id=None)
misc = ledger.ensure_category_path(S, "income.uncategorized", actor_token_id=None)


def row(account, amount, days, status="posted"):
    return ledger.create_flat_transaction(
        S, account_ref=str(account.id), category_ref=str(misc.id if D(amount) > 0 else salary.id),
        amount=D(amount), date=today - timedelta(days=days), payee_name="Example Payroll",
        requested_status=core.Status(status), origin=core.Origin.IMPORT, token=None,
        content_hash=uuid.uuid4().hex,
    )


def split(pay, amount, line, backing=()):
    return splits.split_transaction(
        S, tx_id=pay.id, token=token,
        lines=[
            splits.LineInput("income.upgrade_salary", D(amount) - D(line)),
            splits.LineInput("[assets.upgrade_plan]", D(line), backing_ids=tuple(backing)),
        ],
    )


# A posted backer, and a line backed by two pending rows (one per fund).
posted = row(plan, "100.00", 15)
split(row(pay_acct, "700.00", 20), "700.00", "-100.00", [posted.id])
fund_a, fund_b = row(plan, "30.00", 18, "pending"), row(plan, "20.00", 18, "pending")
split(row(pay_acct, "950.00", 19), "950.00", "-50.00", [fund_a.id, fund_b.id])
# A card the person rejected: the line stays unbacked beside its row.
split(row(pay_acct, "500.00", 5), "500.00", "-40.00")
row(plan, "40.00", 4)
split_backing.sync_cards(S)
card = S.query(Suggestion).filter(Suggestion.kind == "split_backing").one()
suggestions.decide(S, suggestion_id=card.id, decision="reject", token=token)
# An automatic attach.
split(row(pay_acct, "640.00", 6), "640.00", "-60.00")
row(plan, "60.00", 3)
appsettings.set_values(S, {"split_backing_auto_attach": True}, actor_token_id=None)
S.commit()
appsettings.invalidate()
attached = split_backing.attach_arrivals(S)
assert attached == 1, attached
S.commit()
print("seeded backed splits")
"""


def seed_backed_splits(container: str) -> None:
    """The old image's split backing, written by its own code (#1042)."""
    out = docker(
        "exec", "-i", container, "/app/.venv/bin/python", "-", data=BACKED_SPLITS_SEED.encode()
    )
    if b"seeded backed splits" not in out:
        raise RuntimeError(f"seeding the backed splits failed: {out!r}")


TOTALS = (
    "SELECT a.path::text || '=' || COALESCE(SUM(p.amount) FILTER (WHERE t.id IS NOT NULL), 0) "
    "FROM accounts a LEFT JOIN postings p ON p.account_id = a.id "
    "LEFT JOIN transactions t ON t.id = p.transaction_id AND t.status IN ('pending', 'posted') "
    "WHERE a.path::text <> 'equity.split_clearing' GROUP BY a.path ORDER BY a.path"
)


def observe(url: str, *, narrative_field: str = "description") -> dict[str, Any]:
    """What a user sees: balances, rows (with decrypted narrative), schedules."""
    admin = Client(url)
    admin.ok("POST", "/auth/login", ADMIN)
    accounts = admin.ok("GET", "/accounts?include_balances=true")
    page = admin.ok("GET", "/transactions?limit=200")
    schedules = admin.ok("GET", "/schedules")
    return {
        "balances": sorted((a["path"], a.get("balance")) for a in accounts),
        "rows": sorted(
            (t["date"], t["amount"], t["status"], t[narrative_field], t["payee"])
            for t in page["items"]
        ),
        "schedules": sorted((s["name"], s["status"]) for s in schedules),
    }


def _plain(rows: list[Any]) -> list[Any]:
    """The drill's own rows: not the backed splits' payroll and plan rows,
    nor the reversals of their corrections (a conversion writes a correction
    pair per split and per record, by design)."""
    return [
        r
        for r in rows
        if r[4] != "Example Payroll" and not str(r[3] or "").startswith("Reversal of ")
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-image", required=True)
    parser.add_argument("--new-image", required=True)
    parser.add_argument("--postgres-image", default="postgres:16")
    parser.add_argument(
        "--legacy-scopes",
        action="store_true",
        help="The old image predates write scope; require scope conversion during migration",
    )
    parser.add_argument(
        "--backed-splits",
        action="store_true",
        help="For the 2026.12.0 baseline, seed backed splits and "
        "check that the upgrade converts them to merges with identical totals (#1042)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Fixed port when Docker runs remotely (tunnel it to this host's 127.0.0.1)",
    )
    args = parser.parse_args()
    # Memo replaced description on manual writes in 2026.12.6 (#1487); the
    # flags below name the older baselines.
    narrative = "description" if args.legacy_scopes or args.backed_splits else "memo"
    prefix = "purser-upgrade-" + uuid.uuid4().hex[:10]
    network = prefix + "-net"
    db, rollback_db = prefix + "-db", prefix + "-rollback"
    label = "purser.hardening.disposable=true"
    containers: list[str] = []
    port = args.port
    if not port:
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="purser-upgrade-") as temp:
        key = docker("run", "--rm", args.new_image, "keygen").decode().strip()
        db_password = uuid.uuid4().hex
        db_env = Path(temp) / "database.env"
        db_env.write_text(
            f"POSTGRES_USER=purser\nPOSTGRES_DB=purser\nPOSTGRES_PASSWORD={db_password}\n"
        )
        db_env.chmod(0o600)
        app_env = Path(temp) / "app.env"

        def configure(database: str) -> None:
            app_env.write_text(
                f"PURSER_DATABASE_URL=postgresql+psycopg://purser:{db_password}@{database}:5432/purser\n"
                f"PURSER_ENCRYPTION_KEY={key}\nPURSER_PUBLIC_URL={url}\n"
                "PURSER_DISABLE_SCHEDULER=true\n"
            )
            app_env.chmod(0o600)

        def start_database(name: str) -> None:
            containers.append(name)
            docker(
                "run", "-d", "--name", name, "--label", label, "--network", network,
                "--env-file", str(db_env), args.postgres_image,
            )  # fmt: skip
            wait_database(name)

        def start(name: str, image: str, *command: str, publish: bool) -> None:
            containers.append(name)
            ports = ["-p", f"127.0.0.1:{port}:8000"] if publish else []
            docker(
                "run", "-d", "--name", name, "--label", label, "--network", network,
                "--env-file", str(app_env), "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", *ports, image, *command,
            )  # fmt: skip

        def stop(name: str) -> None:
            docker("rm", "-f", name)
            containers.remove(name)

        def sql(database: str, query: str) -> str:
            out = docker("exec", database, "psql", "-U", "purser", "-At", "-c", query)
            return out.decode().strip()

        docker("network", "create", "--label", label, network)
        try:
            # 1. The old version, with real writes.
            start_database(db)
            configure(db)
            start(prefix + "-old", args.old_image, publish=True)
            wait_app(url)
            agent_token = seed(
                url,
                setup_code(prefix + "-old"),
                legacy_scopes=args.legacy_scopes,
                narrative_field=narrative,
            )
            if args.backed_splits:
                seed_backed_splits(prefix + "-old")
            before = observe(url, narrative_field=narrative)
            totals_before = sql(db, TOTALS)
            old_revision = sql(db, "SELECT version_num FROM alembic_version")
            stop(prefix + "-old")

            # 2. The pre-upgrade backup: the rollback point.
            backup = docker("exec", db, "pg_dump", "-U", "purser", "-Fc", "purser")
            backup_snapshot = snapshot(db)

            # 3. New API and worker at the same moment: migrations must run once.
            start(prefix + "-api", args.new_image, publish=True)
            start(prefix + "-worker", args.new_image, "worker", publish=False)
            wait_app(url)
            time.sleep(5)  # let the worker finish its own startup
            states = {
                name: docker("inspect", "-f", "{{.State.Status}}", name).decode().strip()
                for name in (prefix + "-api", prefix + "-worker")
            }
            assert all(state == "running" for state in states.values()), states
            new_revision = sql(db, "SELECT version_num FROM alembic_version")
            revisions = sql(db, "SELECT count(*) FROM alembic_version")
            assert revisions == "1", f"alembic_version has {revisions} rows"
            # A release may change only application code or licensing. In either
            # case the database must reach the migration head shipped in the image.
            head = docker("exec", prefix + "-api", "alembic", "heads").decode().strip()
            assert head == f"{new_revision} (head)", (new_revision, head)
            logs = "".join(
                subprocess.run(
                    ["docker", "logs", name], capture_output=True, check=False, text=True
                ).stdout
                + subprocess.run(
                    ["docker", "logs", name], capture_output=True, check=False, text=True
                ).stderr
                for name in (prefix + "-api", prefix + "-worker")
            )
            assert "Traceback" not in logs, "a startup traceback in the API or worker logs"

            # 4. The same answers, and the old agent token still works.
            after = observe(url, narrative_field=narrative)
            if args.backed_splits:
                # Every account's and category's total is identical; the
                # rows of a converted line differ by design (each backer is
                # a live record row again, each split re-pointed by a
                # correction pair), so they are checked by the merges made.
                assert sql(db, TOTALS) == totals_before, "a total moved in the conversion"
                made = sql(
                    db,
                    "SELECT count(*) || ':' || count(*) FILTER (WHERE automatic) "
                    "FROM merges WHERE converted AND unmerged_at IS NULL",
                )
                assert made == "3:1", f"converted merges (all:automatic) {made}"
                kept = sql(
                    db,
                    "SELECT count(*) FROM suggestions WHERE kind = 'split_backing' "
                    "AND status = 'rejected'",
                )
                assert kept == "1", "the rejected card's memory was lost"
                setting = sql(
                    db, "SELECT count(*) FROM app_settings WHERE key = 'split_backing_auto_attach'"
                )
                assert setting == "0", "the retired setting's row survived"
                expected = {**before, "rows": _plain(before["rows"])}
                after = {**after, "rows": _plain(after["rows"])}
            else:
                expected = before
            assert after == expected, f"upgraded data differs:\n{expected}\n{after}"
            agent = Client(url, agent_token)
            me = agent.ok("GET", "/auth/me")
            assert sorted(me["scopes"]) == ["read", "write"], me["scopes"]
            written = agent.ok(
                "POST",
                "/transactions",
                {
                    "account": "assets.upgrade_checking",
                    "category": "expenses.upgrade_food",
                    "amount": "-3.21",
                    "date": "2026-07-16",
                    "status": "posted",
                    "memo": "post-upgrade agent write",
                },
            )
            assert written["status"] == "posted" and written["origin"] == "agent", written
            assert written["memo"] == "post-upgrade agent write", written
            migrated = sql(
                db, "SELECT count(*) FROM audit_log WHERE action = 'token.scopes_migrate'"
            )
            if args.legacy_scopes:
                assert int(migrated) >= 2, "token conversions were not audited"
            else:
                assert int(migrated) == 0, "current scopes unexpectedly needed conversion"
            stop(prefix + "-worker")
            stop(prefix + "-api")

            # 5. Rollback: the pre-upgrade backup with the old image and the same key.
            start_database(rollback_db)
            docker(
                "exec", rollback_db, "psql", "-U", "purser", "-v", "ON_ERROR_STOP=1",
                "-c", "CREATE ROLE purser_read NOLOGIN",
            )  # fmt: skip
            docker(
                "exec", "-i", rollback_db, "pg_restore", "--exit-on-error", "-U", "purser",
                "-d", "purser", data=backup,
            )  # fmt: skip
            assert snapshot(rollback_db) == backup_snapshot, "the backup did not restore exactly"
            configure(rollback_db)
            start(prefix + "-rolled-back", args.old_image, publish=True)
            wait_app(url)
            assert observe(url, narrative_field=narrative) == before, (
                "the rolled-back instance answers differently"
            )
            print(
                json.dumps(
                    {
                        "old_image": args.old_image,
                        "new_image": args.new_image,
                        "migrated": f"{old_revision} -> {new_revision}",
                        "concurrent_api_and_worker": "both running, one alembic revision",
                        "data_after_upgrade": "identical (balances, rows, narrative, schedules)",
                        "old_agent_token": (
                            "converted to read+write, posts a row"
                            if args.legacy_scopes
                            else "read+write preserved, posts a row"
                        ),
                        "rollback": "pre-upgrade backup + old image + same key: identical",
                        **(
                            {"backed_splits": "3 lines converted to merges, totals identical"}
                            if args.backed_splits
                            else {}
                        ),
                    }
                )
            )
            return 0
        finally:
            for name in reversed(containers):
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
            subprocess.run(["docker", "network", "rm", network], capture_output=True, check=False)


if __name__ == "__main__":
    sys.exit(main())
