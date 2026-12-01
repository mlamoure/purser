"""Plaid Sandbox drill (#688 slice 1b): link, sync, repair and remove a Plaid
link end to end against Plaid's Sandbox, through Purser's real admin UI.

Run from a checkout with the frontend built (``cd frontend && npm run build``)::

    PLAID_SANDBOX_CLIENT_ID=... PLAID_SANDBOX_SECRET=... \\
        uv run --group e2e python tests/e2e/run_plaid_drill.py

Without both variables it prints that it is skipped and exits 0. It calls
only ``https://sandbox.plaid.com`` (Purser's Sandbox environment and the two
Sandbox-only helpers below); never a Production host and never any other
secret. Keys, tokens and link addresses are never printed.

What it does, on a throwaway Postgres container and a ``purser serve`` from
this checkout (both removed at the end):

1. First-run setup in a real browser (Playwright Chromium); the Sandbox keys
   entered in **Settings -> Connections -> Plaid**, saved and tested.
2. **Link a brokerage through Plaid**: confirm, **Open Plaid**, and Plaid's
   Hosted Link completed in the browser with Plaid's documented Sandbox test
   sign-in (First Platypus Bank); Purser's page reports the link.
3. Every investment account mapped as a brokerage account and the link
   synced; each account's holdings, value and cash compared with what Plaid
   returned (the bundle Purser archived): holdings to the column scale, the
   value equal to Plaid's balance where Plaid's cash reconciles, and the
   difference shown on the feed status where it does not. The value is the
   broker's balance with the account's investment transactions in (#688
   slice 2): the opening cash keeps it where the true-up alone would.
3b. Investment transactions (slice 2): every page archived in the sync's
   bundle and the answer whole; every row Plaid counts
   (``total_investment_transactions``) a cash row, a share movement or a
   counted skip; per mapped account one ledger row and one movement per row
   Plaid sent and its opening cash set, or (where Plaid's figures are not
   trusted) its movements recorded, its cash rows held, the reason on the
   feed status and, for a reason only the institution can change, nothing in
   Needs attention; a second full-window sync adds nothing and leaves every
   balance where it was.
4. ``/sandbox/item/reset_login`` (Sandbox only) puts the link into
   ``ITEM_LOGIN_REQUIRED``; a sync raises the Problems item **Bank
   connections**, shown on the Needs attention page.
5. **Repair** in the UI through Hosted Link's update mode: the same Item and
   access token, the same account ids, the Problems item gone after a sync.
6. **Remove from Plaid** in the UI: Plaid then answers ``ITEM_NOT_FOUND``.

Any Sandbox Item still live at the end (a failed run) is removed with
``/item/remove``. Exit 0 when every check passed, 1 otherwise.
"""

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SANDBOX = "https://sandbox.plaid.com"
ADMIN = {"email": "plaid-drill@example.com", "password": "synthetic-plaid-drill-password"}
# Plaid's documented Sandbox institution and test sign-in (plaid.com/docs/sandbox).
INSTITUTION = "First Platypus Bank"
SANDBOX_USER, SANDBOX_PASSWORD = "user_good", "pass_good"
CENT = Decimal("0.01")
VALUE = Decimal("0.0001")

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}", flush=True)
    return ok


