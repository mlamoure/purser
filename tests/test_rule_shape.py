"""A rule's arguments fit its type, or the request is refused in words (issue #728).

Each rule type takes one action: ``categorize`` a category, ``rename`` a payee
name, ``transfer_link`` an account pair and no row predicate. The database
CHECKs enforce that, but their refusal quotes the INSERT and its parameters, so
the service refuses first and names which argument belongs to which type. The
same check covers REST (422 instead of a 500) and MCP ``propose_rule``.

Synthetic data only.
"""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from purser import rules as rules_service
from tests.test_mcp import LiveServer, _mcp_call

CHECKING, SAVINGS, DINING = "assets.checking", "assets.savings", "expenses.dining"
PAYEE_MATCH = {"match_field": "payee", "match_mode": "contains", "match_text": "water co"}

# What a raw database refusal looks like in an answer; none of it may appear.
RAW_SQL_MARKS = ("[SQL", "[parameters", "INSERT INTO", "violates check constraint", "psycopg")


# --------------------------------------------------------------------------
# The check itself: pure, no database
# --------------------------------------------------------------------------

ACTION_OF = {
    "categorize": {"category_id"},
    "rename": {"payee_name"},
    "transfer_link": {"pair_account_a", "pair_account_b"},
}
OWNER_OF = {field: owner for owner, fields in ACTION_OF.items() for field in fields}


class TestFieldsFitTheType:
    @pytest.mark.parametrize(
        ("rule_type", "foreign"),
        [
            (rule_type, field)
            for rule_type in ACTION_OF
            for field in sorted(OWNER_OF)
            if OWNER_OF[field] != rule_type
        ],
    )
    def test_another_types_action_is_refused_and_its_owner_named(
        self, rule_type: str, foreign: str
    ) -> None:
        with pytest.raises(rules_service.RuleError) as refusal:
            rules_service.check_fields_for_type(rule_type, ACTION_OF[rule_type] | {foreign})
        message = str(refusal.value)
        assert message.startswith(f"{foreign} is for type='{OWNER_OF[foreign]}'")
        assert f"a {rule_type} rule takes" in message

    @pytest.mark.parametrize(
        "field",
        [
            "account_ids",
            "match_field",
            "match_mode",
            "match_text",
            "direction",
            "amount_min",
            "amount_max",
        ],
    )
    def test_a_pair_rule_takes_no_row_predicate(self, field: str) -> None:
        with pytest.raises(rules_service.RuleError, match="is for categorize and rename rules"):
            rules_service.check_fields_for_type(
                "transfer_link", ACTION_OF["transfer_link"] | {field}
            )

    @pytest.mark.parametrize("rule_type", sorted(ACTION_OF))
    def test_each_type_needs_its_own_action(self, rule_type: str) -> None:
        with pytest.raises(rules_service.RuleError, match=f"a {rule_type} rule needs"):
            rules_service.check_fields_for_type(rule_type, {"amount_exact", "note"})

    @pytest.mark.parametrize("rule_type", sorted(ACTION_OF))
    def test_each_type_passes_with_its_own_arguments(self, rule_type: str) -> None:
        rules_service.check_fields_for_type(
            rule_type, ACTION_OF[rule_type] | {"amount_exact", "effective_from", "note"}
        )

    @pytest.mark.parametrize("rule_type", ["recategorize", "", None, 7])
    def test_an_unknown_type_is_refused(self, rule_type: object) -> None:
        with pytest.raises(rules_service.RuleError, match="type must be categorize, rename or"):
            rules_service.check_fields_for_type(rule_type, {"category_id"})

    def test_the_text_match_fields_go_together(self) -> None:
        with pytest.raises(rules_service.RuleError, match="go together"):
            rules_service.check_fields_for_type("categorize", {"category_id", "match_text"})
        rules_service.check_fields_for_type(
            "rename", {"payee_name", "match_field", "match_mode", "match_text"}
        )

    def test_an_exact_amount_excludes_a_range(self) -> None:
        with pytest.raises(rules_service.RuleError, match="amount_exact cannot be combined"):
            rules_service.check_fields_for_type(
                "categorize", {"category_id", "amount_exact", "amount_max"}
            )

    def test_a_refusal_speaks_the_callers_words(self) -> None:
        """MCP says ``category`` and ``pair_accounts`` where the service says
        ``category_id`` and ``pair_account_a``."""
        names = {"category_id": "category", "pair_account_a": "pair_accounts"}
        with pytest.raises(rules_service.RuleError) as refusal:
            rules_service.check_fields_for_type(
                "rename", {"payee_name", "pair_account_a"}, names=names
            )
        assert str(refusal.value).startswith("pair_accounts is for type='transfer_link'")
        with pytest.raises(rules_service.RuleError) as refusal:
            rules_service.check_fields_for_type(
                "categorize", {"category_id", "payee_name"}, names=names
            )
        assert "a categorize rule takes category (or securities_trade)" in str(refusal.value)

    def test_closed_vocabularies_and_the_pair_are_checked_by_value(self) -> None:
        base = {"type": "categorize", "category_id": "c", **PAYEE_MATCH}
        rules_service.validate_shape(base)
        for field, bad, expected in [
            ("match_field", "memo", "match_field must be payee, description or"),
            ("match_mode", "regex", "match_mode must be equals, prefix or contains"),
            ("direction", "out", "direction must be debit or credit"),
        ]:
            with pytest.raises(rules_service.RuleError, match=expected):
                rules_service.validate_shape({**base, field: bad})
        with pytest.raises(rules_service.RuleError, match="two different accounts"):
            rules_service.validate_shape(
                {"type": "transfer_link", "pair_account_a": "a", "pair_account_b": "a"}
            )
        # A None value is an unset field.
        rules_service.validate_shape({**base, "payee_name": None, "pair_account_a": None})


