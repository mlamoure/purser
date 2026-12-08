"""README screenshots of the Purser UI from a throwaway, demo-seeded instance (#543).

Run against a fresh instance only; this script creates its admin and adds
synthetic data. One way to get one (a project name and a spare host port keep
it apart from anything else running):

    docker build -t purser-shots:local .
    # a compose file with image purser-shots:local, port 127.0.0.1:18543:8000,
    # PURSER_PUBLIC_URL=https://purser.example.com and a postgres service, then:
    docker compose -p purser-shots up -d
    docker compose -p purser-shots exec purser purser seed-demo
    export PURSER_SHOTS_SETUP_CODE=$(docker compose -p purser-shots logs --no-log-prefix purser \\
        | grep -o '"setup_code": "[^"]*"' | tail -n 1 | cut -d '"' -f 4)
    uv run --group e2e --with pillow python tests/e2e/readme_screenshots.py
    docker compose -p purser-shots down -v

PURSER_SHOTS_URL overrides the instance URL (default http://127.0.0.1:18543).
The browser opens the pages at the instance's PURSER_PUBLIC_URL
(PURSER_SHOTS_PUBLIC_URL, default https://purser.example.com), each request
routed to the instance, so every address a page prints, the one it reads
from the browser included, is the neutral one and never the harness's.
PURSER_SHOTS_SETUP_CODE is the setup code the instance printed to its log at
start (#657); creating the admin needs it.
Everything is synthetic: the built-in demo data, an @example.com admin, a few
example schedules, a detected subscription (the schedules the detector also
proposes for seed-demo's monthly purchases are declined), two MCP reads by
an example agent token so the audit log shows one identifiable answer and
one that withheld payees, descriptions and amounts on request (#613), and
(#596) a hand-tracked
brokerage account with a year of weekly closes, a house and the mortgage it
secures, so the sidebar and the Overview show the account groups and the
account page its balance chart and holdings table, the Budgets page shows
seed-demo's budget on the current month (early in a month, on the last
complete one), and (#824) one transaction entered by hand on checking, so the
register shows the "Manual entry" tag.
The PNGs are written to
docs/public/screenshots/ in the light scheme, palette-quantized to keep the
repository small, with one dark-scheme Overview (dashboard-dark.png);
`--dark DIR` also writes dark-scheme copies of the rest to DIR for review
(they are not committed).

needs-attention.png is taken after the other pages, on more synthetic data
(seed_attention: a late bill, an entry the bank never matched, a payment
variation, a pending row an API token wrote and a rule confirmation), so the
pages above stay as described and the Needs attention page shows every level
(#750) and a late bill's actions (#1188).

conversation.png (the README's first image) is drawn from a page this script
composes: three questions a person might ask their agent, each answered with
the figures Purser's MCP tools return for this instance. The tools are called
with a token of their own, after the pages above are saved, so the audit and
token screenshots stay as described, and before the Needs attention page's
extra data is added, so the third answer is about what the Overview
screenshot shows (#767). Only the sentences around the figures are written
here; an agent words them its own way.

Each scheme is then checked on the same pages and on the Transactions and
Spending pages (#556, which retired the mocked attention and audit scripts):
no register tag is cut off at the table's edge, at phone width no page
scrolls sideways (the Needs attention
page with its schedule suggestion open for editing included), and axe-core
finds no serious or critical WCAG 2 A/AA violation. axe-core is the
frontend's pinned devDependency: run `cd frontend && npm ci` first.
"""

import argparse
import json
import math
import os
import re
import urllib.request
from datetime import date as Day
from datetime import timedelta
from decimal import Decimal
from html import escape
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path