def sandbox(endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
    """A Sandbox call with the drill's keys (headers only, never printed)."""
    request = urllib.request.Request(
        SANDBOX + endpoint,
        json.dumps(body).encode(),
        {
            "Content-Type": "application/json",
            "PLAID-CLIENT-ID": os.environ["PLAID_SANDBOX_CLIENT_ID"],
            "PLAID-SECRET": os.environ["PLAID_SANDBOX_SECRET"],
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return dict(json.loads(response.read(), parse_float=Decimal))
    except urllib.error.HTTPError as exc:
        return dict(json.loads(exc.read(), parse_float=Decimal))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ---------------------------------------------------------------------------
# Plaid's Hosted Link, driven like a person would
# ---------------------------------------------------------------------------


_SNAPSHOT = """() => {
  const shown = (e) => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const text = (e) => (e.innerText || e.getAttribute('aria-label') || '').trim();
  return {
    h1: [...document.querySelectorAll('h1')].filter(shown).map(text),
    buttons: [...document.querySelectorAll('button')].filter(shown).map(text),
    labels: [...document.querySelectorAll('label')].filter(shown).map(text),
    placeholders: [...document.querySelectorAll('input')].filter(shown)
      .map((e) => e.getAttribute('placeholder') || ''),
  };
}"""


def _link_frame(page: Any) -> tuple[Any, dict[str, list[str]]] | None:
    """The frame showing Plaid Link's content, with what it shows (one
    evaluation per frame, so a step costs a few round trips)."""
    best = None
    for frame in page.frames:
        try:
            seen = frame.evaluate(_SNAPSHOT)
        except Exception:  # frames come and go while Link navigates
            continue
        if (seen["h1"] or seen["buttons"]) and (
            best is None or len(seen["buttons"]) > len(best[1]["buttons"])
        ):
            best = (frame, seen)
    return best


def complete_hosted_link(page: Any, url: str, *, timeout: float = 300) -> bool:
    """Walk Plaid's Sandbox Hosted Link to its success screen: skip the phone
    prompt, pick First Platypus Bank, sign in with the test user (update mode
    asks for the password only), share the accounts and finish without
    saving."""
    page.goto(url)
    deadline = time.monotonic() + timeout
    artifacts = os.environ.get("PURSER_DRILL_ARTIFACTS")
    last = ""
    searched = False
    while time.monotonic() < deadline:
        time.sleep(2)
        found = _link_frame(page)
        if found is None:
            continue
        frame, seen = found
        heading = seen["h1"][0] if seen["h1"] else "(no heading)"
        if heading != last:
            last = heading
            if artifacts:
                print("  hosted link:", heading, flush=True)
                page.screenshot(path=str(Path(artifacts) / f"link-{int(time.time())}.png"))
        buttons = seen["buttons"]
        if heading.startswith("Success"):
            return True
        try:
            if "Continue without phone number" in buttons:
                frame.get_by_role("button", name="Continue without phone number").click()
            elif "Search" in seen["placeholders"] and not searched:
                frame.get_by_placeholder("Search").fill(INSTITUTION)
                searched = True
            elif heading == "Enter your password":
                # Update mode: the sign-in is known, only the password is asked.
                frame.locator("input[type=password]").first.fill(SANDBOX_PASSWORD)
                frame.get_by_role("button", name="Submit").click()
            elif "Password" in seen["labels"] or "Password" in seen["placeholders"]:
                if "Username" in seen["labels"]:
                    frame.get_by_label("Username").fill(SANDBOX_USER)
                field = frame.get_by_label("Password", exact=True)
                if not field.count():
                    field = frame.get_by_placeholder("Password", exact=True)
                field.first.fill(SANDBOX_PASSWORD)
                frame.get_by_role("button", name="Submit").click()
            elif heading == "Select your institution" and searched:
                # A search result (the Sandbox banner's copy button has the
                # same words, so the result's own heading is what is clicked).
                frame.get_by_role("heading", name=INSTITUTION, exact=True).first.click()
            elif INSTITUTION in buttons:
                # The institution itself rather than its OAuth variants.
                frame.get_by_role("button", name=INSTITUTION, exact=True).first.click()
            else:
                for name in ("Share data", "Finish without saving", "Continue", "Allow"):
                    if name in buttons:
                        frame.get_by_role("button", name=name, exact=True).first.click()
                        break
        except Exception:  # the page moved on under the click: look again
            continue
    return False


# ---------------------------------------------------------------------------
# The drill
# ---------------------------------------------------------------------------


def main() -> int:
    if not (os.environ.get("PLAID_SANDBOX_CLIENT_ID") and os.environ.get("PLAID_SANDBOX_SECRET")):
        print("skipped: set PLAID_SANDBOX_CLIENT_ID and PLAID_SANDBOX_SECRET to run the drill")
        return 0
    if not (ROOT / "frontend" / "dist" / "index.html").exists():
        print("build the frontend first: cd frontend && npm run build", file=sys.stderr)
        return 1
    from playwright.sync_api import expect, sync_playwright

    name = "purser-plaid-drill-" + uuid.uuid4().hex[:8]
    db_password = uuid.uuid4().hex
    db_port, app_port = free_port(), free_port()
    url = f"http://127.0.0.1:{app_port}"
    key = subprocess.run(
        [sys.executable, "-m", "purser.cli", "keygen"], capture_output=True, text=True, check=True
    ).stdout.strip()
    database_url = f"postgresql+psycopg://purser:{db_password}@127.0.0.1:{db_port}/purser"
    env = {
        **os.environ,
        "PURSER_DATABASE_URL": database_url,
        "PURSER_ENCRYPTION_KEY": key,
        "PURSER_PUBLIC_URL": url,
        "PURSER_HOST": "127.0.0.1",
        "PURSER_PORT": str(app_port),
        "PURSER_DISABLE_SCHEDULER": "true",
        # Plaid ships switched off (#1030); the drill turns it on.
        "PURSER_PLAID_ENABLED": "true",
    }
    tokens: list[str] = []  # Sandbox access tokens to remove if the run fails
    server: subprocess.Popen[bytes] | None = None
    log = tempfile.NamedTemporaryFile(  # noqa: SIM115 - the server writes it while the drill runs
        prefix="purser-plaid-drill-", suffix=".log", delete=False
    )
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_USER=purser",
            "-e",
            "POSTGRES_DB=purser",
            "-e",
            f"POSTGRES_PASSWORD={db_password}",
            "-p",
            f"127.0.0.1:{db_port}:5432",
            "postgres:16",
        ],
        check=True,
        capture_output=True,
    )
    try:
        for _ in range(60):
            ready = subprocess.run(
                ["docker", "exec", name, "pg_isready", "-U", "purser"], capture_output=True
            )
            if ready.returncode == 0:
                break
            time.sleep(1)
        time.sleep(2)
        server = subprocess.Popen(
            [sys.executable, "-m", "purser.cli", "serve"],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        for _ in range(120):
            try:
                urllib.request.urlopen(url + "/healthz", timeout=2)
                break
            except Exception:
                time.sleep(1)
        code = None
        for _ in range(30):
            found = re.findall(r'"setup_code": "([^"]+)"', Path(log.name).read_text())
            if found:
                code = found[-1]
                break
            time.sleep(1)
        if not check("purser serve started and printed a setup code", code is not None):
            return 1
        # The drill reads the throwaway database itself (the archived Plaid
        # answers, the link's access token for the Sandbox helpers).
        os.environ.update(PURSER_DATABASE_URL=database_url, PURSER_ENCRYPTION_KEY=key)
        from sqlalchemy import select

        from purser import crypto
        from purser.db import get_sessionmaker
        from purser.models import Connection, PlaidItem, RawFetch

        def latest_bundle(connection_id: str) -> dict[str, Any]:
            with get_sessionmaker()() as s:
                raw = s.execute(
                    select(RawFetch)
                    .where(RawFetch.connection_id == uuid.UUID(connection_id))
                    .order_by(RawFetch.fetched_at.desc())
                    .limit(1)
                ).scalar_one()
                # The bundle itself, not its account set: the drill compares
                # Purser with what Plaid returned, verbatim.
                return crypto.decrypt_json(raw.payload_enc)

        def true_up_status(connection_id: str, account_id: str) -> str | None:
            """What the latest sync's true-up did for an account (diagnostics)."""
            from purser.feed.service import _latest_sync_after

            with get_sessionmaker()() as s:
                for entry in (
                    _latest_sync_after(s, uuid.UUID(connection_id)).get("balance_true_up") or []
                ):
                    if entry.get("account_id") == account_id:
                        return str(entry.get("status"))
            return None

        def ledger_counts(mapped: dict[str, str]) -> dict[str, list[int]]:
            """Per mapped account: imported rows, share movements, opening cash
            rows (the drill's own read of its throwaway database)."""
            from sqlalchemy import func

            from purser.models import BrokerageOpeningCash, Posting, ShareMovement, Transaction

            out: dict[str, list[int]] = {}
            with get_sessionmaker()() as s:
                for external_id, account_id in mapped.items():
                    aid = uuid.UUID(account_id)
                    rows = s.scalar(
                        select(func.count(func.distinct(Transaction.id)))
                        .join(Posting, Posting.transaction_id == Transaction.id)
                        .where(Posting.account_id == aid, Transaction.origin == "import")
                    )
                    moved = s.scalar(
                        select(func.count())
                        .select_from(ShareMovement)
                        .where(ShareMovement.account_id == aid)
                    )
                    opening = s.get(BrokerageOpeningCash, aid) is not None
                    out[external_id] = [int(rows or 0), int(moved or 0), int(opening)]
            return out

        def history_status(
            connection_id: str, bundle: dict[str, Any], mapped: dict[str, str], *, inventory_fn: Any
        ) -> None:
            """The investment transactions of the latest bundle against the
            ledger, through Purser's own pure mapping of what Plaid sent."""
            from purser.feed.providers import plaid as plaid_provider

            pages = [c for c in bundle["calls"] if c["endpoint"] == plaid_provider.TRANSACTIONS_GET]
            check(
                "investment transactions requested and archived", bool(pages), f"{len(pages)} pages"
            )
            if not pages:
                return
            info = plaid_provider.history_info(bundle) or {}
            if not check(
                "Plaid answered the whole window",
                info.get("status") == plaid_provider.LISTED,
                json.dumps(info),
            ):
                return
            account_set = plaid_provider.account_set(bundle)
            accounted = sum(
                len(a.get("transactions") or []) + sum((a.get("x-skipped-rows") or {}).values())
                for a in account_set["accounts"]
            )
            check(
                "every row Plaid counted is a row, a movement or a counted skip",
                accounted == info.get("total"),
                f"{accounted} of total_investment_transactions {info.get('total')}",
            )
            counts = ledger_counts(mapped)
            waiting = {
                a["account"]: a.get("history_waiting")
                for c in inventory_fn()
                for login in c["logins"]
                for a in login["accounts"]
                if a.get("account")
            }
            for entry in account_set["accounts"]:
                account_id = mapped.get(entry["id"])
                if account_id is None:
                    continue
                rows = entry.get("transactions") or []
                cash = sum(
                    1
                    for r in rows
                    if Decimal(r["amount"]) != 0
                    and (r.get("movement") or {}).get("kind") != "cancel"
                )
                moves = sum(1 for r in rows if r.get("movement"))
                got_rows, got_moves, opening = counts[entry["id"]]
                path = call("GET", f"/accounts/{account_id}")["path"]
                if waiting.get(path):
                    # Its cash rows wait; its movements never do (#688 D1).
                    check(
                        f"{entry['name']}: cash rows held, movements recorded, the reason shown",
                        got_rows == 0 and got_moves == moves and not opening,
                        f"history_waiting {waiting[path]}, movements {got_moves}/{moves}",
                    )
                    if waiting[path] in ("unvested_holdings", "currency"):
                        status = call("GET", "/attention/summary")
                        bank = next(t for t in status["types"] if t["key"] == "bank_connections")
                        check(
                            f"{entry['name']}: a standing note, not a Needs attention item",
                            bank["count"] == 0,
                            f"bank_connections {bank['count']}",
                        )
                    continue
                check(
                    f"{entry['name']}: one cash row and one movement per row Plaid sent",
                    (got_rows, got_moves) == (cash, moves),
                    f"rows {got_rows}/{cash}, movements {got_moves}/{moves}",
                )
                check(f"{entry['name']}: its opening cash is set", bool(opening) or not cash)

        def access_token(connection_id: str) -> str | None:
            with get_sessionmaker()() as s:
                connection = s.get(Connection, uuid.UUID(connection_id))
                enc = connection.credential_enc if connection else None
                return crypto.decrypt(enc) if enc else None

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context()
            page = context.new_page()
            api = context.request

            def call(method: str, path: str, body: Any = None) -> Any:
                response = api.fetch(url + path, method=method, data=body)
                if response.status >= 400:
                    raise RuntimeError(
                        f"{method} {path} -> {response.status}: {response.text()[:300]}"
                    )
                return response.json()

            # 1. Setup and keys, through the UI.
            call("POST", "/auth/setup", {**ADMIN, "setup_code": code})
            page.goto(url + "/settings/connections")
            plaid_card = page.get_by_role("region", name="Plaid")
            expect(plaid_card).to_be_visible(timeout=30000)
            plaid_card.get_by_label("Client ID").fill(os.environ["PLAID_SANDBOX_CLIENT_ID"])
            plaid_card.get_by_label("Secret").fill(os.environ["PLAID_SANDBOX_SECRET"])
            plaid_card.get_by_label("Environment").select_option("sandbox")
            plaid_card.get_by_role("button", name="Save Plaid keys").click()
            plaid_card.get_by_role("button", name="Test these keys").click()
            page.wait_for_timeout(3000)
            status = call("GET", "/plaid")
            check(
                "keys saved in the UI (never shown back)",
                status["configured"] and status["environment"] == "sandbox",
            )
            check("keys test against the Sandbox", call("POST", "/plaid/keys/test")["ok"] is True)
            from purser.feed import plaid as plaid_client

            if not (
                status["environment"] == "sandbox"
                and plaid_client.HOSTS["sandbox"] == SANDBOX
                and call("GET", "/plaid")["environment"] == "sandbox"
            ):
                # Never link anything outside the Sandbox: stop before any
                # link step (the finally below still cleans up).
                check("the drill talks only to the Sandbox", False, "refusing to link")
                return 1
            check(
                "the page never shows the secret",
                os.environ["PLAID_SANDBOX_SECRET"] not in page.content(),
            )

            # 2. Link through the UI and Plaid's Hosted Link.
            plaid_card.get_by_role("button", name="Link a brokerage through Plaid").click()
            plaid_card.get_by_label(
                "I understand that starting this link can use one Item."
            ).check()
            plaid_card.get_by_role("button", name="Start the link").click()
            open_link = plaid_card.get_by_role("link", name="Open Plaid")
            expect(open_link).to_be_visible(timeout=30000)
            hosted = open_link.get_attribute("href") or ""
            check(
                "the Hosted Link address is Plaid's", hosted.startswith("https://secure.plaid.com/")
            )
            plaid_page = context.new_page()
            check("Hosted Link completed in the browser", complete_hosted_link(plaid_page, hosted))
            plaid_page.close()
            page.bring_to_front()  # the person comes back to Purser's tab
            session_id = call("GET", "/plaid")["sessions"][0]["id"]
            newest: dict[str, Any] = {}
            for _ in range(60):  # what the page asks every few seconds
                newest = call("POST", f"/plaid/links/{session_id}/poll")
                if newest.get("state") != "waiting":
                    break
                time.sleep(3)
            status = call("GET", "/plaid")
            check(
                "the session ended linked",
                newest.get("state") == "linked",
                f"{newest.get('state')} {newest.get('outcome') or ''}".strip(),
            )
            expect(plaid_card.get_by_text("Linked " + INSTITUTION)).to_be_visible(timeout=30000)
            check("one Plaid link stored", len(status["items"]) == 1, json.dumps(status["counts"]))
            connection_id = str(status["items"][0]["connection_id"])
            token = access_token(connection_id)
            if token:
                tokens.append(token)
            with get_sessionmaker()() as s:
                item = s.get(PlaidItem, uuid.UUID(connection_id))
                item_id = item.item_id if item else None
            check(
                "the access token is stored encrypted",
                token is not None and token.startswith("access-sandbox-"),
            )

            # 3. Map the investment accounts, sync, compare with Plaid's answer.
            discovered = call("GET", f"/connections/{connection_id}/discovered")
            check(
                "investment accounts discovered", len(discovered) > 0, f"{len(discovered)} accounts"
            )
            check(
                "Plaid's stated type proposed",
                all(
                    d["proposal"]["type"] == "brokerage"
                    and d["proposal"]["type_basis"] == "provider"
                    for d in discovered
                ),
            )
            mapped: dict[str, str] = {}
            for n, d in enumerate(discovered):
                account = call(
                    "POST",
                    f"/connections/{connection_id}/map",
                    {
                        "external_id": d["external_id"],
                        "create": {"name": f"Drill brokerage {n}", "type": "brokerage"},
                    },
                )
                mapped[d["external_id"]] = account["account_id"]
            call("POST", f"/connections/{connection_id}/sync")
            bundle = latest_bundle(connection_id)
            holdings_call = next(
                c for c in bundle["calls"] if c["endpoint"] == "/investments/holdings/get"
            )
            body = json.loads(holdings_call["body"], parse_float=Decimal)
            securities = {s["security_id"]: s for s in body["securities"]}
            inventory = call("GET", "/connections/inventory")
            gaps = {
                a["account"]: a.get("cash_difference")
                for c in inventory
                for login in c["logins"]
                for a in login["accounts"]
                if a.get("account")
            }
            for plaid_account in body["accounts"]:
                account_id = mapped.get(plaid_account["account_id"])
                if account_id is None:
                    continue
                currency = plaid_account["balances"].get("iso_currency_code")
                cash = Decimal(0)
                unvested = False
                expected: list[Decimal] = []
                for h in body["holdings"]:
                    if h["account_id"] != plaid_account["account_id"]:
                        continue
                    sec = securities.get(h["security_id"], {})
                    if sec.get("type") == "cash" and sec.get("iso_currency_code") == currency:
                        cash += Decimal(h["institution_value"])
                    else:
                        value_of = h["institution_value"]
                        vested = h.get("vested_quantity")
                        if vested is not None and Decimal(vested) < Decimal(h["quantity"]):
                            # Decision 107: unvested units are not owned.
                            value_of = h["vested_value"]
                            unvested = True
                        expected.append(Decimal(value_of).quantize(VALUE, ROUND_HALF_UP))
                held = call("GET", f"/holdings?account={account_id}")
                got = [
                    Decimal(str(row["market_value"])).quantize(VALUE, ROUND_HALF_UP)
                    for row in held
                    if row["market_value"] is not None
                ]
                label = plaid_account["name"]
                check(
                    f"{label}: holdings equal Plaid's (currency positions as cash)",
                    sorted(got) == sorted(expected),
                    f"{len(got)} of {len(expected)} positions, {len(held)} rows",
                )
                current = Decimal(plaid_account["balances"]["current"])
                h_total = sum(expected, Decimal(0))
                reconciles = abs((current - h_total) - cash) < CENT
                balance = call("GET", f"/accounts/{account_id}/balance")
                value = Decimal(str(balance["balance"]))
                path = call("GET", f"/accounts/{account_id}")["path"]
                if unvested:
                    check(
                        f"{label}: unvested units left out and no cash posted",
                        true_up_status(connection_id, account_id) == "unvested_holdings"
                        and value.quantize(CENT) == h_total.quantize(CENT),
                        f"value {value}, vested holdings {h_total}, Plaid balance {current}",
                    )
                elif reconciles:
                    check(
                        f"{label}: value equals Plaid's balance (cash reconciles)",
                        value.quantize(CENT, ROUND_HALF_UP)
                        == current.quantize(CENT, ROUND_HALF_UP),
                        f"value {value}, Plaid {current}",
                    )
                else:
                    check(
                        f"{label}: no cash posted and the difference shown",
                        gaps.get(path) is not None
                        and value.quantize(CENT) == h_total.quantize(CENT),
                        f"difference {gaps.get(path)}, value {value}, holdings {h_total}, "
                        f"Plaid cash {cash}, true-up {true_up_status(connection_id, account_id)}",
                    )

            # 3b. Investment transactions (#688 slice 2): every row Plaid
            # counted is accounted for, the ledger holds one cash row and one
            # movement per mapped row, a second full-window sync adds nothing,
            # and today's balance is still the broker's.
            history_status(
                connection_id,
                bundle,
                mapped,
                inventory_fn=lambda: call("GET", "/connections/inventory"),
            )
            before = ledger_counts(mapped)
            values = {a: call("GET", f"/accounts/{a}/balance")["balance"] for a in mapped.values()}
            call("POST", f"/connections/{connection_id}/sync")
            check(
                "a second full-window sync adds no row and no movement",
                ledger_counts(mapped) == before,
                json.dumps({"before": before, "after": ledger_counts(mapped)}),
            )
            check(
                "today's balances unchanged by the second sync",
                {a: call("GET", f"/accounts/{a}/balance")["balance"] for a in mapped.values()}
                == values,
            )

            # 4. Force a new sign-in; the Problems item appears.
            reset = sandbox("/sandbox/item/reset_login", {"access_token": token})
            check("Sandbox login reset", "error_code" not in reset)
            with contextlib.suppress(RuntimeError):  # the sync itself succeeds; health flags it
                call("POST", f"/connections/{connection_id}/sync")
            summary = call("GET", "/attention/summary")
            bank = next(t for t in summary["types"] if t["key"] == "bank_connections")
            check(
                "Bank connections is a counted Problems item",
                bank["count"] == 1 and bank["level"] == "problem",
            )
            page.goto(url + "/needs-attention?type=bank_connections")
            check(
                "Needs attention offers Repair",
                page.get_by_role("link", name="Repair in Connections").first.is_visible()
                or page.wait_for_selector("text=Repair in Connections", timeout=30000) is not None,
            )

            # 5. Repair through the UI.
            page.goto(url + "/settings/connections")
            repair = page.get_by_role("button", name=re.compile(r"^Repair ")).first
            expect(repair).to_be_visible(timeout=30000)
            repair.click()
            open_link = page.get_by_role("link", name="Open Plaid").first
            expect(open_link).to_be_visible(timeout=30000)
            plaid_page = context.new_page()
            check(
                "update mode completed in the browser",
                complete_hosted_link(plaid_page, open_link.get_attribute("href") or ""),
            )
            plaid_page.close()
            page.bring_to_front()
            repair_id = call("GET", "/plaid")["sessions"][0]["id"]
            repaired: dict[str, Any] = {}
            for _ in range(60):
                repaired = call("POST", f"/plaid/links/{repair_id}/poll")
                if repaired.get("state") != "waiting":
                    break
                time.sleep(3)
            check(
                "the repair session ended repaired",
                repaired.get("state") == "repaired" and repaired.get("purpose") == "repair",
                f"{repaired.get('state')} {repaired.get('outcome') or ''}".strip(),
            )
            # The page's own Repair (on the login that needed it) leaves the
            # page once the login is healthy again, so its outcome line may
            # already be gone: the session's state above is the evidence.
            call("POST", f"/connections/{connection_id}/sync")
            with get_sessionmaker()() as s:
                same_item = s.get(PlaidItem, uuid.UUID(connection_id))
                check(
                    "repair kept the Item", same_item is not None and same_item.item_id == item_id
                )
            check("repair kept the access token", access_token(connection_id) == token)
            ids_after = {
                a["account_id"]
                for a in json.loads(
                    next(
                        c
                        for c in latest_bundle(connection_id)["calls"]
                        if c["endpoint"] == "/investments/holdings/get"
                    )["body"]
                )["accounts"]
            }
            check(
                "repair kept the account ids",
                ids_after == {a["account_id"] for a in body["accounts"]},
            )
            bank = next(
                t
                for t in call("GET", "/attention/summary")["types"]
                if t["key"] == "bank_connections"
            )
            # What stays is the link's investment history item, if any
            # account's rows wait (#688 slice 2: action check_history).
            actions = [
                login.get("action")
                for c in call("GET", "/connections/inventory")
                for login in c["logins"]
            ]
            check(
                "the Problems item cleared",
                "repair" not in actions and bank["count"] == actions.count("check_history"),
                f"count {bank['count']}, actions {actions}",
            )

            # 6. Remove through the UI.
            page.goto(url + "/settings/connections")
            row = page.get_by_role("region", name="Plaid").get_by_role("group").first
            row.get_by_role("button", name="Remove from Plaid").click()
            confirm = page.get_by_role("group", name=re.compile(r"^Remove .* from Plaid$"))
            confirm.get_by_role("checkbox").check()
            confirm.get_by_role("button", name="Remove from Plaid").click()
            page.wait_for_timeout(4000)
            gone = sandbox("/item/get", {"access_token": token})
            if check(
                "Plaid no longer has the Item",
                gone.get("error_code") == "ITEM_NOT_FOUND",
                str(gone.get("error_code")),
            ):
                tokens.remove(token)
            status = call("GET", "/plaid")
            check(
                "Purser's count keeps the removed Item",
                status["counts"]["linked"] == 1 and status["counts"]["active"] == 0,
            )
            browser.close()
    except Exception as exc:
        check("drill ran to the end", False, f"{type(exc).__name__}: {str(exc)[:300]}")
    finally:
        for token in tokens:
            answer = sandbox("/item/remove", {"access_token": token})
            print(
                "cleanup: removed a Sandbox Item"
                if "error_code" not in answer
                else "cleanup: Item already gone"
            )
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                server.kill()
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        log.close()
        artifacts = os.environ.get("PURSER_DRILL_ARTIFACTS")
        if artifacts:
            Path(log.name).replace(Path(artifacts) / "purser-serve.log")
        else:
            Path(log.name).unlink(missing_ok=True)
    failed = [r for r in results if not r[1]]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
