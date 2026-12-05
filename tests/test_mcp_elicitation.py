"""Ask the person before a consequential write (#722, decision 151).

Real MCP clients with and without an elicitation handler, on both protocol
eras: 2026-07-28 over Purser's own streamable HTTP endpoint (the question
rides an ``input_required`` result and the client retries), and the handshake
era both over that endpoint (stateless, so no back-channel: the client counts
as one that cannot ask) and in memory, where a server-initiated question can
travel. Synthetic data only, dates from the pinned clock."""

import asyncio
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select

from purser import appsettings
from purser.db import get_sessionmaker
from purser.models import AccountReconciliation, ApiToken, AuditLog, Transaction
from tests.conftest import today
from tests.test_mcp import LiveServer

MODERN = "2026-07-28"


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


def _day(days_ago: int) -> str:
    return (today() - timedelta(days=days_ago)).isoformat()


@pytest.fixture
def world(admin_client: TestClient) -> Iterator[dict[str, Any]]:
    """Checking holding 1000.00, two accounts both named Joint, and an agent token."""
    appsettings.invalidate()  # reset_db emptied app_settings under the cache
    c = admin_client
    for name, path in [
        ("Checking", "assets.checking"),
        ("Joint", "assets.first_bank.joint"),
        ("Joint", "assets.second_bank.joint"),
    ]:
        resp = c.post("/accounts", json={"name": name, "type": "checking", "path": path})
        assert resp.status_code == 201, resp.text
    assert c.post(
        "/categories", json={"name": "Salary", "type": "category_income", "path": "income.salary"}
    ).is_success
    for path in ("assets.checking", "assets.first_bank.joint", "assets.second_bank.joint"):
        resp = c.post(
            "/transactions",
            json={
                "account": path,
                "category": "income.salary",
                "amount": "1000.00",
                "date": _day(10),
                "status": "posted",
            },
        )
        assert resp.status_code == 201, resp.text
    token = c.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]}).json()
    yield {"token": token["token"], "client": c}
    appsettings.invalidate()


def _set(client: TestClient, value: str) -> None:
    resp = client.put("/config", json={"ask_before": value})
    assert resp.status_code == 200, resp.text
    assert resp.json()["values"]["ask_before"] == value