from PIL import Image
from playwright.sync_api import Browser, BrowserContext, Page, Route, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs/public/screenshots"
AXE = ROOT / "frontend/node_modules/axe-core/axe.min.js"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 860}
# The register's tags (Manual entry, auto-linked, Needs review …) that end
# past the right edge of the table's visible area (#556: "auto-linked" was
# cut off).
CLIPPED_BADGES = """() => {
  const table = [...document.querySelectorAll('table')].find((t) =>
    [...t.querySelectorAll('thead th')].some((th) => th.textContent.trim() === 'Payee'));
  if (!table) return ['no register table'];
  const edge = table.parentElement.getBoundingClientRect().right;
  return [...table.querySelectorAll('tbody .rounded-full')]
    .filter((badge) => badge.getBoundingClientRect().right > edge + 0.5)
    .map((badge) => badge.textContent);
}"""
BASE = os.getenv("PURSER_SHOTS_URL", "http://127.0.0.1:18543").rstrip("/")
PUBLIC = os.getenv("PURSER_SHOTS_PUBLIC_URL", "https://purser.example.com").rstrip("/")
ADMIN = {"email": "owner@example.com", "password": "demo-password-1", "display_name": "Demo owner"}
SCHEDULES = [
    {
        "account": "assets.checking",
        "payee": "Target Inc.",
        "memo": "Paycheck",
        "amount": "2400.00",
        "amount_type": "fixed",
        "category": "income.salary",
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=1,15",
    },
    {
        "account": "assets.checking",
        "payee": "City Power & Light",
        "memo": "Electric",
        "amount": "-95.00",
        "amount_type": "estimated",
        "category": "expenses.utilities.electric_gas",
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=22",
    },
    {
        "account": "liabilities.card",
        "payee": "Netflix",
        "memo": "Family plan",
        "amount": "-15.99",
        "amount_type": "fixed",
        "category": "expenses.entertainment.streaming",
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=8",
    },
    {
        "account": "assets.checking",
        "counterparty_account": "assets.savings",
        "memo": "Savings transfer",
        "amount": "-200.00",
        "amount_type": "fixed",
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=2",
    },
]
# From this day of a month the current month's budget shows a mix of over
# and on-track lines; before it the Budgets shot uses the month before.
BUDGET_MIX_DAY = 12
# One purchase entered by hand on checking (#824), dated the ledger day so it
# is not late: it waits for the bank's row, tagged "Manual entry".
HAND_ENTRY = {
    "account": "assets.checking",
    "category": "expenses.shopping.home_goods",
    "amount": "-38.40",
    "payee": "Corner Hardware",
    "status": "expected",
}
# Four monthly charges the schedule detector turns into a suggestion.
SUBSCRIPTION_DATES = ["2026-07-24", "2026-08-24", "2026-09-24", "2026-10-24"]
SUBSCRIPTION_PAYEE = "Spotify"


class HarnessCookies(DefaultCookiePolicy):
    """The https public URL makes the session cookie Secure; the harness
    reaches the instance over plain http on loopback, so send it anyway (a
    browser does the same for a loopback address)."""

    def return_ok_secure(self, cookie: object, request: object) -> bool:
        return True


class Client:
    """Minimal JSON client: a cookie session, or a Bearer token for /mcp."""

    def __init__(self, bearer: str | None = None) -> None:
        jar = CookieJar(policy=HarnessCookies())
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.headers = {"content-type": "application/json"}
        if bearer:
            self.headers |= {
                "authorization": f"Bearer {bearer}",
                "accept": "application/json, text/event-stream",
            }

    def call(self, method: str, path: str, body: object = None) -> tuple[dict[str, str], str]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(BASE + path, data=data, method=method, headers=self.headers)
        with self.opener.open(req, timeout=30) as resp:
            return dict(resp.headers), resp.read().decode()

    def json(self, method: str, path: str, body: object = None) -> object:
        return json.loads(self.call(method, path, body)[1] or "null")


def mcp_agent(token: str, name: str) -> Client:
    """An initialized MCP session for an agent token."""
    agent = Client(bearer=token)
    headers, _ = agent.call(
        "POST",
        "/mcp/",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": name, "version": "1.0"},
            },
        },
    )
    sid = {k.lower(): v for k, v in headers.items()}.get("mcp-session-id")
    if sid:
        agent.headers |= {"mcp-session-id": sid, "mcp-protocol-version": "2025-06-18"}
    agent.call("POST", "/mcp/", {"jsonrpc": "2.0", "method": "notifications/initialized"})
    return agent


