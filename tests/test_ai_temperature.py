"""Models that refuse ``temperature: 0`` (#782, DESIGN §11).

Purser asks OpenAI-compatible providers for temperature 0 so the same row
gets the same answer. Some hosted models accept only their default and answer
HTTP 400 naming the parameter: Purser asks once more without it, remembers
the address and model for the process, and never surfaces the provider's
error text. No test reaches the network: the server is an
``httpx.MockTransport`` handler.
"""

import json
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import purser.config
from purser import ai_providers, appsettings
from purser.ai_providers import AiProviderError, Settings

LOCAL_URL = "http://127.0.0.1:11434/v1"
HOSTED_URL = "https://203.0.113.10/v1"  # TEST-NET-3: never routed
# Derived, never pasted (CLAUDE.md: no provider-shaped secret literals).
KEY = "test-" + "temperature-key-" + "0" * 8
PROVIDER_TEXT = "Unsupported value: only the default (1) value is supported"
REFUSES = ("default-only-model",)
HOSTED_FORM = {"provider": "openai", "base_url": HOSTED_URL, "api_key": KEY}


@pytest.fixture(autouse=True)
def fresh_state() -> Iterator[None]:
    ai_providers._NO_TEMPERATURE.clear()
    yield
    ai_providers._NO_TEMPERATURE.clear()
    purser.config.get_settings.cache_clear()
    appsettings.invalidate()


class Server:
    """An OpenAI-compatible chat endpoint. Models in ``refuses`` answer 400
    naming ``temperature`` when it is sent; ``error`` overrides every
    completion with that 400 body. Error bodies echo the Authorization header,
    so the tests prove Purser never repeats a provider's text."""

    def __init__(
        self,
        *,
        refuses: tuple[str, ...] = REFUSES,
        error: Callable[[str | None], Any] | None = None,
        reply: str = '{"category": "expenses.dining", "confidence": 0.9}',
    ) -> None:
        self.refuses = refuses
        self.error = error
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        auth = request.headers.get("authorization")
        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(404, text="not found")
        body = json.loads(request.content)
        if self.error is not None:
            return httpx.Response(400, json=self.error(auth))
        if body["model"] in self.refuses and "temperature" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": f"{PROVIDER_TEXT} ({auth})",
                        "type": "invalid_request_error",
                        "param": "temperature",
                        "code": "unsupported_value",
                    }
                },
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": self.reply}}]}
        )

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    @property
    def sent(self) -> list[dict[str, Any]]:
        return [
            json.loads(r.content) for r in self.requests if r.url.path.endswith("/chat/completions")
        ]


def _settings(provider: str = "openai", model: str = REFUSES[0], **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "ai_provider": provider,
        "ai_base_url": LOCAL_URL if provider == "local" else HOSTED_URL,
        "ai_model": model,
        "ai_api_key": KEY,
    }
    return Settings(**(values | overrides))


def _suggest(settings: Settings, server: Server) -> ai_providers.Suggestion | None:
    return ai_providers.suggest(
        settings,
        payee="Corner Cafe",
        description=None,
        amount=Decimal("-12.50"),
        categories=["expenses.dining"],
        client=server.client(),
    )


@pytest.mark.parametrize("provider", ["openai", "local"])
def test_a_refused_temperature_is_retried_once_without_it(provider: str) -> None:
    server = Server()
    suggestion = _suggest(_settings(provider), server)
    assert suggestion is not None and suggestion.category_path == "expenses.dining"
    first, retry = server.sent
    assert first["temperature"] == 0
    assert "temperature" not in retry
    assert {k: v for k, v in first.items() if k != "temperature"} == retry


@pytest.mark.parametrize("provider", ["openai", "local"])
def test_later_requests_for_the_model_send_no_temperature(provider: str) -> None:
    server = Server()
    settings = _settings(provider)
    _suggest(settings, server)
    for _ in range(3):
        assert _suggest(settings, server) is not None
    assert len(server.sent) == 5  # two for the first row, one per row after
    assert all("temperature" not in body for body in server.sent[1:])
    assert ai_providers.temperature_refused(settings)


def test_models_that_accept_zero_keep_getting_it() -> None:
    server = Server()
    _suggest(_settings(model=REFUSES[0]), server)
    _suggest(_settings(model="accepts-zero"), server)
    _suggest(_settings(model=REFUSES[0], ai_base_url="https://198.51.100.7/v1"), server)
    # The other model at the same address, and the same model at another
    # address, are asked with temperature 0 first.
    assert (server.sent[2]["model"], server.sent[2]["temperature"]) == ("accepts-zero", 0)
    assert (server.sent[3]["model"], server.sent[3]["temperature"]) == (REFUSES[0], 0)
    assert len(server.sent) == 5
    assert not ai_providers.temperature_refused(_settings(model="accepts-zero"))