class Script:
    """An elicitation handler that answers from a list and keeps the questions."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.questions: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, message: str, response_type: Any, params: Any, context: Any) -> Any:
        from fastmcp.client.elicitation import ElicitResult

        self.questions.append((message, params.requested_schema))
        answer = self.answers.pop(0)
        if answer in ("decline", "cancel"):
            return ElicitResult(action=answer)
        if callable(answer):
            return answer(params.requested_schema)
        return answer


def _call(
    target: Any,
    tool: str,
    args: dict[str, Any],
    *,
    mode: str = MODERN,
    handler: Script | None = None,
    principal: Any = None,
) -> Any:
    """One tool call through a FastMCP client: over HTTP when ``target`` is
    (url, token), in memory against the server object otherwise."""
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    from purser.mcp._registry import current_principal

    async def run() -> Any:
        if isinstance(target, tuple):
            url, token = target
            transport: Any = StreamableHttpTransport(
                f"{url}/mcp/", headers={"Authorization": f"Bearer {token}"}
            )
        else:
            transport = target
        reset = current_principal.set(principal) if principal is not None else None
        try:
            async with Client(
                transport, mode=mode, elicitation_handler=handler, timeout=30
            ) as client:
                return await client.call_tool(tool, args, raise_on_error=False)
        finally:
            if reset is not None:
                current_principal.reset(reset)

    return asyncio.run(run())


def _payload(result: Any) -> dict[str, Any]:
    if result.is_error:
        return {"error": result.content[0].text}
    return dict(result.structured_content)


def _counts() -> tuple[int, int, int]:
    """Ledger transactions, reconciliations, and audit rows other than call rows."""
    with get_sessionmaker()() as s:
        return (
            s.execute(select(func.count()).select_from(Transaction)).scalar_one(),
            s.execute(select(func.count()).select_from(AccountReconciliation)).scalar_one(),
            s.execute(
                select(func.count()).select_from(AuditLog).where(AuditLog.kind == "change")
            ).scalar_one(),
        )


def _asks(tool: str) -> list[dict[str, Any] | None]:
    """``detail.ask`` of each call row for ``tool``, oldest first."""
    with get_sessionmaker()() as s:
        rows = (
            s.execute(
                select(AuditLog).where(AuditLog.action == f"mcp.{tool}").order_by(AuditLog.at)
            )
            .scalars()
            .all()
        )
        return [(row.detail or {}).get("ask") for row in rows]


def _outcomes(tool: str) -> list[list[str]]:
    return [[q["outcome"] for q in a["questions"]] if a else [] for a in _asks(tool)]


RECONCILE = {"account": "assets.checking", "as_of": None, "statement_balance": "1040.00"}


def _reconcile_args() -> dict[str, Any]:
    return {**RECONCILE, "as_of": _day(1)}


class TestSetting:
    def test_never_is_the_default_and_changes_nothing(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        resp = world["client"].get("/config")
        assert resp.json()["values"]["ask_before"] == "never"
        script = Script()
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                _reconcile_args(),
                handler=script,
            )
        )
        assert out["adjustment"] == "40.0000" and out["reconciliation_id"]
        assert script.questions == []
        assert _asks("reconcile_account") == [None]

    def test_the_setting_is_audited_validated_and_reset(self, world: dict[str, Any]) -> None:
        c = world["client"]
        _set(c, "always")
        with get_sessionmaker()() as s:
            row = s.execute(select(AuditLog).where(AuditLog.action == "config.update")).scalar_one()
            assert row.before_after == {
                "before": {"ask_before": None},
                "after": {"ask_before": "always"},
            }
        assert c.put("/config", json={"ask_before": "sometimes"}).status_code == 422
        assert c.put("/config", json={"ask_before": None}).status_code == 422
        resp = c.delete("/config/ask_before")
        assert resp.status_code == 200 and resp.json()["values"]["ask_before"] == "never"


class TestModernEra:
    """2026-07-28 over HTTP: the tool body runs twice, once to ask."""

    def test_accept_posts_after_the_answer(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _set(world["client"], "when_supported")
        before = _counts()
        script = Script(True)
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                _reconcile_args(),
                handler=script,
            )
        )
        assert out["adjustment"] == "40.0000" and out["reconciliation_id"]
        [(question, schema)] = script.questions
        assert question == (
            f"Reconcile Checking (assets.checking) to the statement balance of 1,040.00 USD on "
            f"{_day(1)}? Purser posts a reconciliation adjustment of +40.00 USD, which needs "
            "review until it is explained or accepted."
        )
        assert schema["properties"]["value"]["type"] == "boolean"
        assert _counts()[1] == before[1] + 1
        # One call row per round: asked, then accepted.
        assert _outcomes("reconcile_account") == [["asked"], ["accepted"]]
        first, second = _asks("reconcile_account")
        assert first is not None and second is not None
        assert first["setting"] == "when_supported" and first["questions"][0]["kind"] == "confirm"
        # The answer is what the client reported, and the row says so (#740);
        # a question only sent out carries no answer.
        assert "reported_by" not in first["questions"][0]
        assert second["questions"][0]["reported_by"] == "client"

    @pytest.mark.parametrize("answer", ["decline", "cancel"])
    def test_decline_or_cancel_writes_nothing(
        self, world: dict[str, Any], live_server: LiveServer, answer: str
    ) -> None:
        _set(world["client"], "always")
        before = _counts()
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                _reconcile_args(),
                handler=Script(answer),
            )
        )
        assert out["declined"] is True and out["answer"] == answer
        assert "Nothing was written" in out["message"]
        assert _counts() == before  # no ledger row, no change row: only the call rows
        expected = "declined" if answer == "decline" else "cancelled"
        assert _outcomes("reconcile_account") == [["asked"], [expected]]

    def test_answering_no_in_the_form_is_a_decline(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _set(world["client"], "always")
        before = _counts()
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                _reconcile_args(),
                handler=Script(False),
            )
        )
        assert out["declined"] is True
        assert _counts() == before

    def test_nothing_to_post_asks_nothing(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _set(world["client"], "always")
        script = Script()
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                {**_reconcile_args(), "statement_balance": "1000.00"},
                handler=script,
            )
        )
        assert out["adjustment"] == "0.0000" and out["reconciliation_id"]
        assert script.questions == []
        assert _asks("reconcile_account") == [None]

    def test_a_figure_that_moved_between_rounds_is_asked_again(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """The answer counts only for the question as the retry sees it."""
        _set(world["client"], "always")

        def post_then_accept(schema: dict[str, Any]) -> bool:
            resp = world["client"].post(
                "/transactions",
                json={
                    "account": "assets.checking",
                    "category": "income.salary",
                    "amount": "10.00",
                    "date": _day(5),
                    "status": "posted",
                },
            )
            assert resp.status_code == 201, resp.text
            return True

        script = Script(post_then_accept, True)
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                _reconcile_args(),
                handler=script,
            )
        )
        assert script.questions[0][0].count("+40.00 USD") == 1
        assert script.questions[1][0].count("+30.00 USD") == 1
        assert out["adjustment"] == "30.0000"
        assert _outcomes("reconcile_account") == [["asked"], ["asked"], ["accepted"]]

    def test_a_dry_run_never_asks(self, world: dict[str, Any], live_server: LiveServer) -> None:
        _set(world["client"], "always")
        before = _counts()
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                {**_reconcile_args(), "dry_run": True},
            )  # no handler, setting always
        )
        assert out["dry_run"] is True and out["adjustment"] == "40.0000"
        assert _counts() == before
        assert _asks("reconcile_account") == [None]


class TestClientThatCannotAsk:
    @pytest.mark.parametrize("mode", [MODERN, "legacy"])
    def test_when_supported_goes_ahead_and_says_so_in_the_audit(
        self, world: dict[str, Any], live_server: LiveServer, mode: str
    ) -> None:
        _set(world["client"], "when_supported")
        out = _payload(
            _call(
                (live_server.url, world["token"]), "reconcile_account", _reconcile_args(), mode=mode
            )
        )
        assert out["reconciliation_id"]
        assert _outcomes("reconcile_account") == [["unsupported"]]

    @pytest.mark.parametrize("mode", [MODERN, "legacy"])
    def test_always_refuses_and_says_where(
        self, world: dict[str, Any], live_server: LiveServer, mode: str
    ) -> None:
        _set(world["client"], "always")
        before = _counts()
        out = _payload(
            _call(
                (live_server.url, world["token"]), "reconcile_account", _reconcile_args(), mode=mode
            )
        )
        assert "cannot ask" in out["error"] and "Nothing was written" in out["error"]
        assert "Settings -> Agents & API" in out["error"]
        assert _counts() == before
        assert _outcomes("reconcile_account") == [["unsupported"]]

    def test_a_handshake_client_over_http_cannot_ask_even_with_a_handler(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """Purser's endpoint is stateless HTTP: a server-initiated question has
        no back-channel there, so the declared capability is not enough."""
        _set(world["client"], "always")
        script = Script(True)
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                _reconcile_args(),
                mode="legacy",
                handler=script,
            )
        )
        assert "cannot ask" in out["error"]
        assert script.questions == []

    def test_never_with_no_handler_is_unchanged(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                _reconcile_args(),
                mode="legacy",
            )
        )
        assert out["reconciliation_id"]
        assert _asks("reconcile_account") == [None]


def _principal(world: dict[str, Any]) -> Any:
    from purser.admin import service as admin_service
    from purser.mcp._registry import Principal

    with get_sessionmaker()() as s:
        token = admin_service.authenticate_token(s, world["token"])
        assert isinstance(token, ApiToken)
        return Principal(
            token_id=token.id, user_id=token.user_id, name=token.name, scopes=tuple(token.scopes)
        )


class TestHandshakeEraInMemory:
    """The handshake era where a back-channel exists (an in-memory client):
    the question is a server-initiated request inside the one call."""

    @pytest.mark.parametrize(
        ("answer", "posted", "outcome"),
        [(True, True, "accepted"), ("decline", False, "declined"), ("cancel", False, "cancelled")],
    )
    def test_accept_decline_cancel(
        self, world: dict[str, Any], answer: Any, posted: bool, outcome: str
    ) -> None:
        from purser.mcp.server import mcp

        _set(world["client"], "always")
        before = _counts()
        script = Script(answer)
        out = _payload(
            _call(
                mcp,
                "reconcile_account",
                _reconcile_args(),
                mode="legacy",
                handler=script,
                principal=_principal(world),
            )
        )
        assert len(script.questions) == 1
        if posted:
            assert out["reconciliation_id"]
            assert _counts()[1] == before[1] + 1
        else:
            assert out["declined"] is True
            assert _counts() == before
        assert _outcomes("reconcile_account") == [[outcome]]


class TestWhichAccount:
    def test_never_keeps_todays_error(self, world: dict[str, Any], live_server: LiveServer) -> None:
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                {**_reconcile_args(), "account": "joint"},
                handler=Script(),
            )
        )
        assert "not found" in out["error"]

    def test_the_person_picks_then_confirms(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _set(world["client"], "when_supported")
        second = None

        def pick(schema: dict[str, Any]) -> dict[str, Any]:
            nonlocal second
            options = schema["properties"]["value"]["oneOf"]
            assert [o["title"] for o in options] == [
                "Joint (assets.first_bank.joint)",
                "Joint (assets.second_bank.joint)",
            ]
            second = options[1]["const"]
            return {"value": second}

        script = Script(pick, True)
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "reconcile_account",
                {**_reconcile_args(), "account": "Joint"},
                handler=script,
            )
        )
        assert script.questions[0][0] == "Which account did you mean by 'Joint'?"
        assert "Joint (assets.second_bank.joint)" in script.questions[1][0]
        assert out["account_id"] == second and out["reconciliation_id"]
        # Three rounds: which account, then the confirmation (the choice rode
        # requestState), then the write.
        assert _outcomes("reconcile_account") == [
            ["asked"],
            ["accepted", "asked"],
            ["accepted"],
        ]

    def test_declining_the_choice_is_an_error_that_writes_nothing(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _set(world["client"], "when_supported")
        before = _counts()
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "account_balance",
                {"account": "joint"},
                handler=Script("decline"),
            )
        )
        assert "did not choose one" in out["error"]
        assert _counts() == before

    def test_a_read_tool_resolves_the_choice(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _set(world["client"], "when_supported")
        script = Script(
            lambda schema: {"value": schema["properties"]["value"]["oneOf"][0]["const"]}
        )
        result = _call(
            (live_server.url, world["token"]),
            "account_balance",
            {"account": "joint"},
            handler=script,
        )
        assert not result.is_error
        assert len(script.questions) == 1


class TestOtherWrites:
    def test_dispose_asset_asks_with_the_figures(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        c = world["client"]
        house = c.post(
            "/accounts", json={"name": "House", "type": "property", "path": "assets.house"}
        ).json()
        resp = c.post(
            f"/accounts/{house['id']}/value-changes",
            json={"as_of": _day(400), "amount": "500000.00", "kind": "capital"},
        )
        assert resp.status_code == 201, resp.text
        _set(c, "always")
        before = _counts()
        script = Script("decline")
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "dispose_asset",
                {"account": "assets.house", "as_of": _day(0)},
                handler=script,
            )
        )
        assert out["declined"] is True
        assert script.questions[0][0] == (
            f"Close House (assets.house) on {_day(0)}? Left on the asset: 500,000.00 USD, posted "
            "as a change in value of -500,000.00 USD. Total loss: -500,000.00 USD. The account "
            "closes at zero."
        )
        assert _counts() == before
        assert c.get(f"/accounts/{house['id']}").json()["closed_at"] is None

    def test_activating_a_budget_asks_only_when_it_replaces_one(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _set(world["client"], "always")
        target = (live_server.url, world["token"])
        first = Script()
        out = _payload(
            _call(target, "save_budget", {"name": "Plan A", "activate": True}, handler=first)
        )
        assert out["state"] == "active" and first.questions == []  # nothing to replace
        second = Script("decline")
        out = _payload(
            _call(target, "save_budget", {"name": "Plan B", "activate": True}, handler=second)
        )
        assert out["declined"] is True
        assert second.questions[0][0] == (
            "Make 'Plan B' the active budget? It replaces 'Plan A', which stays as a scenario."
        )
        listed = _payload(_call(target, "list_budgets", {}))
        assert [b["name"] for b in listed["budgets"]] == ["Plan A"]
        third = Script(True)
        out = _payload(
            _call(target, "save_budget", {"name": "Plan B", "activate": True}, handler=third)
        )
        assert out["state"] == "active"

    def test_starting_balance_without_one_asks_nothing(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _set(world["client"], "always")
        script = Script()
        out = _payload(
            _call(
                (live_server.url, world["token"]),
                "set_starting_balance",
                {"account": "assets.checking", "remove": True},
                handler=script,
            )
        )
        assert out["status"] == "none" and script.questions == []


class TestStartingBalance:
    def test_set_and_remove_ask_with_the_figure(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        from purser.core import ledger as core
        from tests.test_starting_balance import _fed

        with get_sessionmaker()() as s:
            account, _ = _fed(
                s, bank_balance="1500.00", rows=[(5, Decimal("100.00"), core.Status.POSTED)]
            )
            path, name = account.path, account.name
            s.commit()
        _set(world["client"], "always")
        target = (live_server.url, world["token"])
        accept = Script(True)
        out = _payload(_call(target, "set_starting_balance", {"account": path}, handler=accept))
        assert out["status"] == "set" and out["amount"] == "1400.0000"
        [(question, _)] = accept.questions
        assert question.startswith(
            f"Set the starting balance of {name} ({path}) from the bank? Purser posts "
            "1,400.00 USD against Starting balances (equity.opening_balances), dated "
        )
        before = _counts()
        decline = Script("decline")
        out = _payload(
            _call(
                target, "set_starting_balance", {"account": path, "remove": True}, handler=decline
            )
        )
        assert out["declined"] is True
        assert decline.questions[0][0] == (
            f"Remove the starting balance of {name} ({path})? Purser reverses its entry of "
            "1,400.00 USD and stops keeping it in step with the bank."
        )
        assert _counts() == before
        # Already set: a repeat would change nothing, so nothing is asked.
        repeat = Script()
        out = _payload(_call(target, "set_starting_balance", {"account": path}, handler=repeat))
        assert out["status"] == "unchanged" and repeat.questions == []


def test_the_asking_tools_are_declared_in_one_place() -> None:
    """The writes that ask are visible on their registrations (#722)."""
    import purser.mcp.server  # noqa: F401  (registers every tool)
    from purser.mcp import _registry

    assert set(_registry.ASKS) == {
        "dispose_asset",
        "reconcile_account",
        "set_starting_balance",
        "save_budget",
    }


def test_question_digest_binds_the_answer_to_the_figure() -> None:
    """An answer counts only for the question as it stands: the key is a
    digest of the text, so a figure that moved between rounds is asked again."""
    from purser.mcp.asking import _digest

    assert _digest("reconcile_account", "posts +40.00 USD") != _digest(
        "reconcile_account", "posts +41.00 USD"
    )


class TestRequestStateKey:
    """A carried account choice is sealed under a key derived from
    PURSER_ENCRYPTION_KEY, so a retry survives a restart or reaches another
    serve process, and only an instance holding the key can read it."""

    def test_another_instance_with_the_same_key_accepts_it_and_another_key_refuses(
        self,
    ) -> None:
        from cryptography.fernet import Fernet
        from mcp.server.request_state import InvalidRequestState

        from purser.mcp.asking import request_state_security

        key, other = Fernet.generate_key().decode(), Fernet.generate_key().decode()
        sealed = request_state_security(lambda: [key]).codec.seal(b'{"account": "x"}')
        # A second instance (a restart, another replica) built with the same key.
        assert request_state_security(lambda: [key]).codec.unseal(sealed) == b'{"account": "x"}'
        # Rotation: the new key first, the old one still unseals.
        assert request_state_security(lambda: [other, key]).codec.unseal(sealed)
        with pytest.raises(InvalidRequestState):
            request_state_security(lambda: [other]).codec.unseal(sealed)

    def test_the_server_seals_with_the_configured_key(self, migrated_engine: Engine) -> None:
        """The running server's policy reads PURSER_ENCRYPTION_KEY, derived
        for this purpose only: the raw Fernet key does not unseal it."""
        from mcp.server.request_state import AESGCMRequestStateCodec, InvalidRequestState

        from purser import crypto
        from purser.mcp.asking import request_state_security
        from purser.mcp.server import mcp

        sealed = mcp._request_state_security.codec.seal(b"state")  # type: ignore[union-attr]
        fresh = request_state_security().codec
        assert fresh.unseal(sealed) == b"state"
        raw = AESGCMRequestStateCodec([crypto._keys()[0].encode()])
        with pytest.raises(InvalidRequestState):
            raw.unseal(sealed)