def call_tool(agent: Client, name: str, arguments: dict[str, object]) -> dict[str, object]:
    """One MCP tool call; its structured answer. The reply is JSON, or an
    event stream whose last data line is the JSON."""
    _, body = agent.call(
        "POST",
        "/mcp/",
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    data = [line[5:] for line in body.splitlines() if line.startswith("data:")]
    result = json.loads(data[-1] if data else body)["result"]
    assert not result.get("isError"), f"{name}: {body[:300]}"
    structured = result.get("structuredContent")
    assert isinstance(structured, dict), f"{name}: no structured answer"
    return structured


def seed() -> None:
    """Admin, schedules, a detected suggestion and one agent read."""
    session = Client()
    status = session.json("GET", "/auth/setup/status")
    assert isinstance(status, dict) and status["setup_needed"], "Use a fresh, demo-seeded instance"
    code = os.getenv("PURSER_SHOTS_SETUP_CODE")
    assert code, "Set PURSER_SHOTS_SETUP_CODE to the setup code in the instance's log"
    session.json("POST", "/auth/setup", {**ADMIN, "setup_code": code})
    session.json("POST", "/auth/login", {k: ADMIN[k] for k in ("email", "password")})
    accounts = session.json("GET", "/accounts")
    assert isinstance(accounts, list) and accounts, "Run `purser seed-demo` first"
    today = session.json("GET", "/clock")
    assert isinstance(today, dict)
    for schedule in SCHEDULES:
        session.json("POST", "/schedules", {**schedule, "dtstart": today["ledger_today"]})
    for date in SUBSCRIPTION_DATES:
        session.json(
            "POST",
            "/transactions",
            {
                "account": "liabilities.card",
                "category": "expenses.services.subscriptions",
                "amount": "-11.99",
                "date": date,
                "payee": SUBSCRIPTION_PAYEE,
                "description": "SPOTIFY USA",
                "status": "posted",
            },
        )
    session.json("POST", "/schedules/detect")
    # seed-demo repeats each purchase every month, the current one included
    # (#733), so from a payee's third charge the detector proposes a schedule
    # for it as well as for the subscription above. The demo's owner declines
    # those, as a person would for a restaurant, so the Overview shows the
    # one suggestion this script stages.
    found = session.json("GET", "/suggestions?kind=schedule&status=open")
    assert isinstance(found, list)
    for suggestion in found:
        if suggestion["draft"].get("payee") != SUBSCRIPTION_PAYEE:
            session.json("POST", f"/suggestions/{suggestion['id']}/decide", {"decision": "reject"})
    # One reconciliation adjustment (#694, decision 141): the demo's rows are
    # typed in, not from bank sync, so this is what the Overview's review
    # summary and the register's review badge show.
    checking = next(a for a in accounts if a["path"] == "assets.checking")
    account = session.json("GET", f"/accounts/{checking['id']}")
    assert isinstance(account, dict)
    session.json(
        "POST",
        f"/accounts/{checking['id']}/reconcile",
        {
            "as_of": today["ledger_today"],
            "statement_balance": str(Decimal(account["balance"]) - Decimal("4.17")),
        },
    )
    seed_investments_and_property(session, Day.fromisoformat(today["ledger_today"]))
    session.json("POST", "/transactions", {**HAND_ENTRY, "date": today["ledger_today"]})
    minted = session.json("POST", "/tokens", {"name": "Budget Assistant", "scopes": ["read"]})
    session.json("POST", "/tokens", {"name": "Household dashboard", "scopes": ["read"]})
    assert isinstance(minted, dict)
    agent = mcp_agent(str(minted["token"]), "budget-assistant")
    call_tool(agent, "search_transactions", {"account": "assets.checking"})
    # A count needs no payee names or single amounts: the agent withholds
    # them (#613), and the audit log marks this read "Privacy used".
    call_tool(
        agent,
        "search_transactions",
        {"account": "assets.checking", "withhold": ["payee", "description", "amount"]},
    )


def seed_investments_and_property(session: Client, today: Day) -> None:
    """A brokerage account tracked by hand with a year of weekly closes, a
    house and the mortgage it secures (#596). Prices are whole cents built
    from integers, so no amount passes through a float."""
    broker = session.json(
        "POST",
        "/accounts",
        {"name": "Index Brokerage", "type": "brokerage", "path": "assets.brokerage"},
    )
    assert isinstance(broker, dict)
    session.json("PATCH", f"/accounts/{broker['id']}", {"holdings_source": "manual"})
    opened = today - timedelta(days=371)
    for symbol, name, quantity, basis in (
        ("EXTM", "Example Total Market Fund", "40", "8400.00"),
        ("EXIN", "Example International Fund", "120", "6600.00"),
    ):
        session.json(
            "POST",
            f"/accounts/{broker['id']}/positions",
            {
                "symbol": symbol,
                "name": name,
                "quantity": quantity,
                "cost_basis": basis,
                "as_of": opened.isoformat(),
            },
        )
    for week in range(54):
        day = opened + timedelta(days=7 * week)
        if day > today:
            break
        # A gentle climb with a wobble and one dip, in cents.
        wobble = ((week * 37) % 11 - 5) * 90
        dip = -1500 if 20 <= week <= 26 else 0
        closes = {
            "EXTM": 21000 + week * 95 + wobble + dip,
            "EXIN": 5500 + week * 22 + wobble // 3,
        }
        for symbol, cents in closes.items():
            session.json(
                "POST",
                "/prices",
                {"symbol": symbol, "date": day.isoformat(), "close": str(Decimal(cents) / 100)},
            )

    house = session.json(
        "POST",
        "/accounts",
        {
            "name": "Home",
            "type": "property",
            "path": "assets.home",
            "asset_kind": "house",
            "acquired_on": (today - timedelta(days=2000)).isoformat(),
        },
    )
    assert isinstance(house, dict)
    session.json(
        "POST",
        f"/accounts/{house['id']}/value-changes",
        {
            "as_of": (today - timedelta(days=400)).isoformat(),
            "amount": "450000.00",
            "kind": "capital",
        },
    )
    session.json(
        "POST",
        f"/accounts/{house['id']}/value-changes",
        {"as_of": (today - timedelta(days=120)).isoformat(), "amount": "12500.00"},
    )
    mortgage = session.json(
        "POST", "/accounts", {"name": "Mortgage", "type": "loan", "path": "liabilities.mortgage"}
    )
    assert isinstance(mortgage, dict)
    for month in range(13, -1, -1):
        owed = Decimal(318000) - Decimal(910) * (13 - month)
        session.json(
            "POST",
            f"/accounts/{mortgage['id']}/reconcile",
            {
                "as_of": (today - timedelta(days=30 * month)).isoformat(),
                "statement_balance": str(owed),
            },
        )
    session.json("PATCH", f"/accounts/{mortgage['id']}", {"secured_by_id": house["id"]})


# Shots holding the balance chart's gradient fill (#594), which bands into
# visible steps at 256 colors unless dithered.
GRADIENT_SHOTS = {"account.png", "register.png"}
# The Overview's net worth fill is large: dithered, its noise more than
# doubles the file (the dark one most); a median-cut palette keeps the fill
# smooth without it.
MEDIAN_CUT_SHOTS = {"dashboard.png", "dashboard-dark.png"}


def quantize(path: Path) -> None:
    """256-color palette PNG: UI screenshots have few colors, and this keeps
    each file a fraction of its RGB size without visible banding. A shot with
    a gradient is dithered against that palette instead, which costs size
    (the noise compresses worse) but keeps the fill smooth, or (the Overview)
    gets a median-cut palette that keeps it smooth undithered."""
    with Image.open(path) as im:
        rgb = im.convert("RGB")
    method = Image.Quantize.FASTOCTREE
    if path.name in MEDIAN_CUT_SHOTS:
        method = Image.Quantize.MEDIANCUT
    palette = rgb.quantize(256, method=method, dither=Image.Dither.NONE)
    if path.name in GRADIENT_SHOTS:
        palette = rgb.quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG)
    palette.save(path, optimize=True)


