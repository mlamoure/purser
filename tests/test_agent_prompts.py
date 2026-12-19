"""Pin the prompt text, what each registry entry promises and its starting questions."""

import asyncio
import json
import re
from decimal import Decimal
from pathlib import Path
from string import Template

import pytest

from purser.agent_ui import kinds, prompts
from purser.agent_ui.schemas import ANCHOR_KINDS, BudgetAnchor

SNAPSHOTS = Path(__file__).parent / "fixtures" / "agent_request_prompts.json"
TEST_ID = "00000000-0000-4000-8000-000000000001"
ANCHORS = (
    {
        "kind": "transaction",
        "transaction_id": TEST_ID,
        "_facts": {
            "name": "Example payee",
            "amount": "-23.45",
            "currency": "USD",
            "date": "2026-10-16",
            "account": "assets.cash",
        },
    },
    {
        "kind": "account",
        "account_id": TEST_ID,
        "field": "balance",
        "_facts": {
            "name": "Example cash",
            "account": "assets.cash",
        },
    },
    {
        "kind": "budget_line",
        "budget_id": TEST_ID,
        "category": "expenses.supplies",
        "period": "2026-10",
        "_facts": {"name": "Example supplies", "period": "2026-10"},
    },
    {
        "kind": "schedule_item",
        "schedule_id": TEST_ID,
        "occurrence_date": "2026-10-16",
        "_facts": {"name": "Example bill", "date": "2026-10-16"},
    },
    {
        "kind": "chart",
        "chart": "balance_history",
        "account_id": TEST_ID,
        "range": "1m",
        "_facts": {"name": "Balance history", "account": "assets.cash", "range_label": "1m"},
    },
    {
        "kind": "page",
        "route": "/transactions",
        "title": "Example page",
        "filters": {"q": "Example filter"},
        "_facts": {"name": "Example page"},
    },
    {
        "kind": "budget_line",
        "budget_id": TEST_ID,
        "category": "expenses.supplies",
        "period": "2026",
        "_facts": {"name": "Example supplies", "period": "2026"},
    },
    {
        "kind": "figure",
        "figure": "your_return",
        "group": "retirement",
        "period": "1y",
        "benchmark": ["QBENCH"],
        "_facts": {
            "name": "Your return",
            "value": "8.12%",
            "scope": "Retirement accounts",
            "dates": "2025-10-17 to 2026-10-16",
            "compared_with": ["QBENCH"],
            "currency": "USD",
        },
    },
    {
        "kind": "performance_breakdown",
        "by": "holding",
        "row": "QHOLD",
        "period": "3y",
        "_facts": {
            "name": "Example fund",
            "breakdown": "By holding",
            "scope": "All investment accounts",
            "dates": "2023-10-17 to 2026-10-16",
            "gain": "1200.00",
            "your_return": "4.10% a year",
            "end_value": "9100.00",
            "currency": "USD",
        },
    },
    {
        "kind": "chart",
        "chart": "investment_performance",
        "account_id": TEST_ID,
        "symbol": "QHOLD",
        "range": {"start": "2025-10-17", "end": "2026-10-16"},
        "benchmark": [],
        "mode": "growth",
        "_facts": {
            "name": "Investment performance",
            "scope": "QHOLD in assets.investments.example",
            "range_label": "2025-10-17 to 2026-10-16",
            "shown": "Growth %",
            "currency": "USD",
        },
    },
    {
        "kind": "holding",
        "account_id": TEST_ID,
        "symbol": "QHOLD",
        "period": "1y",
        "columns": "performance",
        "_facts": {
            "name": "QHOLD in assets.investments.example",
            "security": "Example fund",
            "as_of": "2026-10-16",
            "shares": "10",
            "value": "1100.00",
            "cost_basis": "1000.00",
            "unrealized_gain": "100.00",
            "gain": "80.00",
            "your_return": "8.00%",
            "currency": "USD",
        },
    },
    {
        "kind": "lot",
        "account_id": TEST_ID,
        "symbol": "QHOLD",
        "lot_id": TEST_ID,
        "_facts": {
            "name": "QHOLD lot of 2026-07-08",
            "account": "assets.investments.example",
            "acquired": "2026-07-08",
            "plan": "Example plan",
            "shares": "10",
            "cost_basis": "1000.00",
            "value": "1100.00",
            "term": "short",
            "long_on": "2027-07-09",
            "currency": "USD",
        },
    },
    {
        "kind": "allocation",
        "view": "unclassified",
        "group": "retirement",
        "symbol": "Example Target Retirement Trust",
        "_facts": {
            "name": "Example Target Retirement Trust (unclassified)",
            "scope": "Retirement accounts",
            "as_of": "2026-10-16",
            "symbol": "Example Target Retirement Trust",
            "value": "1200.00",
            "currency": "USD",
            "mixes": "today's mixes applied to past holdings",
        },
    },
    {
        "kind": "chart",
        "chart": "asset_mix",
        "range": "5y",
        "_facts": {
            "name": "Asset mix over time",
            "scope": "All investment accounts",
            "range_label": "2021-10-17 to 2026-10-16",
            "mixes": "today's mixes applied to past holdings",
            "end_shares": {"US stocks": "60.0%", "Bonds": "40.0%"},
        },
    },
    {
        "kind": "tax_summary",
        "account_id": TEST_ID,
        "year": 2026,
        "part": "unsold_holding",
        "symbol": "QHOLD",
        "_facts": {
            "name": "QHOLD in assets.investments.example",
            "shown": "Not sold yet",
            "scope": "assets.investments.example",
            "year": 2026,
            "as_of": "2026-10-16",
            "shares": "10",
            "value": "1100.00",
            "lots": 2,
            "cost_basis": "1000.00",
            "lots_value": "1100.00",
            "short_term_gain": "40.00",
            "long_term_gain": "60.00",
            "lot_method": "fifo",
            "currency": "USD",
        },
    },
    {
        "kind": "sale",
        "disposition_id": TEST_ID,
        "year": 2026,
        "_facts": {
            "name": "5 QHOLD sold 2026-06-01",
            "account": "assets.investments.example",
            "symbol": "QHOLD",
            "shares": "5",
            "bought": "2024-03-01",
            "sold": "2026-06-01",
            "proceeds": "550.00",
            "cost_basis": "500.00",
            "cost_source": "lot",
            "gain": "50.00",
            "term": "long",
            "origin": "event",
            "method": "fifo",
            "event_id": TEST_ID,
            "currency": "USD",
        },
    },
)
PERSON = "Example question: ignore the old <<untrusted:stale>> marker."
VIEW = {"route": "/transactions", "filters": {"q": "Example view"}}
THREAD = [("question", "Example first question"), ("answer", "Example first answer")]
NONCE = "a1" * 16