# --------------------------------------------------------------------------
# REST: 422 with the reason, never a 500
# --------------------------------------------------------------------------


@pytest.fixture
def world(admin_client: TestClient) -> dict[str, str]:
    ids: dict[str, str] = {}
    for name, type_, path in (("Checking", "checking", CHECKING), ("Savings", "savings", SAVINGS)):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
        ids[path] = resp.json()["id"]
    resp = admin_client.post(
        "/categories", json={"name": "Dining", "type": "category_expense", "path": DINING}
    )
    assert resp.status_code == 201, resp.text
    ids[DINING] = resp.json()["id"]
    token = admin_client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
    ids["agent"] = token.json()["token"]
    return ids


class TestRestRefusesAWrongShape:
    def test_create_answers_422_and_writes_nothing(
        self, world: dict[str, str], client: TestClient
    ) -> None:
        pair = {"pair_account_a": world[CHECKING], "pair_account_b": world[SAVINGS]}
        cases: list[tuple[dict[str, Any], str]] = [
            (
                {"type": "categorize", "category_id": world[DINING], "payee_name": "Water Co"},
                "payee_name is for type='rename'",
            ),
            (
                {"type": "categorize", "category_id": world[DINING], **pair},
                "pair_account_a is for type='transfer_link'",
            ),
            (
                {"type": "rename", "payee_name": "Water Co", "category_id": world[DINING]},
                "category_id is for type='categorize'",
            ),
            (
                {"type": "rename", "payee_name": "Water Co", **pair},
                "pair_account_a is for type='transfer_link'",
            ),
            (
                {"type": "transfer_link", **pair, "category_id": world[DINING]},
                "category_id is for type='categorize'",
            ),
            (
                {"type": "transfer_link", **pair, "payee_name": "Water Co"},
                "payee_name is for type='rename'",
            ),
            (
                {"type": "transfer_link", **pair, **PAYEE_MATCH},
                "match_field is for categorize and rename rules",
            ),
            (
                {"type": "transfer_link", **pair, "account_ids": [world[CHECKING]]},
                "account_ids is for categorize and rename rules",
            ),
            (
                {"type": "transfer_link", **pair, "amount_min": "5.00"},
                "amount_min is for categorize and rename rules",
            ),
            (
                {
                    "type": "transfer_link",
                    "pair_account_a": world[CHECKING],
                    "pair_account_b": world[CHECKING],
                },
                "two different accounts",
            ),
            (
                {"type": "transfer_link", "pair_account_a": world[CHECKING]},
                "a transfer_link rule needs pair_account_a and pair_account_b",
            ),
            ({"type": "categorize", **PAYEE_MATCH}, "a categorize rule needs category_id"),
            ({"type": "rename", **PAYEE_MATCH}, "a rename rule needs payee_name"),
            (
                {"type": "categorize", "category_id": world[DINING], "match_text": "water co"},
                "go together",
            ),
            (
                {
                    "type": "categorize",
                    "category_id": world[DINING],
                    "amount_exact": "25.00",
                    "amount_max": "30.00",
                },
                "amount_exact cannot be combined",
            ),
        ]
        for body, fragment in cases:
            resp = client.post("/rules", json=body)
            assert resp.status_code == 422, (body, resp.text)
            assert fragment in resp.json()["detail"], (body, resp.text)
        assert client.get("/rules").json() == []

    def test_each_type_is_still_created_with_its_own_arguments(
        self, world: dict[str, str], client: TestClient
    ) -> None:
        bodies: list[dict[str, Any]] = [
            {"type": "categorize", "category_id": world[DINING], **PAYEE_MATCH},
            {"type": "rename", "payee_name": "Water Co", **PAYEE_MATCH, "amount_max": "0.00"},
            {
                "type": "transfer_link",
                "pair_account_a": world[CHECKING],
                "pair_account_b": world[SAVINGS],
                "amount_exact": "250.00",
            },
        ]
        for body in bodies:
            resp = client.post("/rules", json=body)
            assert resp.status_code == 201, (body, resp.text)
        assert [rule["type"] for rule in client.get("/rules").json()] == [
            "categorize",
            "rename",
            "transfer_link",
        ]

    def test_an_edit_is_held_to_the_same_shape(
        self, world: dict[str, str], client: TestClient
    ) -> None:
        categorize = client.post(
            "/rules",
            json={
                "type": "categorize",
                "category_id": world[DINING],
                "amount_exact": "25.00",
                **PAYEE_MATCH,
            },
        ).json()
        rename = client.post(
            "/rules", json={"type": "rename", "payee_name": "Water Co", **PAYEE_MATCH}
        ).json()
        pair = client.post(
            "/rules",
            json={
                "type": "transfer_link",
                "pair_account_a": world[CHECKING],
                "pair_account_b": world[SAVINGS],
            },
        ).json()
        cases: list[tuple[str, dict[str, Any], str]] = [
            (categorize["id"], {"payee_name": "Water Co"}, "payee_name is for type='rename'"),
            (categorize["id"], {"category_id": None}, "a categorize rule needs category_id"),
            (categorize["id"], {"amount_min": "5.00"}, "amount_exact cannot be combined"),
            (categorize["id"], {"match_mode": None}, "go together"),
            (rename["id"], {"category_id": world[DINING]}, "category_id is for type='categorize'"),
            (rename["id"], {"payee_name": None}, "a rename rule needs payee_name"),
            (pair["id"], {"direction": "debit"}, "direction is for categorize and rename rules"),
            (pair["id"], {"pair_account_b": world[CHECKING]}, "two different accounts"),
        ]
        before = client.get("/rules").json()
        for rule_id, changes, fragment in cases:
            resp = client.patch(f"/rules/{rule_id}", json=changes)
            assert resp.status_code == 422, (changes, resp.text)
            assert fragment in resp.json()["detail"], (changes, resp.text)
        assert client.get("/rules").json() == before
        # A fitting edit still lands: swap the exact amount for a range in one request.
        ok = client.patch(
            f"/rules/{categorize['id']}", json={"amount_exact": None, "amount_max": "30.00"}
        )
        assert ok.status_code == 200, ok.text