# Routed requests in flight at once: what a browser opens to one host over
# HTTP/1.1. Unrouted, the browser keeps to it on its own; route.fetch does
# not, and the Overview's twenty-odd requests at once exhaust the instance's
# database pool.
IN_FLIGHT = 6


def browse(browser: Browser, scheme: str) -> BrowserContext:
    """A signed-in browser context that opens Purser at PUBLIC, each request
    fetched from the instance at BASE."""
    # UTC like the demo household, so a time the page prints in the browser's
    # zone (the audit log's filter) agrees with the rows and does not show
    # the capture machine's zone.
    context = browser.new_context(
        viewport=DESKTOP, device_scale_factor=2, color_scheme=scheme, timezone_id="UTC"
    )
    busy = [0]

    def forward(route: Route) -> None:
        # Handlers run one greenlet each; waiting on the page yields to the
        # others until a slot is free.
        while busy[0] >= IN_FLIGHT:
            route.request.frame.page.wait_for_timeout(20)
        busy[0] += 1
        try:
            response = route.fetch(url=BASE + route.request.url[len(PUBLIC) :])
        finally:
            busy[0] -= 1
        route.fulfill(response=response)

    context.route(PUBLIC + "/**", forward)
    login = {k: ADMIN[k] for k in ("email", "password")}
    context.request.post(BASE + "/auth/login", data=login)
    return context


def capture(page: Page, path: Path, height: float | None = None, wait: int = 400) -> None:
    """A screenshot `height` pixels tall (the whole page when None). The
    viewport grows to that height instead of using full_page, so the fixed
    sidebar runs the image's whole length."""
    if height is None:
        height = page.evaluate("document.documentElement.scrollHeight")
    page.set_viewport_size({"width": DESKTOP["width"], "height": math.ceil(height)})
    page.wait_for_timeout(wait)
    page.screenshot(path=str(path))
    page.set_viewport_size(DESKTOP)


def settle(page: Page, route: str) -> None:
    # The pointer out of the way: a click on one page leaves a hover on the next.
    page.mouse.move(0, 0)
    page.goto(PUBLIC + "/#" + route)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(300)


def shoot_overview(page: Page, path: Path) -> None:
    """The Overview (#826) beside the sidebar, the setup checklist dismissed
    (per browser). Its Needs attention card is a preview of its page (#750)
    with a tab per type (#770): the reconciliation adjustment's tab open on
    its account's card, and the detected subscription under the
    Recommendations tab."""
    settle(page, "/")
    dismiss = page.get_by_role("button", name="Dismiss", exact=True)
    if dismiss.count():
        dismiss.click()
    expect(page.get_by_role("heading", name="Overview", exact=True)).to_be_visible()
    card = page.get_by_role("region", name="Needs attention")
    expect(card.get_by_role("tab", name=re.compile(r"^Recommendations \d+$"))).to_be_visible()
    expect(card.get_by_role("link", name=re.compile("^Open in register")).first).to_be_visible()
    capture(page, path, wait=2600)  # the net worth chart's draw-in