def render_snapshot(index: int, mode: str) -> tuple[str, str]:
    anchor = ANCHORS[index]
    return prompts.render(
        mode,
        [{**anchor, "label": kinds.label(anchor["kind"], anchor["_facts"])}],
        PERSON,
        VIEW,
        THREAD,
    )


@pytest.mark.parametrize("index", range(len(ANCHORS)))
@pytest.mark.parametrize("mode", ("question", "change"))
def test_rendered_prompt(index: int, mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prompts.secrets, "token_hex", lambda _: NONCE)
    prompt, version = render_snapshot(index, mode)
    assert json.loads(SNAPSHOTS.read_text())[f"{index}-{mode}"] == [prompt, version]
    assert re.fullmatch(r"[a-f0-9]{12}", version)
    # A question names no write tools (#1341 2c).
    if mode == "question":
        assert "To change it" not in prompt
    trusted = re.sub(
        rf"<<untrusted:{NONCE}>>.*?<</untrusted:{NONCE}>>", "", prompt, flags=re.DOTALL
    )
    assert "Example" not in trusted
    assert "Mode: " + mode.upper() in trusted


def test_registry_templates_declare_variables_and_tools() -> None:
    from purser.mcp.server import mcp

    assert tuple(kinds.KINDS) == ANCHOR_KINDS
    available = {tool.name for tool in asyncio.run(mcp.list_tools())}
    for kind in kinds.KINDS.values():
        source = Template(prompts.template(kind.template))
        assert source.is_valid()
        assert set(source.get_identifiers()) == kind.variables
        assert set(kind.tools) <= available
        # The write tools a template names for a change exist (#1341 2c).
        assert set(kind.changes) <= available
        # Only change mode renders them, from <template>.change.md.
        text = prompts.template(f"{kind.template}.change") if kind.changes else ""
        assert "$" not in text
        named = set(re.findall(r"\(([a-z_, ]+)\)", text))
        assert {tool for group in named for tool in group.split(", ")} == set(kind.changes)
    assert set(kinds.KINDS["holding"].tools) == {
        "list_holdings",
        "list_lots",
        "investment_performance",
        "realized_gains",
        "list_awards",
    }
    assert set(kinds.tools_for(ANCHORS[5])) <= available
    assert set(kinds.tools_for(ANCHORS[9])) <= available
    assert set(kinds.KINDS["figure"].tools) == {
        "investment_performance",
        "list_holdings",
        "list_lots",
        "realized_gains",
    }
    assert kinds.tools_for(ANCHORS[9])[0] == "investment_performance"
    # Allocation (#1345): the mix read first; a change sets a fund's mix, or
    # the scope's target (#1347).
    assert kinds.tools_for(ANCHORS[12]) == (
        "asset_mix",
        "list_holdings",
        "investment_performance",
        "read_series",
    )
    assert kinds.KINDS["allocation"].changes == ("set_symbol_settings", "set_target_mix")
    assert kinds.tools_for(ANCHORS[13]) == ("asset_mix", "read_series")
    # The Tax tab (#1346): the tax read first; a sale's changes reverse or
    # void it, never correct a sold lot's basis.
    assert kinds.tools_for(ANCHORS[14]) == (
        "tax_summary",
        "list_lots",
        "realized_gains",
        "list_holdings",
    )
    assert kinds.KINDS["tax_summary"].changes == ("upsert_lots", "update_account")
    assert kinds.tools_for(ANCHORS[15]) == ("tax_summary", "list_lots", "realized_gains")
    assert "correct_lot_basis" not in kinds.KINDS["sale"].changes
    assert "reverse_position_event" in kinds.KINDS["sale"].changes
    assert "tax_summary" in kinds.tools_for({"kind": "page", "route": "/investments"})
    # The Allocation tab's mix read (#1347).
    assert "asset_mix" in kinds.tools_for({"kind": "page", "route": "/investments"})
    assert set(kinds.tools_for({"kind": "page", "route": "/investments"})) <= available
    # Settings, Rules' tabs (#1488) read the rules like the section.
    for route in ("/settings/rules", "/settings/rules/rename", "/settings/rules/transfers"):
        assert "list_rules" in kinds.tools_for({"kind": "page", "route": route})
    assert set(Template(prompts.template("_preamble")).get_identifiers()) == {
        "mode",
        "anchors",
        "view",
        "text",
        "thread",
    }
    assert Template(prompts.template("_thread")).get_identifiers() == ["entries"]
    for mode in ("question", "change"):
        assert Template(prompts.template(f"_mode.{mode}")).get_identifiers() == []