@pytest.mark.parametrize(
    "error",
    [
        lambda auth: {"error": {"message": f"bad model ({auth})", "param": "model"}},
        lambda auth: {"error": {"message": f"bad request ({auth})", "code": "unsupported_value"}},
        lambda auth: {"error": f"temperature refused ({auth})"},
        lambda auth: [f"temperature ({auth})"],
    ],
    ids=["another-param", "no-param", "string-error", "not-an-object"],
)
def test_any_other_400_raises_without_a_retry(error: Callable[[str | None], Any]) -> None:
    server = Server(error=error)
    with pytest.raises(AiProviderError) as exc:
        _suggest(_settings(), server)
    assert exc.value.status == 400
    assert str(exc.value) == "provider returned HTTP 400"
    assert len(server.sent) == 1 and server.sent[0]["temperature"] == 0
    assert not ai_providers.temperature_refused(_settings())


def test_a_400_body_that_is_not_json_raises_without_a_retry() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, text=f"temperature not supported {KEY}")

    with pytest.raises(AiProviderError) as exc:
        ai_providers.suggest(
            _settings(),
            payee="x",
            description=None,
            amount=Decimal("-1.00"),
            categories=["expenses.dining"],
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
    assert str(exc.value) == "provider returned HTTP 400"
    assert len(calls) == 1


def test_a_retry_that_also_fails_raises_its_status_only() -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(400, json={"error": {"param": "temperature"}})
        return httpx.Response(503, json={"error": {"message": f"overloaded {KEY}"}})

    with pytest.raises(AiProviderError) as exc:
        ai_providers.suggest(
            _settings(),
            payee="x",
            description=None,
            amount=Decimal("-1.00"),
            categories=["expenses.dining"],
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
    assert (exc.value.status, str(exc.value)) == (503, "provider returned HTTP 503")
    assert len(calls) == 2 and "temperature" not in calls[1]


class TestConnectionTest:
    def test_a_model_that_refuses_zero_connects_and_says_so(self) -> None:
        server = Server(reply='{"ok": true}')
        report = ai_providers.check_connection(_settings(), client=server.client())
        assert report.ok and report.answered
        assert "refuses temperature 0" in report.message
        dumped = json.dumps(report.__dict__)
        assert KEY not in dumped and PROVIDER_TEXT not in dumped

    def test_a_model_that_accepts_zero_has_no_note(self) -> None:
        server = Server(reply='{"ok": true}')
        report = ai_providers.check_connection(
            _settings(model="accepts-zero"), client=server.client()
        )
        assert report.ok
        assert "temperature" not in report.message

    def test_a_400_for_another_reason_still_fails(self) -> None:
        server = Server(error=lambda auth: {"error": {"message": f"no ({auth})", "param": "model"}})
        report = ai_providers.check_connection(_settings(), client=server.client())
        assert not report.ok and report.answered is False
        assert report.message == "The model did not answer (HTTP 400)."
        assert KEY not in json.dumps(report.__dict__)


def _patch_http(monkeypatch: pytest.MonkeyPatch, handler: Server) -> None:
    """Route every httpx.Client Purser opens to ``handler``."""
    real_client = httpx.Client

    def patched(*args: object, **kwargs: object) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "Client", patched)


class TestCheckEndpoint:
    def test_succeeds_for_a_model_that_refuses_zero(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = Server(reply='{"ok": true}')
        _patch_http(monkeypatch, server)
        resp = admin_client.post("/config/ai/test", json=HOSTED_FORM | {"model": REFUSES[0]})
        assert resp.json()["ok"] is True
        assert "refuses temperature 0" in resp.json()["message"]
        assert KEY not in resp.text and PROVIDER_TEXT not in resp.text

    def test_a_400_for_another_reason_reports_a_failure(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_http(
            monkeypatch,
            Server(error=lambda auth: {"error": {"message": f"no ({auth})", "param": "model"}}),
        )
        resp = admin_client.post("/config/ai/test", json=HOSTED_FORM | {"model": "accepts-zero"})
        assert resp.json()["ok"] is False
        assert resp.json()["message"] == "The model did not answer (HTTP 400)."
        assert KEY not in resp.text