def shoot(page: Page, out: Path, quantized: bool) -> list[Path]:
    """Every README screenshot of the current scheme into `out`."""
    accounts = page.request.get(BASE + "/accounts").json()
    checking = next(a["id"] for a in accounts if a["path"] == "assets.checking")
    written: list[Path] = []

    def save(name: str, tall: bool = False, height: float | None = None, wait: int = 400) -> None:
        """The viewport as it is, or (`tall`) `height` pixels or the whole page."""
        path = out / name
        if tall:
            capture(page, path, height, wait)
        else:
            page.screenshot(path=str(path))
        written.append(path)

    shoot_overview(page, out / "dashboard.png")
    written.append(out / "dashboard.png")

    # The register (#824): the Balance card, its history and its 30-day
    # forecast (#1144), above the rows, the hand entry on top tagged "Manual
    # entry", its "More actions" menu open.
    settle(page, f"/accounts/{checking}")
    hand = page.get_by_role("row").filter(has_text=str(HAND_ENTRY["payee"]))
    expect(hand.get_by_text("Manual entry")).to_be_visible()
    page.wait_for_timeout(2600)  # the balance chart's draw-in (#594)
    hand.get_by_role("button", name=re.compile("^More actions")).click()
    expect(page.get_by_role("menu")).to_be_visible()
    page.wait_for_timeout(300)
    save("register.png")
    page.keyboard.press("Escape")

    # Transactions (#825): every account's rows in one register, newest first.
    settle(page, "/transactions")
    rows = page.get_by_role("region", name="Transactions").get_by_role("row")
    expect(rows.nth(3)).to_be_visible()
    save("transactions.png")

    # Spending (#828): the month's income, spending and what is left over,
    # the chart by month and where the money went.
    settle(page, "/spending")
    expect(page.get_by_role("list", name="Spending by category")).to_be_visible()
    page.wait_for_timeout(600)
    save("spending.png", tall=True)

    # An account page (#594, #595): the balance chart, drawn in, above the
    # holdings table, without the register below.
    broker = next(a["id"] for a in accounts if a["path"] == "assets.brokerage")
    settle(page, f"/accounts/{broker}")
    expect(
        page.get_by_role("region", name="Holdings").get_by_text("Unrealized gain")
    ).to_be_visible()
    page.wait_for_timeout(2600)
    bottom = page.get_by_role("region", name="Holdings").bounding_box()
    assert bottom is not None
    save("account.png", tall=True, height=bottom["y"] + bottom["height"] + 24, wait=2600)

    settle(page, "/schedules")
    checking_group = page.get_by_role("region", name="Checking", exact=True)
    expect(checking_group.get_by_role("link", name="View forecast for Checking")).to_be_visible()
    # Bills & income (#1144): the first account's scheduled transactions, not
    # the whole page: the image ends under that account's card.
    first = checking_group.bounding_box()
    assert first is not None
    save("schedules.png", tall=True, height=first["y"] + first["height"] + 24, wait=600)

    # Budgets (#706): seed-demo's active budget on the month the page opens
    # on, the current one, which seed-demo fills up to the ledger day (#733).
    # Before the 12th that is little more than a paycheck, so the shot steps
    # back to the last complete month; from then on the current month shows
    # over and on-track lines (dining goes over on the 11th).
    settle(page, "/budgets")
    ledger_day = Day.fromisoformat(page.request.get(BASE + "/clock").json()["ledger_today"])
    if ledger_day.day < BUDGET_MIX_DAY:
        page.get_by_role("button", name="Previous month").click()
    expect(page.get_by_role("region", name="Budget against actual")).to_be_visible()
    page.wait_for_timeout(600)
    lines = page.get_by_role("region", name="Budget lines").bounding_box()
    assert lines is not None
    save("budgets.png", tall=True, height=lines["y"] + lines["height"] + 24, wait=600)

    settle(page, "/settings/agents")
    expect(page.get_by_text("Budget Assistant", exact=True)).to_be_visible()
    tabs = page.get_by_role("navigation", name="Agents & API").get_by_role("link")
    expect(tabs).to_have_text(["Tokens", "Sign-ins", "Events", "Ask me before"])
    expect(page.get_by_text("127.0.0.1")).to_have_count(0)
    # The section's four tabs, where agents connect (#771), the create form
    # and the token list: the clip ends under the token table's card.
    tokens = page.get_by_role("table").filter(has_text="Budget Assistant").bounding_box()
    assert tokens is not None
    save("tokens.png", tall=True, height=tokens["y"] + tokens["height"] + 48)
    settle(page, "/settings/audit")
    expect(page.get_by_text("Privacy used", exact=True)).to_be_visible()
    expect(page.get_by_text("Identifiable", exact=True)).to_be_visible()
    # Both reads, collapsed: the one that withheld fields on request (newest,
    # "Privacy used") above the one that returned identifiable data.
    save("audit.png")

    if quantized:
        for path in written:
            quantize(path)
    return written