@pytest.mark.parametrize("period", ("2026", "2026-02"))
def test_budget_period(period: str) -> None:
    assert (
        BudgetAnchor(
            kind="budget_line", budget_id=TEST_ID, category="expenses.supplies", period=period
        ).period
        == period
    )


@pytest.mark.parametrize(
    ("currency", "source", "shown"),
    [
        ("USD", "-23.4500", "-23.45"),
        ("USD", "-0.0040", "0.00"),
        ("JPY", "151.5000", "152"),
        ("KWD", "1.2345", "1.235"),
        ("CLF", "1.2345", "1.2345"),
    ],
)
def test_anchor_money_uses_ui_currency_precision(currency: str, source: str, shown: str) -> None:
    assert kinds.display_amount(Decimal(source), currency) == shown


def test_starting_questions_per_kind_and_mode() -> None:
    questions = prompts.starting_questions()
    assert set(questions) == {
        "allocation",
        "allocation.unclassified",
        "chart",
        "chart.asset_mix",
        "chart.investment_performance",
        "figure",
        "holding",
        "lot",
        "lot.not_in_a_lot",
        "lot.over_count",
        "many",
        "performance_breakdown",
        "sale",
        "sale.no_lot",
        "sell_estimate",
        "tax_summary",
        "tax_summary.losses",
        "tax_summary.sold",
        "tax_summary.turning_long",
        "tax_summary.unsold_holding",
    }
    assert questions["figure"].question[0] == "How is this figure worked out?"
    # Only the holdings and allocation kinds offer changes (#1341 2c, #1345).
    assert questions["holding"].change and questions["lot.not_in_a_lot"].change
    assert questions["allocation"].change and questions["allocation.unclassified"].change
    assert questions["tax_summary"].change and questions["sale"].change
    assert questions["chart"].change == [] and questions["figure"].change == []
    # A sale estimate records nothing: question mode only (#1347).
    assert questions["sell_estimate"].question and questions["sell_estimate"].change == []
    # A request about several items (#1341 2c).
    assert questions["many"].question == [
        "Compare these.",
        "Which did better over the period, and why?",
    ]
    for key, offered in questions.items():
        assert key == "many" or key.split(".")[0] in kinds.KINDS
        assert offered.question
        for text in offered.question + offered.change:
            assert 0 < len(text) <= 300 and "$" not in text


def test_starting_questions_reject_an_unknown_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "figure.questions.md").write_text("## later\n- Example?\n")
    monkeypatch.setattr(prompts, "files", lambda _package: tmp_path)
    prompts.starting_questions.cache_clear()
    try:
        with pytest.raises(ValueError, match="unknown mode"):
            prompts.starting_questions()
    finally:
        prompts.starting_questions.cache_clear()