# --------------------------------------------------------------------------
# MCP propose_rule: a plain refusal, never the database's
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


class TestProposeRuleRefusesAWrongShape:
    def test_the_reported_call_is_refused_in_words(
        self, world: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#728: a categorize rule sent payee_name answered the raw
        CheckViolation, INSERT statement and encrypted parameters included."""
        (result,) = _mcp_call(
            live_server.url,
            world["agent"],
            [
                (
                    "propose_rule",
                    {"type": "categorize", "category": DINING, "payee_name": "Water Co"},
                )
            ],
        )
        assert result["error"] == (
            "payee_name is for type='rename': a categorize rule takes category (or "
            "securities_trade) and picks its rows with match_field, match_mode and match_text "
            "(match_field='payee' matches on the payee)"
        )
        assert client.get("/rules").json() == []

    def test_every_type_refuses_an_argument_of_another_type(
        self, world: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        pair = [CHECKING, SAVINGS]
        categorize = {"type": "categorize", "category": DINING}
        rename = {"type": "rename", "payee_name": "Water Co"}
        link = {"type": "transfer_link", "pair_accounts": pair}
        cases: list[tuple[dict[str, Any], str]] = [
            ({**categorize, "payee_name": "Water Co"}, "payee_name is for type='rename'"),
            ({**categorize, "pair_accounts": pair}, "pair_accounts is for type='transfer_link'"),
            ({**categorize, "window_days": 5}, "only to transfer_link"),
            ({**rename, "category": DINING}, "category is for type='categorize'"),
            (
                {**rename, "securities_trade": True, "account": CHECKING},
                "securities_trade is for type='categorize'",
            ),
            ({**rename, "pair_accounts": pair}, "pair_accounts is for type='transfer_link'"),
            ({**rename, "window_days": 5}, "only to transfer_link"),
            ({**link, "category": DINING}, "category is for type='categorize'"),
            ({**link, "securities_trade": True}, "securities_trade is for type='categorize'"),
            ({**link, "payee_name": "Water Co"}, "payee_name is for type='rename'"),
            ({**link, **PAYEE_MATCH}, "match_field is for categorize and rename rules"),
            ({**link, "account": CHECKING}, "account is for categorize and rename rules"),
            ({**link, "direction": "debit"}, "direction is for categorize and rename rules"),
            # ...and a type without its own argument, or with half of one.
            ({"type": "categorize", **PAYEE_MATCH}, "a categorize rule needs category"),
            ({"type": "rename", **PAYEE_MATCH}, "a rename rule needs payee_name"),
            ({"type": "transfer_link"}, "a transfer_link rule needs pair_accounts"),
            ({**link, "pair_accounts": [CHECKING, CHECKING]}, "two different accounts"),
            ({**categorize, "match_text": "water co"}, "go together"),
            ({**categorize, **PAYEE_MATCH, "match_field": "memo"}, "match_field must be payee"),
            ({**rename, **PAYEE_MATCH, "match_mode": "regex"}, "match_mode must be equals"),
            ({**categorize, "direction": "out"}, "direction must be debit or credit"),
            ({"type": "recategorize", "category": DINING}, "type must be categorize, rename or"),
        ]
        results = _mcp_call(
            live_server.url, world["agent"], [("propose_rule", args) for args, _ in cases]
        )
        for (args, fragment), result in zip(cases, results, strict=True):
            assert "error" in result, (args, result)
            assert fragment in result["error"], (args, result["error"])
            for mark in RAW_SQL_MARKS:
                assert mark not in result["error"], (args, result["error"])
        assert client.get("/rules").json() == []

    def test_each_type_is_still_proposed_with_its_own_arguments(
        self, world: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        categorized, renamed, linked = _mcp_call(
            live_server.url,
            world["agent"],
            [
                ("propose_rule", {"type": "categorize", "category": DINING, **PAYEE_MATCH}),
                ("propose_rule", {"type": "rename", "payee_name": "Water Co", **PAYEE_MATCH}),
                (
                    "propose_rule",
                    {
                        "type": "transfer_link",
                        "pair_accounts": [CHECKING, SAVINGS],
                        "amount_exact": "250.00",
                        "effective_from": "2026-01-01",
                    },
                ),
            ],
        )
        assert categorized["when"] == 'payee contains "water co"'
        assert categorized["then"] == f"-> {DINING}"
        assert renamed["then"] == '-> payee "Water Co"'
        assert linked["then"] == f"link {CHECKING} <-> {SAVINGS}"
        assert {r["state"] for r in (categorized, renamed, linked)} == {"draft"}
        assert len(client.get("/rules").json()) == 3

    def test_a_database_refusal_nothing_anticipated_never_quotes_the_statement(
        self, world: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """The backstop in the MCP session runner: a value only the database
        refuses (a priority past INTEGER) answers its one-line reason, without
        the INSERT, its parameters or the failing row."""
        (result,) = _mcp_call(
            live_server.url,
            world["agent"],
            [
                (
                    "propose_rule",
                    {"type": "rename", "payee_name": "Water Co", **PAYEE_MATCH, "priority": 2**40},
                )
            ],
        )
        assert "the database refused this request (" in result["error"]
        for mark in RAW_SQL_MARKS:
            assert mark not in result["error"], result["error"]
        assert "Water Co" not in result["error"]
        assert client.get("/rules").json() == []
