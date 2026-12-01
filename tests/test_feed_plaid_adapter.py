"""The Plaid provider's adapter and client (#688 slice 1b): the account set is
a pure function of the archived bundle, numbers stay exact Decimals, cash is
only a currency position, Plaid's errors map onto the issue codes feed
health reads, and the client sends its keys only to the configured host.
No test reaches Plaid (``tests/plaid_fake.py``)."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from purser.feed import envelope, plaid
from purser.feed.providers import plaid as plaid_provider
from tests import plaid_fake as fake

KEYS = plaid.Keys(environment="sandbox", client_id=fake.CLIENT_ID, secret=fake.SECRET)


def standard_bundle() -> dict:
    return fake.bundle(
        ("/item/get", 200, fake.item_body()),
        ("/investments/holdings/get", 200, fake.holdings_body()),
    )


def by_id(account_set: dict) -> dict[str, dict]:
    return {a["id"]: a for a in account_set["accounts"]}


class TestAccountSet:
    def test_investment_accounts_only_with_exact_figures(self) -> None:
        out = plaid_provider.account_set(standard_bundle())
        accounts = by_id(out)
        assert set(accounts) == {"acct-ira", "acct-401k"}  # checking is a later slice
        ira = accounts["acct-ira"]
        # The mask is its own key, never part of the name (#961).
        assert ira["name"] == "Example IRA"
        assert ira[plaid_provider.MASK] == fake.IRA_MASK
        assert accounts["acct-401k"]["name"] == "Example 401k"
        assert accounts["acct-401k"][plaid_provider.MASK] == fake.K401_MASK
        assert ira["conn_id"] == "item-example-1"
        assert ira["currency"] == "USD"
        assert ira["balance"] == "320.76"
        assert ira[plaid_provider.REPORTED_CASH] == "0.01"
        assert ira[plaid_provider.STATED_TYPE] == "brokerage"
        assert ira["transactions"] == []
        assert ira["holdings"] == [
            {
                "id": "acct-ira:sec-aaax",
                "symbol": "AAAX",
                "description": "Example Equity Fund",
                "currency": "USD",
                "shares": "3.000000005",
                "market_value": "320.75",
                "cost_basis": None,
            }
        ]
        assert out["connections"][0]["name"] == "Example Brokerage"
        assert out["errlist"] == []
        assert envelope.version(out) == 2
        assert envelope.institution_of(out, ira).name == "Example Brokerage"

    def test_money_market_fund_stays_a_holding_and_only_currency_is_cash(self) -> None:
        k401 = by_id(plaid_provider.account_set(standard_bundle()))["acct-401k"]
        assert [h["symbol"] for h in k401["holdings"]] == ["BBBX", "MMFX"]
        assert k401[plaid_provider.REPORTED_CASH] == "12345.67"
        assert k401["holdings"][0]["cost_basis"] == "11000.5"
        assert k401["holdings"][0]["shares"] == "121.123456789"

    def test_cash_flag_alone_never_makes_cash(self) -> None:
        body = fake.holdings_body()
        body["securities"].append(
            fake.security(
                "sec-coin",
                name="Example Coin",
                type="cryptocurrency",
                is_cash_equivalent=True,
                iso_currency_code=None,
            )
        )
        body["securities"].append(
            fake.security(
                "sec-cad",
                name="Canadian Dollar",
                type="cash",
                iso_currency_code="CAD",
                is_cash_equivalent=True,
            )
        )
        body["securities"].append(
            fake.security(
                "sec-nocode", name="Cash of no stated currency", type="cash", iso_currency_code=None
            )
        )
        for sec in ("sec-coin", "sec-cad", "sec-nocode"):
            body["holdings"].append(fake.holding("acct-ira", sec, "1", "5", "5"))
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()), ("/investments/holdings/get", 200, body)
            )
        )
        ira = by_id(out)["acct-ira"]
        symbols = {h["symbol"] for h in ira["holdings"]}
        assert {"Example Coin", "Canadian Dollar", "Cash of no stated currency"} <= symbols
        assert ira[plaid_provider.REPORTED_CASH] == "0.01"

    def test_no_currency_position_reports_zero_cash(self) -> None:
        body = fake.holdings_body()
        body["holdings"] = [h for h in body["holdings"] if h["security_id"] != "sec-usd"]
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()), ("/investments/holdings/get", 200, body)
            )
        )
        assert by_id(out)["acct-ira"][plaid_provider.REPORTED_CASH] == "0"

    def test_shared_ticker_gets_distinct_symbols(self, migrated_engine: object) -> None:
        body = fake.holdings_body()
        body["securities"].append(
            fake.security("sec-aaax-b", name="Example Equity Fund B", ticker_symbol="AAAX")
        )
        body["holdings"].append(fake.holding("acct-ira", "sec-aaax-b", "1", "2", "2"))
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()), ("/investments/holdings/get", 200, body)
            )
        )
        symbols = [h["symbol"] for h in by_id(out)["acct-ira"]["holdings"]]
        # The security id's tag, never a piece of the id itself (#1013).
        from purser import crypto

        assert symbols == [
            f"AAAX #{crypto.security_tag('sec-aaax')}",
            f"AAAX #{crypto.security_tag('sec-aaax-b')}",
        ]
        assert len(set(symbols)) == 2 and not any("aaax" in s for s in symbols)

    def test_missing_ticker_falls_back_to_name_then_unknown(self, migrated_engine: object) -> None:
        body = fake.holdings_body()
        body["securities"].append(fake.security("sec-plan", name="Example Plan Fund"))
        body["securities"].append(fake.security("sec-anon"))
        body["holdings"].append(fake.holding("acct-ira", "sec-plan", "1", "2", "2"))
        body["holdings"].append(fake.holding("acct-ira", "sec-anon", "1", "2", "2"))
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()), ("/investments/holdings/get", 200, body)
            )
        )
        symbols = [h["symbol"] for h in by_id(out)["acct-ira"]["holdings"]]
        # No ticker and no name: UNKNOWN and the id's tag, never Plaid's id
        # (#1013: DESIGN §7.7 withholds provider identifiers from agents).
        assert "Example Plan Fund" in symbols
        assert plaid_provider.unnamed_symbol("sec-anon") in symbols
        assert not any("anon" in s for s in symbols)

    def test_unvested_units_are_left_out_and_flagged(self) -> None:
        body = fake.holdings_body()
        body["holdings"][0].update(vested_quantity=Decimal("2"), vested_value=Decimal("213.83332"))
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()), ("/investments/holdings/get", 200, body)
            )
        )
        ira = by_id(out)["acct-ira"]
        assert ira["holdings"][0]["shares"] == "2"
        assert ira["holdings"][0]["market_value"] == "213.83332"
        assert ira[plaid_provider.UNVESTED] is True

    def test_balance_date_from_item_status_when_the_account_has_none(self) -> None:
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body(last_successful_update="2026-11-28T03:00:00Z")),
                ("/investments/holdings/get", 200, fake.holdings_body()),
            )
        )
        stamp = by_id(out)["acct-ira"]["balance-date"]
        assert datetime.fromtimestamp(stamp, UTC) == datetime(2026, 11, 28, 3, tzinfo=UTC)

    def test_the_bundle_fetch_time_dates_a_balance_nothing_else_dates(self) -> None:
        out = plaid_provider.account_set(standard_bundle())
        stamp = by_id(out)["acct-ira"]["balance-date"]
        assert datetime.fromtimestamp(stamp, UTC) == datetime(2026, 11, 29, 12, tzinfo=UTC)


class TestIssues:
    @pytest.mark.parametrize(
        ("code", "issue"),
        [
            ("ITEM_LOGIN_REQUIRED", "con.auth"),
            ("INVALID_CREDENTIALS", "con.auth"),
            ("INVALID_MFA", "con.auth"),
            ("INSUFFICIENT_CREDENTIALS", "con.auth"),
            ("ITEM_LOCKED", "con.auth.bank"),
            ("PASSWORD_RESET_REQUIRED", "con.auth.bank"),
            ("USER_SETUP_REQUIRED", "con.auth.bank"),
            ("ACCESS_NOT_GRANTED", "con.accounts"),
            ("NO_ACCOUNTS", "con.accounts"),
            ("NO_INVESTMENT_ACCOUNTS", "con.accounts"),
            ("ITEM_NOT_FOUND", "con.removed"),
            ("PRODUCT_NOT_READY", "gen.not_ready"),
            ("INSTITUTION_DOWN", "gen.unavailable"),
        ],
    )
    def test_item_error_on_item_get(self, code: str, issue: str) -> None:
        out = plaid_provider.account_set(
            fake.bundle(("/item/get", 200, fake.item_body(error_code=code)))
        )
        assert [e["code"] for e in out["errlist"]] == [issue]
        assert out["errlist"][0]["conn_id"] == "item-example-1"
        assert out["accounts"] == []
        assert envelope.issues(out)[0].prefix == issue.split(".")[0]
        # Only connection-level issues flag the connection (decision 97).
        assert envelope.needs_attention(out) is issue.startswith("con")

    def test_a_refused_holdings_call_is_an_issue(self) -> None:
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()),
                (
                    "/investments/holdings/get",
                    400,
                    fake.error_body("ITEM_ERROR", "NO_INVESTMENT_ACCOUNTS"),
                ),
            )
        )
        assert [e["code"] for e in out["errlist"]] == ["con.accounts"]
        assert out["accounts"] == []

    def test_item_not_found_on_item_get_names_the_item_from_nowhere(self) -> None:
        out = plaid_provider.account_set(
            fake.bundle(("/item/get", 400, fake.error_body("ITEM_ERROR", "ITEM_NOT_FOUND")))
        )
        assert [e["code"] for e in out["errlist"]] == ["con.removed"]

    def test_plaid_error_text_is_never_carried(self) -> None:
        out = plaid_provider.account_set(
            fake.bundle(("/item/get", 200, fake.item_body(error_code="ITEM_LOGIN_REQUIRED")))
        )
        assert fake.ACCESS_TOKEN_MARK not in json.dumps(out)
        assert "Repair" in out["errlist"][0]["msg"]

    def test_consent_expiry_soon_is_raised(self) -> None:
        soon = fake.item_body(consent_expiration_time="2026-12-10T00:00:00Z")
        later = fake.item_body(consent_expiration_time="2027-03-01T00:00:00Z")
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, soon), ("/investments/holdings/get", 200, fake.holdings_body())
            )
        )
        assert [e["code"] for e in out["errlist"]] == [plaid_provider.CONSENT_CODE]
        assert len(out["accounts"]) == 2
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, later), ("/investments/holdings/get", 200, fake.holdings_body())
            )
        )
        assert out["errlist"] == []


class TestRowIdentity:
    def test_rows_are_refused_never_given_the_simplefin_recipe(self) -> None:
        with pytest.raises(plaid_provider.PlaidRowsUnsupported):
            plaid_provider.PROVIDER.row_identities(
                {"id": "acct-ira", "transactions": [{"amount": "1", "posted": 1}]}
            )
        assert plaid_provider.PROVIDER.row_identities({"id": "a", "transactions": []}) == []


_amount = st.decimals(
    min_value=Decimal("-1000000"),
    max_value=Decimal("1000000"),
    places=8,
    allow_nan=False,
    allow_infinity=False,
)
_quantity = st.decimals(
    min_value=Decimal("0"),
    max_value=Decimal("100000"),
    places=18,
    allow_nan=False,
    allow_infinity=False,
)


@settings(max_examples=60, deadline=None)
@given(
    balance=_amount,
    rows=st.lists(st.tuples(_quantity, _amount), min_size=1, max_size=6),
    cash=_amount,
)
def test_property_decimals_survive_exactly_and_the_set_is_pure(
    balance: Decimal, rows: list[tuple[Decimal, Decimal]], cash: Decimal
) -> None:
    body = fake.holdings_body()
    body["accounts"] = body["accounts"][:1]
    body["accounts"][0]["balances"]["current"] = balance
    body["securities"] = [fake.security("sec-usd", type="cash", name="Dollar")]
    body["holdings"] = [fake.holding("acct-ira", "sec-usd", "1", "1", "0")]
    body["holdings"][0]["institution_value"] = cash
    for n, (quantity, value) in enumerate(rows):
        body["securities"].append(fake.security(f"sec-{n}", ticker_symbol=f"S{n}X"))
        h = fake.holding("acct-ira", f"sec-{n}", "1", "1", "0")
        h.update(quantity=quantity, institution_value=value)
        body["holdings"].append(h)
    bundle = fake.bundle(
        ("/item/get", 200, fake.item_body()), ("/investments/holdings/get", 200, body)
    )
    first = plaid_provider.account_set(bundle)
    # Pure: the same bundle, re-read (as replay and every reader do), is the
    # same account set; canonical archiving round-trips it.
    archived = json.loads(json.dumps(bundle, sort_keys=True))
    assert plaid_provider.account_set(archived) == first
    (account,) = first["accounts"]
    assert Decimal(account["balance"]) == balance
    assert Decimal(account[plaid_provider.REPORTED_CASH]) == cash
    for (quantity, value), out in zip(rows, account["holdings"], strict=True):
        assert Decimal(out["shares"]) == quantity
        assert Decimal(out["market_value"]) == value


class TestClient:
    def test_keys_go_in_headers_to_the_environment_host_only(self) -> None:
        f = fake.FakePlaid().standard()
        with httpx.Client(transport=f.transport()) as client:
            bundle = plaid_provider.fetch_bundle(
                KEYS,
                fake.ACCESS_TOKEN_MARK,
                fetched_at=datetime(2026, 11, 29, tzinfo=UTC),
                client=client,
            )
        assert [c["endpoint"] for c in bundle["calls"]] == [
            "/item/get",
            "/investments/holdings/get",
        ]
        assert set(f.hosts) == {"https://sandbox.plaid.com"}
        for _endpoint, headers, body in f.calls:
            assert headers["plaid-client-id"] == fake.CLIENT_ID
            assert headers["plaid-secret"] == fake.SECRET
            assert fake.SECRET not in json.dumps(body)
        archived = json.dumps(bundle)
        assert fake.SECRET not in archived and fake.CLIENT_ID not in archived
        assert fake.ACCESS_TOKEN_MARK not in archived
        assert all(c["params"] == {} for c in bundle["calls"])

    def test_bodies_are_archived_verbatim(self) -> None:
        f = fake.FakePlaid().standard()
        with httpx.Client(transport=f.transport()) as client:
            bundle = plaid_provider.fetch_bundle(
                KEYS, "tok", fetched_at=datetime(2026, 11, 29, tzinfo=UTC), client=client
            )
        assert bundle["calls"][1]["body"] == fake.dumps(fake.holdings_body())

    def test_an_item_that_needs_the_person_skips_holdings(self) -> None:
        f = fake.FakePlaid().standard()
        f.answer("/item/get", fake.item_body(error_code="ITEM_LOGIN_REQUIRED"))
        with httpx.Client(transport=f.transport()) as client:
            bundle = plaid_provider.fetch_bundle(
                KEYS, "tok", fetched_at=datetime(2026, 11, 29, tzinfo=UTC), client=client
            )
        assert [c["endpoint"] for c in bundle["calls"]] == ["/item/get"]
        assert f.count("/investments/holdings/get") == 0
        assert f.count("/item/get") == 1

    @pytest.mark.parametrize(
        ("error_type", "code", "status"),
        [
            ("INVALID_INPUT", "INVALID_API_KEYS", 400),
            ("RATE_LIMIT_EXCEEDED", "ITEM_GET_LIMIT", 429),
            ("API_ERROR", "INTERNAL_SERVER_ERROR", 500),
        ],
    )
    def test_refusals_that_are_no_answer_about_the_item_raise(
        self, error_type: str, code: str, status: int
    ) -> None:
        f = fake.FakePlaid().standard()
        f.answer("/item/get", fake.error_body(error_type, code), status=status)
        with (
            httpx.Client(transport=f.transport()) as client,
            pytest.raises(plaid.PlaidError) as exc,
        ):
            plaid_provider.fetch_bundle(
                KEYS, "tok", fetched_at=datetime(2026, 11, 29, tzinfo=UTC), client=client
            )
        assert exc.value.error_code == code
        assert fake.ACCESS_TOKEN_MARK not in str(exc.value)
        assert exc.value.rate_limited is (error_type == "RATE_LIMIT_EXCEEDED")
        assert exc.value.keys_rejected is (code == "INVALID_API_KEYS")

    def test_transport_failure_says_only_its_type(self) -> None:
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"cannot reach {request.url} with {fake.SECRET}")

        with (
            httpx.Client(transport=httpx.MockTransport(broken)) as client,
            pytest.raises(plaid.PlaidError) as exc,
        ):
            plaid.call(KEYS, "/item/get", {"access_token": "tok"}, client=client)
        assert str(exc.value) == "Plaid /item/get failed: TRANSPORT/ConnectError"

    def test_only_fixed_endpoints_and_known_environments(self) -> None:
        with pytest.raises(ValueError):
            plaid.request(KEYS, "https://elsewhere.example.com/x", {})
        with pytest.raises(ValueError):
            plaid.request(KEYS, "/item/get?x=1", {})
        with pytest.raises(ValueError):
            plaid.Keys(environment="development", client_id="a", secret="b")
        assert fake.SECRET not in repr(KEYS)

    def test_responses_parse_numbers_as_decimals(self) -> None:
        assert plaid.parse('{"a": 46.32}') == {"a": Decimal("46.32")}


def _malformed(answers: dict[str, tuple[int, object]]) -> plaid.PlaidError:
    """The PlaidError fetch_bundle raises with the standard Item but these
    answers."""
    f = fake.FakePlaid().standard()
    for endpoint, (status, body) in answers.items():
        f.answer(endpoint, body, status=status)
    with (
        httpx.Client(transport=f.transport()) as client,
        pytest.raises(plaid.PlaidError) as exc,
    ):
        plaid_provider.fetch_bundle(
            KEYS, "tok", fetched_at=datetime(2026, 11, 29, tzinfo=UTC), client=client
        )
    return exc.value


def _holding_value(value: str) -> str:
    """The holdings answer as text with the IRA's first holding worth
    ``value`` (written verbatim: no Decimal can carry 1e400 into dumps)."""
    text = fake.dumps(fake.holdings_body())
    marker = '"institution_value": 320.75'
    assert marker in text
    return text.replace(marker, f'"institution_value": {value}', 1)


class TestMalformedAnswers:
    """An answer Purser cannot read is refused where it arrives, as a
    ``PlaidError`` (#961), so the sync takes its worded error path instead of
    crashing outside it."""

    @pytest.mark.parametrize(
        ("answers", "code"),
        [
            # A 200 that is no JSON (a proxy's HTML page) or no JSON object.
            ({"/item/get": (200, "<html><body>Bad gateway</body></html>")}, None),
            ({"/item/get": (200, "[1, 2]")}, None),
            ({"/investments/holdings/get": (200, "<html></html>")}, None),
            # An error code that is no string, at the top or in the Item.
            ({"/item/get": (400, {"error_type": "ITEM_ERROR", "error_code": ["X"]})}, None),
            (
                {
                    "/item/get": (
                        200,
                        {"item": {"item_id": "i", "error": {"error_code": ["ITEM_LOCKED"]}}},
                    )
                },
                "ITEM_ERROR_CODE_NOT_A_STRING",
            ),
            ({"/item/get": (200, {"item": "not an object"})}, "ITEM_NOT_AN_OBJECT"),
            ({"/item/get": (200, {"item": {"error": 7}})}, "ITEM_ERROR_NOT_AN_OBJECT"),
            # Numbers no column holds.
            ({"/investments/holdings/get": (200, _holding_value("1e400"))}, "NUMBER_OUT_OF_RANGE"),
            (
                {"/investments/holdings/get": (200, _holding_value("1" * 21))},
                "NUMBER_OUT_OF_RANGE",
            ),
        ],
    )
    def test_is_an_invalid_response(self, answers: dict, code: str | None) -> None:
        exc = _malformed(answers)
        assert exc.error_type == plaid.INVALID_RESPONSE
        assert exc.error_code == code
        assert not exc.rate_limited and not exc.keys_rejected

    def test_numbers_inside_the_columns_pass(self) -> None:
        f = fake.FakePlaid().standard()
        f.answer("/investments/holdings/get", _holding_value("9999999999999.9999"))
        with httpx.Client(transport=f.transport()) as client:
            bundle = plaid_provider.fetch_bundle(
                KEYS, "tok", fetched_at=datetime(2026, 11, 29, tzinfo=UTC), client=client
            )
        assert len(bundle["calls"]) == 2

    def test_an_unreadable_account_list_leaves_the_known_accounts_standing(self) -> None:
        f = fake.FakePlaid().standard()
        f.answer(
            "/investments/holdings/get",
            fake.error_body("ITEM_ERROR", "PRODUCT_NOT_READY"),
            status=400,
        )
        f.answer("/accounts/get", "<html></html>")
        known = [{"account_id": "acct-ira", "name": "Example IRA", "type": "investment"}]
        with httpx.Client(transport=f.transport()) as client:
            bundle = plaid_provider.fetch_bundle(
                KEYS,
                "tok",
                fetched_at=datetime(2026, 11, 29, tzinfo=UTC),
                known=known,
                client=client,
            )
        endpoints = [c["endpoint"] for c in bundle["calls"]]
        assert endpoints == ["/item/get", "/investments/holdings/get", "purser/known_accounts"]
        assert [a["id"] for a in plaid_provider.account_set(bundle)["accounts"]] == ["acct-ira"]

    def test_keys_a_header_cannot_carry_are_refused_before_any_call(self) -> None:
        f = fake.FakePlaid().standard()
        odd = plaid.Keys(environment="sandbox", client_id=fake.CLIENT_ID, secret="s\u00e9cret")
        with (
            httpx.Client(transport=f.transport()) as client,
            pytest.raises(plaid.PlaidError) as exc,
        ):
            plaid.request(odd, "/item/get", {"access_token": "tok"}, client=client)
        assert exc.value.error_code == plaid.KEYS_NOT_SENDABLE
        assert "s\u00e9cret" not in str(exc.value)
        assert f.calls == []

    def test_an_archived_error_code_that_is_no_string_reads_as_no_code(self) -> None:
        """An archive written before the check is still readable."""
        assert plaid_provider.issue_for(["ITEM_LOCKED"])[0] == "gen.unavailable"
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, {"item": {"item_id": "i", "error": {"error_code": ["X"]}}}),
            )
        )
        assert [e["code"] for e in out["errlist"]] == ["gen.unavailable"]


class TestMasks:
    """A mask never becomes part of an account's name, whatever its shape
    (#961): two digits, letters, empty, very long, or two accounts that share
    a name. Only the ``x-mask`` key carries it."""

    def test_no_mask_reaches_a_name(self) -> None:
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()),
                ("/investments/holdings/get", 200, fake.awkward_holdings_body()),
            )
        )
        accounts = by_id(out)
        for account_id, name, mask in fake.AWKWARD_ACCOUNTS:
            account = accounts[account_id]
            assert account["name"] == name
            if mask:
                assert account[plaid_provider.MASK] == mask
            else:
                assert plaid_provider.MASK not in account
        names = [a["name"] for a in out["accounts"]]
        assert not any("(" in n for n in names), names
        # The two "Canary Brokerage" accounts differ only by their masks.
        same = [a for a in out["accounts"] if a["name"] == "Canary Brokerage"]
        assert {a[plaid_provider.MASK] for a in same} == {"9Z", "K7"}

    def test_a_mask_that_is_no_string_is_left_out(self) -> None:
        body = fake.holdings_body()
        body["accounts"][0]["mask"] = 1234
        body["accounts"][1]["mask"] = "   "
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()),
                ("/investments/holdings/get", 200, body),
            )
        )
        accounts = by_id(out)
        assert accounts["acct-ira"]["name"] == "Example IRA"
        assert plaid_provider.MASK not in accounts["acct-ira"]
        assert plaid_provider.MASK not in accounts["acct-401k"]


class TestWithoutHoldings:
    """When the holdings do not come (review of #882), the accounts still do,
    marked as listed without their holdings, and the bodies are scrubbed."""

    def test_accounts_from_accounts_get_are_listed_without_holdings(self) -> None:
        known = [
            {
                "account_id": "acct-ira",
                "name": "Example IRA",
                "mask": "1111",
                "type": "investment",
                "subtype": "ira",
                "currency": "USD",
                "balance_date": "2026-11-20T00:00:00+00:00",
            },
        ]
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body()),
                (
                    "/investments/holdings/get",
                    400,
                    fake.error_body("ITEM_ERROR", "PRODUCT_NOT_READY"),
                ),
                ("/accounts/get", 200, {"accounts": fake.holdings_body()["accounts"]}),
                ("purser/known_accounts", 200, known),
            )
        )
        accounts = by_id(out)
        assert set(accounts) == {"acct-ira", "acct-401k"}
        ira = accounts["acct-ira"]
        assert ira[plaid_provider.HOLDINGS_MISSING] is True and ira["holdings"] == []
        assert plaid_provider.REPORTED_CASH not in ira
        # Aged from the last time holdings came, not from this fetch.
        assert datetime.fromtimestamp(ira["balance-date"], UTC).date().isoformat() == "2026-11-20"
        assert out["connections"][0][plaid_provider.OTHER_ACCOUNTS] == 1
        assert [e["code"] for e in out["errlist"]] == ["gen.not_ready"]

    def test_known_accounts_stand_in_with_no_balance(self) -> None:
        known = [
            {
                "account_id": "acct-ira",
                "name": "Example IRA",
                "mask": "1111",
                "type": "investment",
                "subtype": "ira",
                "currency": "USD",
                "balance_date": "2026-11-20T00:00:00+00:00",
            },
            {
                "account_id": "acct-checking",
                "name": "Example Checking",
                "mask": "0000",
                "type": "depository",
                "subtype": "checking",
                "currency": "USD",
                "balance_date": "2026-11-20T00:00:00+00:00",
            },
        ]
        out = plaid_provider.account_set(
            fake.bundle(
                ("/item/get", 200, fake.item_body(error_code="ITEM_LOGIN_REQUIRED")),
                ("purser/known_accounts", 200, known),
            )
        )
        (ira,) = out["accounts"]
        assert ira["name"] == "Example IRA" and ira["balance"] is None
        assert ira[plaid_provider.MASK] == "1111"
        assert ira[plaid_provider.HOLDINGS_MISSING] is True
        assert out["connections"][0][plaid_provider.OTHER_ACCOUNTS] == 1

    def test_bodies_are_scrubbed_of_every_secret(self) -> None:
        f = fake.FakePlaid().standard()
        echo = fake.error_body("ITEM_ERROR", "PRODUCT_NOT_READY")
        echo["error_message"] = f"echo {fake.ACCESS_TOKEN_MARK} {fake.CLIENT_ID} {fake.SECRET}"
        f.answer("/investments/holdings/get", echo, status=400)
        f.answer("/accounts/get", echo, status=400)
        with httpx.Client(transport=f.transport()) as client:
            bundle = plaid_provider.fetch_bundle(
                KEYS,
                fake.ACCESS_TOKEN_MARK,
                fetched_at=datetime(2026, 11, 29, tzinfo=UTC),
                known=[{"account_id": "acct-ira", "name": "Example IRA"}],
                client=client,
            )
        archived = json.dumps(bundle)
        for value in (fake.ACCESS_TOKEN_MARK, fake.CLIENT_ID, fake.SECRET):
            assert value not in archived
        assert plaid_provider.REDACTED in archived
        assert [c["endpoint"] for c in bundle["calls"]] == [
            "/item/get",
            "/investments/holdings/get",
            "/accounts/get",
            "purser/known_accounts",
        ]
        assert bundle["calls"][-1]["source"] == "purser"