def csv_rows(session: Client, account: str, rows: list[tuple[Day, str, str]]) -> None:
    """Bank rows through the CSV import (origin import, as the matcher wants)."""
    lines = "".join(f"{on.isoformat()},{payee},{amount}\n" for on, payee, amount in rows)
    session.json(
        "POST",
        "/import/csv",
        {"content": "Date,Payee,Amount\n" + lines, "account_map": {"__default__": account}},
    )


def seed_attention() -> None:
    """More for the Needs attention page (#750), added after every other
    page is saved so they stay as described above: a late bill (a planned
    one-time payment), an unmatched entry (a purchase typed in after the
    fact that no bank row matched, #1188), a payment
    that came in different from its plan, a pending row an API token wrote
    (a pending row like any other, decision 226: no type lists it), and a
    bill a schedule's rule confirmed. With seed()'s reconciliation adjustment and
    detected subscription, the page shows every level."""
    session = Client()
    session.json("POST", "/auth/login", {k: ADMIN[k] for k in ("email", "password")})
    today = Day.fromisoformat(session.json("GET", "/clock")["ledger_today"])  # type: ignore[index]
    ago = lambda n: today - timedelta(days=n)  # noqa: E731
    # A late bill: a one-time planned payment three days past its date.
    session.json(
        "POST",
        "/schedules",
        {
            "account": "assets.savings",
            "payee": "Chimney Sweep",
            "amount": "-220.00",
            "category": "expenses.housing",
            "once": True,
            "dtstart": ago(3).isoformat(),
        },
    )
    # An unmatched entry on an account with no bank rows near it (so the
    # matcher leaves it alone): typed in by hand after the fact, so listed
    # only past the matcher's date window plus the feed's lag (#824: 7 days).
    # And a scheduled bill the bank paid in a far-off amount under a close
    # payee: the matcher proposes the pair instead of settling it.
    session.json(
        "POST",
        "/transactions",
        {
            "account": "assets.savings",
            "category": "expenses.housing",
            "amount": "-450.00",
            "date": ago(9).isoformat(),
            "payee": "Geico",
            "status": "expected",
        },
    )
    # The bill is a schedule's occurrence: an entry no schedule made matches a
    # bank row of exactly its amount only (#1186), so it would get no card.
    session.json(
        "POST",
        "/schedules",
        {
            "account": "assets.checking",
            "payee": "PowerCo",
            "amount": "-180.00",
            "category": "expenses.utilities.electric_gas",
            "rrule": "FREQ=MONTHLY",
            "dtstart": today.isoformat(),
        },
    )
    gas = session.json(
        "POST",
        "/schedules",
        {
            "account": "assets.checking",
            "payee": "Exxon",
            "amount": "-120.00",
            "amount_type": "estimated",
            "estimate_basis": "last",
            "category": "expenses.utilities.electric_gas",
            "rrule": "FREQ=MONTHLY",
            "dtstart": today.isoformat(),
            "amount_match": "any",
        },
    )
    assert isinstance(gas, dict)
    detail = session.json("GET", f"/schedules/{gas['id']}")
    assert isinstance(detail, dict)
    due = Day.fromisoformat(detail["instances"][0]["date"])
    csv_rows(
        session,
        "assets.checking",
        [
            (ago(3), "PowerCo Pmt", "-95.00"),
            (due + timedelta(days=1), "Exxon", "-131.40"),
        ],
    )
    session.json("POST", "/matching/run")
    minted = session.json("POST", "/tokens", {"name": "Example agent", "scopes": ["read", "write"]})
    assert isinstance(minted, dict)
    agent = Client()
    agent.headers |= {"authorization": f"Bearer {minted['token']}"}
    agent.json(
        "POST",
        "/transactions",
        {
            "account": "assets.savings",
            "category": "expenses.dining",
            "amount": "-12.50",
            "date": today.isoformat(),
            "payee": "Example Bistro",
        },
    )
    summary = session.json("GET", "/attention/summary")
    assert isinstance(summary, dict)
    shown = {t["key"] for t in summary["types"] if t["count"]}
    want = {
        "late_bills",
        "unmatched_entries",
        "reconciliation_adjustments",
        "payment_variations",
        "recommended_schedules",
        "confirmed_automatically",
    }
    assert want <= shown, summary


