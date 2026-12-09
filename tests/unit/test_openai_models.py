"""The bot keeps working when OpenAI models change under it.

The fake API below answers the way the live one did in December 2026 (see
llm/openai_chat.py): new models reject temperature and max_tokens, spend a small
token budget on reasoning, list the reasoning efforts they accept, and a model
that was shut down answers 404 model_not_found.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest

from adapters.base import RawProduct
from llm.compare import compare_models
from llm.openai_chat import (
    DEFAULT_FAST_MODEL,
    DEFAULT_MODEL,
    LOWEST_EFFORTS,
    ChatCaller,
    is_reasoning_model,
    retirement_date,
)
from llm.openai_provider import OpenAIProvider

_URL = "https://api.openai.com/v1/chat/completions"


def _error(cls: type, status: int, message: str, *, param: str | None = None, code: str | None = None):
    response = httpx.Response(status, request=httpx.Request("POST", _URL))
    body = {"message": message, "param": param, "code": code, "type": "invalid_request_error"}
    return cls(f"Error code: {status} - {message}", response=response, body=body)


def _bad_request(message: str, *, param: str | None = None, code: str | None = None):
    return _error(openai.BadRequestError, 400, message, param=param, code=code)


class FakeOpenAI:
    """Stands in for openai.OpenAI; every request is recorded with its outcome."""

    def __init__(self, *, gone: set[str] = frozenset(), quota: bool = False, key_rejected: bool = False,
                 answer: Any = None) -> None:
        self.gone = set(gone)
        self.quota = quota
        self.key_rejected = key_rejected
        self.answer = answer or (lambda kwargs: "Льняное платье")
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def __call__(self, **_: Any) -> "FakeOpenAI":  # used as the client factory
        return self

    def rejected(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["outcome"] != "ok"]

    def _create(self, **kwargs: Any) -> Any:
        record = {"kwargs": dict(kwargs), "outcome": "ok"}
        self.requests.append(record)
        try:
            return self._answer(kwargs)
        except Exception as exc:
            record["outcome"] = type(exc).__name__
            raise

    def _answer(self, kwargs: dict[str, Any]) -> Any:
        model = kwargs["model"]
        if self.key_rejected:
            raise _error(openai.AuthenticationError, 401, "Incorrect API key provided", code="invalid_api_key")
        if self.quota:
            raise _error(openai.RateLimitError, 429, "You exceeded your current quota", code="insufficient_quota")
        if model in self.gone:
            raise _error(
                openai.NotFoundError,
                404,
                f"The model `{model}` has been deprecated, learn more here: https://platform.openai.com/docs/deprecations",
                code="model_not_found",
            )

        reasoning = is_reasoning_model(model)
        if reasoning:
            if "temperature" in kwargs and kwargs["temperature"] != 1:
                raise _bad_request(
                    f"Unsupported value: 'temperature' does not support {kwargs['temperature']} with this model. "
                    "Only the default (1) value is supported.",
                    param="temperature",
                    code="unsupported_value",
                )
            if "max_tokens" in kwargs:
                raise _bad_request(
                    "Unsupported parameter: 'max_tokens' is not supported with this model. "
                    "Use 'max_completion_tokens' instead.",
                    param="max_tokens",
                    code="unsupported_parameter",
                )
            supported = ("low", "medium", "high", "xhigh") if "sol" in model else ("none", "low", "medium", "high", "xhigh")
            effort = kwargs.get("reasoning_effort")
            if effort is not None and effort not in supported:
                listed = ", ".join(f"'{v}'" for v in supported[:-1]) + f", and '{supported[-1]}'"
                raise _bad_request(
                    f"Unsupported value: 'reasoning_effort' does not support '{effort}' with this model. "
                    f"Supported values are: {listed}.",
                    param="reasoning_effort",
                    code="unsupported_value",
                )
            budget = kwargs.get("max_completion_tokens")
            thinking = 0 if effort == "none" else 60
            if budget is not None and budget <= thinking:
                return _response("", "length", reasoning_tokens=budget)
        else:
            if "reasoning_effort" in kwargs:
                raise _bad_request("Unrecognized request argument supplied: reasoning_effort")
        return _response(self.answer(kwargs), "stop")


def _response(text: str, finish: str, reasoning_tokens: int = 0) -> Any:
    usage = SimpleNamespace(
        prompt_tokens=20,
        completion_tokens=len(text) + reasoning_tokens,
        completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning_tokens),
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)],
        usage=usage,
    )


@pytest.fixture(autouse=True)
def _fresh_model_memory():
    ChatCaller.forget_everything()
    yield
    ChatCaller.forget_everything()


def _product(external_id: str, title: str) -> RawProduct:
    return RawProduct(external_id, "zara", title, Decimal("49.95"), "EUR", "", f"https://zara.com/{external_id}", True)


def _selection_answer(kwargs: dict[str, Any]) -> str:
    if kwargs.get("response_format"):
        return '{"selected_products": [{"external_id": "z1", "title": "Льняное платье", "description": ""}]}'
    return "Льняное платье"


def test_new_models_get_requests_they_accept_and_learn_it_once() -> None:
    fake = FakeOpenAI()
    provider = OpenAIProvider(api_key="sk-test", model="gpt-6.2-sol", fast_model="gpt-6-luna", client_factory=fake)

    assert provider.translate_title("VESTIDO MIDI LINO") == "Льняное платье"
    ok = [r for r in fake.requests if r["outcome"] == "ok"]
    assert ok and "temperature" not in ok[-1]["kwargs"] and "max_tokens" not in ok[-1]["kwargs"]
    # 40 tokens for the name itself plus room to think: never the budget that came back empty.
    assert ok[-1]["kwargs"]["max_completion_tokens"] > 40

    before = len(fake.requests)
    assert provider.translate_title("BLAZER CRUZADO") == "Льняное платье"
    assert len(fake.requests) == before + 1, "a second call must not repeat rejected requests"
    assert not fake.rejected()


def test_selection_model_gets_its_lowest_supported_effort() -> None:
    fake = FakeOpenAI(answer=_selection_answer)
    provider = OpenAIProvider(
        api_key="sk-test", model="gpt-6.2-sol", fast_model="gpt-6-luna", reasoning_effort="none", client_factory=fake
    )
    picked = provider.select_products([_product("z1", "VESTIDO MIDI LINO")], "prompt", 1)

    assert [p.external_id for p in picked] == ["z1"]
    final = [r for r in fake.requests if r["outcome"] == "ok"][-1]["kwargs"]
    assert final["model"] == "gpt-6.2-sol"
    assert final["reasoning_effort"] == "low"
    assert final["response_format"] == {"type": "json_object"}
    assert "temperature" not in final


def test_old_models_keep_their_classic_parameters() -> None:
    fake = FakeOpenAI()
    provider = OpenAIProvider(api_key="sk-test", model="gpt-4.1", fast_model="gpt-4.1", client_factory=fake)

    assert provider.translate_title("VESTIDO MIDI LINO") == "Льняное платье"
    kwargs = fake.requests[0]["kwargs"]
    assert fake.requests[0]["outcome"] == "ok"
    assert kwargs["temperature"] == 0.2 and kwargs["max_tokens"] == 40
    assert "reasoning_effort" not in kwargs


def test_unknown_model_is_taught_by_its_errors() -> None:
    """A model the name check does not know still ends up with parameters it takes."""
    fake = FakeOpenAI()
    caller = ChatCaller("sk-test", client_factory=fake)
    original = fake._answer

    def strict(kwargs: dict[str, Any]) -> Any:
        if "max_tokens" in kwargs:
            raise _bad_request("Unsupported parameter: 'max_tokens' is not supported with this model.", param="max_tokens")
        if "temperature" in kwargs:
            raise _bad_request("Unsupported value: 'temperature'", param="temperature")
        return original(kwargs)

    fake._answer = strict
    reply = caller.complete(["future-model"], [{"role": "user", "content": "x"}], temperature=0.5, max_output_tokens=30)
    assert reply.text == "Льняное платье"
    final = fake.requests[-1]["kwargs"]
    assert "temperature" not in final and final["max_completion_tokens"] == 30


def test_answer_cut_off_by_reasoning_is_asked_again_with_room() -> None:
    fake = FakeOpenAI()
    caller = ChatCaller("sk-test", client_factory=fake)
    original = fake._answer
    calls = {"n": 0}

    def thinks_too_long(kwargs: dict[str, Any]) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            return _response("", "length", reasoning_tokens=kwargs.get("max_completion_tokens", 0))
        return original(kwargs)

    fake._answer = thinks_too_long
    reply = caller.complete(["gpt-6-luna"], [{"role": "user", "content": "x"}], max_output_tokens=30, efforts=("low",))
    assert reply.text == "Льняное платье"
    first, second = (r["kwargs"]["max_completion_tokens"] for r in fake.requests)
    assert second == first * 4


def test_shut_down_model_hands_over_and_admins_hear_once() -> None:
    alerts: list[str] = []
    fake = FakeOpenAI(gone={"gpt-4.1"}, answer=_selection_answer)
    provider = OpenAIProvider(
        api_key="sk-test", model="gpt-4.1", fast_model="gpt-6-luna", client_factory=fake, alert=alerts.append
    )
    products = [_product("z1", "VESTIDO MIDI LINO")]

    assert [p.external_id for p in provider.select_products(products, "prompt", 1)] == ["z1"]
    assert fake.requests[-1]["kwargs"]["model"] == "gpt-6-luna"
    assert len(alerts) == 1
    assert "gpt-4.1" in alerts[0] and "gpt-6-luna" in alerts[0] and "OPENAI_MODEL=gpt-6.2-sol" in alerts[0]

    before = len(fake.requests)
    assert provider.select_products(products, "prompt", 1)
    assert [r["kwargs"]["model"] for r in fake.requests[before:]] == ["gpt-6-luna"], "the gone model is not asked again"
    assert len(alerts) == 1


def test_no_model_left_stops_retries_and_says_what_it_means() -> None:
    alerts: list[str] = []
    fake = FakeOpenAI(gone={"gpt-6.2-sol", "gpt-6-luna"})
    provider = OpenAIProvider(api_key="sk-test", client_factory=fake, alert=alerts.append, max_retries=3)

    assert provider.select_products([_product("z1", "VESTIDO")], "prompt", 1) == []
    assert len(fake.requests) == 2, "each model is tried once, retries cannot help"
    assert any("ни одной из моделей" in text and "без отбора" in text for text in alerts)
    assert provider.translate_title("VESTIDO MIDI LINO") is None


def test_empty_balance_is_reported_once_and_publishing_goes_on() -> None:
    alerts: list[str] = []
    fake = FakeOpenAI(quota=True)
    provider = OpenAIProvider(api_key="sk-test", client_factory=fake, alert=alerts.append, max_retries=2)
    products = [_product("z1", "VESTIDO MIDI LINO")]

    picked = provider.select_products(products, "prompt", 1)
    assert [p.external_id for p in picked] == ["z1"], "the template selection keeps the schedule going"
    assert len(fake.requests) == 1
    provider.select_products(products, "prompt", 1)
    provider.translate_title("VESTIDO MIDI LINO")
    assert len(alerts) == 1 and "закончились деньги" in alerts[0]


def test_rejected_key_is_reported() -> None:
    alerts: list[str] = []
    provider = OpenAIProvider(api_key="sk-test", client_factory=FakeOpenAI(key_rejected=True), alert=alerts.append)

    assert provider.translate_title("VESTIDO MIDI LINO") is None
    assert len(alerts) == 1 and "OPENAI_API_KEY" in alerts[0]


def test_failed_selection_is_reported_to_admins() -> None:
    alerts: list[str] = []
    fake = FakeOpenAI(answer=lambda kwargs: "not json")
    provider = OpenAIProvider(api_key="sk-test", client_factory=fake, alert=alerts.append, max_retries=1)

    assert provider.select_products([_product("z1", "VESTIDO")], "prompt", 1) == []
    assert len(fake.requests) == 2
    assert len(alerts) == 1 and "не смог отобрать" in alerts[0]


def test_mock_key_never_calls_openai() -> None:
    fake = FakeOpenAI()
    provider = OpenAIProvider(api_key="mock-openai-key", client_factory=fake)
    assert provider.select_products([_product("z1", "VESTIDO")], "prompt", 1)
    assert provider.translate_title("VESTIDO MIDI LINO") is None
    assert fake.requests == []


def test_model_names() -> None:
    assert is_reasoning_model("gpt-6.2-sol") and is_reasoning_model("gpt-5-mini") and is_reasoning_model("o3")
    assert not is_reasoning_model("gpt-4.1") and not is_reasoning_model("gpt-4o-mini")
    assert retirement_date("gpt-4.1") == "2027-01-14"
    assert retirement_date("gpt-4.1-2025-04-14") == "2027-01-14"
    assert retirement_date("gpt-4o-mini") == "2027-01-14"
    assert retirement_date("gpt-6.2-sol") is None
    assert LOWEST_EFFORTS[0] == "none"


def test_settings_default_to_the_new_models_and_read_env(monkeypatch, tmp_path) -> None:
    from config.app_config import AppConfig, OpenAISettings

    assert OpenAISettings().model == DEFAULT_MODEL
    assert OpenAISettings().fast_model == DEFAULT_FAST_MODEL

    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENAI_MODEL=gpt-4.1\nOPENAI_FAST_MODEL=gpt-6-luna\nOPENAI_REASONING_EFFORT=medium\n",
        encoding="utf-8",
    )
    # setenv, so the values the .env load puts into os.environ are undone after the test.
    for name in ("OPENAI_MODEL", "OPENAI_FAST_MODEL", "OPENAI_REASONING_EFFORT"):
        monkeypatch.setenv(name, "")
    config = AppConfig.load(config_path=tmp_path / "config.yaml", env_path=env_file)
    assert (config.openai.model, config.openai.fast_model, config.openai.reasoning_effort) == (
        "gpt-4.1",
        "gpt-6-luna",
        "medium",
    )


def test_gpt_alerts_reach_telegram_admins_unless_alerts_are_off(monkeypatch) -> None:
    import main
    from config.app_config import AppConfig

    sent: list[dict[str, Any]] = []

    class FakeHttp:
        def __init__(self, *args: Any, **kwargs: Any) -> None: ...
        def __enter__(self) -> "FakeHttp": return self
        def __exit__(self, *exc: Any) -> None: ...
        def post(self, url: str, json: dict[str, Any]) -> Any:
            sent.append(json)
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr("logging_setup.admin_notifier.httpx.Client", FakeHttp)
    repo = SimpleNamespace(get_active_admin_chats=lambda: [])

    config = AppConfig()
    config.telegram.bot_token = "123:real-token"
    config.telegram.admin_chat_id = None
    config.telegram.admin_user_ids = [111, 222]
    config.alert.channel = "console"
    main.build_gpt_alert(config, repo)("🚨 GPT <недоступен> & всё")
    assert [m["chat_id"] for m in sent] == ["111", "222"]
    assert "parse_mode" not in sent[0], "plain text: an error detail cannot break HTML parsing"

    sent.clear()
    config.alert.channel = "none"
    main.build_gpt_alert(config, repo)("🚨 GPT недоступен")
    assert sent == []


def test_comparison_runs_each_model_alone() -> None:
    fake = FakeOpenAI(gone={"gpt-4.1"}, answer=_selection_answer)
    products = [_product("z1", "VESTIDO MIDI LINO"), _product("z2", "CAMISETA LOGO")]

    report = compare_models("sk-test", ["gpt-4.1", "gpt-6.2-sol"], products, "prompt", client_factory=fake)

    assert "--- gpt-4.1" in report and "ОШИБКА" in report
    assert "Льняное платье  ←  zara · VESTIDO MIDI LINO" in report
    assert "ошибки у gpt-4.1" in report
    # Judged alone: the gone model never handed its work to another one.
    assert {r["kwargs"]["model"] for r in fake.requests} == {"gpt-4.1", "gpt-6.2-sol"}