def shoot_attention(page: Page, out: Path, quantized: bool) -> Path:
    """needs-attention.png: the Needs attention page, every type in view."""
    settle(page, "/needs-attention")
    expect(
        page.get_by_role("region", name="Confirmed automatically").get_by_text("Exxon")
    ).to_be_visible()
    expect(page.get_by_role("button", name="Confirm", exact=True).first).to_be_visible()
    path = out / "needs-attention.png"
    capture(page, path)
    if quantized:
        quantize(path)
    return path


CONVERSATION_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><style>
  body { margin: 0; padding: 24px; background: #ffffff; color: #1a1d21;
         font: 17px/1.5 system-ui, sans-serif; }
  main { width: 712px; }
  .you { margin: 0 0 14px auto; width: fit-content; max-width: 78%;
         padding: 10px 16px; border-radius: 18px 18px 4px 18px;
         background: #e3f1e9; color: #0b3d26; }
  .agent { margin: 0 0 6px; max-width: 92%; }
  .agent p, .agent ul { margin: 0 0 6px; }
  .agent ul { padding-left: 22px; }
  .agent b { font-variant-numeric: tabular-nums; }
  .link { color: #046c3d; text-decoration: underline; }
  .tools { margin: 0 0 26px; color: #5c6570; font: 13px/1.4 ui-monospace, monospace; }
  .tools:last-child { margin-bottom: 0; }
</style></head><body><main>__TURNS__</main></body></html>"""


def money(value: object) -> str:
    """A dollar amount for a sentence, without its sign."""
    return f"${abs(Decimal(str(value))):,.2f}"


def day(value: object) -> str:
    """'Nov 29' for an ISO date."""
    date = Day.fromisoformat(str(value))
    return f"{date:%b} {date.day}"


def conversation_turns() -> list[tuple[str, str, list[str]]]:
    """(question, answer HTML, tools called) for conversation.png. Every
    figure comes from the tool named beside it, called as an agent would."""
    session = Client()
    session.json("POST", "/auth/login", {k: ADMIN[k] for k in ("email", "password")})
    minted = session.json("POST", "/tokens", {"name": "Example agent", "scopes": ["read"]})
    assert isinstance(minted, dict)
    agent = mcp_agent(str(minted["token"]), "example-agent")

    worth = call_tool(agent, "net_worth", {})
    forecast = call_tool(agent, "forecast_balance", {"account": "assets.checking"})
    attention = call_tool(agent, "needs_attention", {})
    suggestions = call_tool(agent, "list_suggestions", {})

    floor = Decimal("500")
    low, coverage = forecast["low"], forecast["coverage"]
    assert isinstance(low, dict) and isinstance(coverage, dict)
    verdict = "Yes" if Decimal(str(low["balance"])) > floor else "No"

    # needs_attention answers by type, each at a level (#750): here one problem,
    # the reconciliation adjustment, and one recommendation, the detected
    # subscription. `total` counts problems and decisions only.
    groups = {g["key"]: g for g in attention["groups"]}  # type: ignore[union-attr]
    assert set(groups) == {"reconciliation_adjustments", "recommended_schedules"}, sorted(groups)
    levels = {level["key"]: level["count"] for level in attention["levels"]}  # type: ignore[union-attr]
    assert levels == {"problem": 1, "recommended": 1} and attention["total"] == 1, attention
    review = groups["reconciliation_adjustments"]["items"][0]
    assert review["reason"] == "reconciliation_adjustment", review
    found = next(i for i in suggestions["items"] if i["kind"] == "schedule")  # type: ignore[union-attr]
    seen = found["evidence_summary"]

    def text(value: object) -> str:
        return escape(str(value))

    def counted(number: object, word: str) -> str:
        return f"{number} {word}" if number == 1 else f"{number} {word}s"

    return [
        (
            "What's our net worth?",
            f"<p><b>{money(worth['net_worth'])}</b> as of {day(worth['as_of'])}: "
            f"{money(worth['assets'])} in assets and {money(worth['liabilities'])} "
            "in liabilities.</p>",
            ["net_worth"],
        ),
        (
            f"Will checking stay above {money(floor)[:-3]} for the next month?",
            f"<p><b>{verdict}.</b> Its lowest projected balance over the next "
            f"{forecast['horizon_days']} days is {money(low['balance'])}, on {day(low['date'])}, "
            f"and it ends the period at {money(forecast['end_balance'])}. That counts "
            f"{coverage['instances']} expected transactions: scheduled bills, paychecks and "
            "transfers, and a purchase entered by hand.</p>",
            ["forecast_balance"],
        ),
        (
            "Does anything need a decision from me?",
            f"<p>{counted(levels['problem'], 'problem')} to settle and "
            f"{counted(levels['recommended'], 'recommendation')}:</p><ul>"
            f"<li>A {money(review['amount'])} reconciliation adjustment on "
            f"{text(review['account'])} to accept or categorize.</li>"
            f"<li>{text(found['draft']['payee'])} has charged {money(seen['latest_amount'])} "
            f"{text(seen['cadence'])} {seen['count']} times since {day(seen['first'])}. "
            "Add it to your forecast as a scheduled transaction?</li></ul>"
            '<p><span class="link">Open both in Purser</span></p>',
            ["needs_attention", "list_suggestions"],
        ),
    ]


def conversation(browser: Browser, out: Path) -> Path:
    """conversation.png: the example exchange, as a neutral chat page."""
    turns = "".join(
        f'<p class="you">{escape(question)}</p><div class="agent">{answer}</div>'
        f'<p class="tools">Purser · {" · ".join(tools)}</p>'
        for question, answer, tools in conversation_turns()
    )
    context = browser.new_context(viewport={"width": 760, "height": 600}, device_scale_factor=2)
    page = context.new_page()
    page.set_content(CONVERSATION_PAGE.replace("__TURNS__", turns))
    path = out / "conversation.png"
    page.locator("body").screenshot(path=str(path))
    context.close()
    quantize(path)
    return path


def open_schedule_editor(page: Page) -> None:
    """The detected subscription on the Needs attention page, open in its editor."""
    page.get_by_role("button", name="Edit first", exact=True).first.click()
    expect(page.get_by_label("Repeats", exact=True).first).to_be_visible()


def check(page: Page) -> list[str]:
    """What each README page must keep: the register's badges inside the
    table at the screenshot width, and at phone width no sideways scroll and
    no serious or critical axe-core WCAG 2 A/AA violation."""
    accounts = page.request.get(BASE + "/accounts").json()
    checking = next(a["id"] for a in accounts if a["path"] == "assets.checking")
    broker = next(a["id"] for a in accounts if a["path"] == "assets.brokerage")
    pages = [
        ("/", None),
        ("/needs-attention?type=recommended_schedules", open_schedule_editor),
        ("/needs-attention", None),
        ("/accounts", None),
        (f"/accounts/{checking}", None),
        ("/transactions", None),
        ("/spending", None),
        (f"/accounts/{broker}", None),
        ("/schedules", None),
        ("/settings/agents", None),
        ("/settings/audit", None),
    ]
    problems: list[str] = []
    for route in (f"/accounts/{checking}", "/transactions"):
        settle(page, route)
        clipped = page.evaluate(CLIPPED_BADGES)
        if clipped:
            problems.append(f"{route}: tags cut off at the table's edge: {clipped}")
    page.set_viewport_size(PHONE)
    for route, prepare in pages:
        settle(page, route)
        if prepare:
            prepare(page)
        if not page.evaluate("document.documentElement.scrollWidth <= innerWidth"):
            problems.append(f"{route}: scrolls sideways at {PHONE['width']}px")
        page.add_script_tag(path=str(AXE))
        violations = page.evaluate(
            "async () => (await axe.run(document, {runOnly: ['wcag2a', 'wcag2aa']}))"
            ".violations.filter(v => ['serious', 'critical'].includes(v.impact))"
            ".map(v => v.id + ': ' + v.help + ' (' + v.nodes.length + ')')"
        )
        problems += [f"{route}: {v}" for v in violations]
    return problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dark", type=Path, help="also write dark-scheme copies here")
    parser.add_argument("--no-seed", action="store_true", help="the instance is already set up")
    args = parser.parse_args()
    if not args.no_seed:
        seed()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        # Both schemes are always checked; the dark one writes only the
        # Overview to OUT unless --dark asks for the rest.
        runs: list[tuple[str, Path | None]] = [("light", OUT), ("dark", args.dark)]
        for scheme, out in runs:
            context = browse(browser, scheme)
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error, errors=errors: errors.append(str(error)))
            if out is not None:
                out.mkdir(parents=True, exist_ok=True)
                written = shoot(page, out, quantized=scheme == "light")
            else:
                written = []
            if scheme == "dark":
                dark = OUT / "dashboard-dark.png"
                shoot_overview(page, dark)
                quantize(dark)
                written.append(dark)
            problems = check(page)
            assert not problems, f"{scheme}: {problems}"
            assert not errors, errors
            print(json.dumps({"scheme": scheme, "files": [str(p) for p in written]}))
            context.close()
        # Now, so its agent token and reads are in none of the pages above and
        # its answers are about the data those pages show.
        print(json.dumps({"files": [str(conversation(browser, OUT))]}))
        # The Needs attention page, on more data than the pages above show.
        if not args.no_seed:
            seed_attention()
        for scheme, out in runs:
            if out is None:
                continue
            context = browse(browser, scheme)
            page = context.new_page()
            path = shoot_attention(page, out, quantized=scheme == "light")
            print(json.dumps({"scheme": scheme, "files": [str(path)]}))
            context.close()
        browser.close()


if __name__ == "__main__":
    main()
