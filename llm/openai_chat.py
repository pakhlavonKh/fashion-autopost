"""Chat Completions calls that keep working across OpenAI model generations.

Checked against the live API in December 2026:

- gpt-4.1 accepts any temperature and max_tokens, and rejects reasoning_effort
  ("Unrecognized request argument supplied: reasoning_effort").
- gpt-6-luna and gpt-6.2-sol reject any temperature but 1 (400, param
  "temperature") and max_tokens (400, "Use 'max_completion_tokens' instead").
  max_completion_tokens counts their reasoning too: gpt-6-luna given 30 tokens
  spent them all thinking and answered with an empty string.
- reasoning_effort values differ per model: gpt-6-luna takes none/low/...,
  gpt-6.2-sol only low and up. The 400 error lists the supported values.
- A model OpenAI has shut down answers 404 model_not_found ("has been
  deprecated"). gpt-4.1 and gpt-4o are shut down on 2027-01-14.

So a request starts from what the model's name suggests, and every 400 that
names a parameter adjusts the request and is remembered for that model. A model
that is gone hands over to the next one in the list instead of stopping the bot.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import logging
import re
import threading
import time
from typing import Any

from openai import APIStatusError, OpenAI

logger = logging.getLogger(__name__)

# The SDK waits up to 10 minutes for an answer, and retries. The admin bot asks the model
# for a product's Russian title while the admin waits for a reply, so a hung request
# must give up in time.
OPENAI_TIMEOUT_SECONDS = 60.0

# Models used when none is configured: the stronger one picks the products, the fast
# one translates titles and colours while the admin waits.
DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_FAST_MODEL = "gpt-6-luna"
# OpenAI's named replacement for gpt-4.1 and gpt-4o: the last resort when every
# configured model is gone.
REPLACEMENT_MODEL = "gpt-6-luna"

# Shutdown dates OpenAI announced for models this service ran on (deprecation
# notice of 2026-10-14). Matched by prefix, so dated snapshots are covered too.
RETIRING_MODELS = {
    "gpt-4.1": "2027-01-14",
    "gpt-4o": "2027-01-14",
}

# Room for the model's reasoning on top of the answer itself.
REASONING_HEADROOM_TOKENS = 2000
# Effort the fast calls ask for, cheapest first; the model's own list decides.
LOWEST_EFFORTS = ("none", "minimal", "low")
_MAX_ADJUSTMENTS = 6

_SUPPORTED_VALUES = re.compile(r"Supported values are:\s*(.+?)(?:\.\s*$|$)", re.IGNORECASE)
_QUOTED = re.compile(r"'([^']+)'")
_MODEL_NAME = re.compile(r"^(?:o(\d+)|gpt-(\d+))", re.IGNORECASE)


class LLMUnavailable(Exception):
    """No configured model can answer at all: retrying the same request is pointless."""

    kind = "unavailable"


class ModelGone(LLMUnavailable):
    """OpenAI no longer serves this model (shut down, renamed, or no access)."""

    kind = "model_gone"

    def __init__(self, model: str, detail: str) -> None:
        super().__init__(f"model {model} is not available: {detail}")
        self.model = model
        self.detail = detail


class QuotaExhausted(LLMUnavailable):
    """The OpenAI account has no credit left."""

    kind = "quota"


class KeyRejected(LLMUnavailable):
    """OpenAI rejected the API key."""

    kind = "key"


@dataclass
class ChatReply:
    text: str
    model: str
    finish_reason: str | None = None
    usage: Any = None
    seconds: float = 0.0


@dataclass
class _ModelQuirks:
    """What one model accepts, starting from a guess and corrected by its 400 errors."""

    temperature: bool
    token_param: str
    effort: bool
    efforts: tuple[str, ...] | None = None
    json_mode: bool = True
    notes: list[str] = field(default_factory=list)


def is_reasoning_model(model: str) -> bool:
    """gpt-5 and later, and the o-series, take the reasoning-model parameters."""
    match = _MODEL_NAME.match((model or "").strip())
    if not match:
        return False
    if match.group(1) is not None:
        return True
    return int(match.group(2)) >= 5


def retirement_date(model: str) -> str | None:
    """The announced shutdown date of a model this service used, if it has one."""
    name = (model or "").strip().lower()
    for prefix, date in RETIRING_MODELS.items():
        if name == prefix or name.startswith(prefix + "-"):
            return date
    return None


def _initial_quirks(model: str) -> _ModelQuirks:
    if is_reasoning_model(model):
        return _ModelQuirks(temperature=False, token_param="max_completion_tokens", effort=True)
    return _ModelQuirks(temperature=True, token_param="max_tokens", effort=False)


def _error_message(exc: APIStatusError) -> str:
    body = exc.body if isinstance(exc.body, dict) else {}
    message = body.get("message") if isinstance(body, dict) else None
    return str(message or exc)


def _supported_values(message: str) -> tuple[str, ...]:
    found = _SUPPORTED_VALUES.search(message)
    if not found:
        return ()
    return tuple(value.strip() for value in _QUOTED.findall(found.group(1)) if value.strip())


class ChatCaller:
    """One place that sends chat requests and absorbs per-model differences.

    What a model turned out to accept is shared by every caller in the process,
    so each lesson costs one rejected request (not billed) once.
    """

    _quirks: dict[str, _ModelQuirks] = {}
    _gone: dict[str, str] = {}
    _lock = threading.Lock()

    def __init__(
        self,
        api_key: str,
        *,
        timeout_seconds: float = OPENAI_TIMEOUT_SECONDS,
        client_factory: Callable[..., Any] | None = None,
        on_model_gone: Callable[[str, str, str | None], None] | None = None,
    ) -> None:
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self._client_factory = client_factory or OpenAI
        self._client: Any = None
        self.on_model_gone = on_model_gone

    @classmethod
    def forget_everything(cls) -> None:
        """Drop what was learned about models (tests, and the comparison tool)."""
        with cls._lock:
            cls._quirks.clear()
            cls._gone.clear()

    @classmethod
    def gone_models(cls) -> dict[str, str]:
        with cls._lock:
            return dict(cls._gone)

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = self._client_factory(api_key=self.api_key, timeout=self.timeout_seconds)
        return self._client

    def complete(
        self,
        models: Sequence[str],
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        efforts: Sequence[str] = LOWEST_EFFORTS,
        json_mode: bool = False,
    ) -> ChatReply:
        """Answer from the first model in `models` that OpenAI still serves.

        `efforts` is the reasoning effort wanted, in order of preference; a model
        that supports none of them gets its lowest supported effort.
        Raises LLMUnavailable when no model can answer, or the SDK's error for a
        request problem that no adjustment fixes.
        """
        order = _unique([m.strip() for m in models if m and m.strip()])
        if not order:
            raise LLMUnavailable("no OpenAI model is configured")

        gone = self.gone_models()
        alive = [m for m in order if m not in gone]
        # Every model already failed once: try them again rather than give up for good,
        # in case access came back.
        candidates = alive or order

        last_gone: ModelGone | None = None
        for index, model in enumerate(candidates):
            try:
                return self._complete_on(
                    model,
                    messages,
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                    efforts=tuple(efforts),
                    json_mode=json_mode,
                )
            except ModelGone as exc:
                last_gone = exc
                next_model = candidates[index + 1] if index + 1 < len(candidates) else None
                first_time = False
                with self._lock:
                    if model not in self._gone:
                        self._gone[model] = exc.detail
                        first_time = True
                if first_time:
                    logger.error(
                        "OpenAI model %s is not available (%s); %s",
                        model,
                        exc.detail,
                        f"switching to {next_model}" if next_model else "no other model is left",
                    )
                    if self.on_model_gone is not None:
                        try:
                            self.on_model_gone(model, exc.detail, next_model)
                        except Exception:
                            logger.exception("Could not report that model %s is gone", model)
        assert last_gone is not None
        raise last_gone

    def _complete_on(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None,
        max_output_tokens: int | None,
        efforts: tuple[str, ...],
        json_mode: bool,
    ) -> ChatReply:
        with self._lock:
            quirks = self._quirks.get(model) or _initial_quirks(model)
            self._quirks[model] = quirks

        budget_boosted = False
        for _ in range(_MAX_ADJUSTMENTS):
            kwargs = self._request(model, messages, quirks, temperature, max_output_tokens, efforts, json_mode)
            if budget_boosted:
                kwargs[quirks.token_param] = kwargs.get(quirks.token_param, 0) * 4
            started = time.monotonic()
            try:
                response = self._get_client().chat.completions.create(**kwargs)
            except APIStatusError as exc:
                self._raise_if_unavailable(model, exc)
                if exc.status_code == 400 and self._adjust(model, quirks, exc):
                    continue
                raise

            choice = response.choices[0]
            text = (choice.message.content or "").strip()
            reply = ChatReply(
                text=text,
                model=model,
                finish_reason=getattr(choice, "finish_reason", None),
                usage=getattr(response, "usage", None),
                seconds=time.monotonic() - started,
            )
            # A reasoning model can spend the whole budget thinking and say nothing.
            if (
                not text
                and reply.finish_reason == "length"
                and quirks.token_param in kwargs
                and not budget_boosted
            ):
                logger.info("Model %s ran out of tokens before answering; retrying with a larger budget", model)
                budget_boosted = True
                continue
            return reply

        raise LLMUnavailable(f"model {model} kept rejecting the request after {_MAX_ADJUSTMENTS} adjustments")

    @staticmethod
    def _request(
        model: str,
        messages: list[dict[str, Any]],
        quirks: _ModelQuirks,
        temperature: float | None,
        max_output_tokens: int | None,
        efforts: tuple[str, ...],
        json_mode: bool,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"model": model, "messages": messages}
        if temperature is not None and quirks.temperature:
            kwargs["temperature"] = temperature
        if max_output_tokens is not None:
            budget = max_output_tokens
            if quirks.token_param == "max_completion_tokens" and is_reasoning_model(model):
                budget += REASONING_HEADROOM_TOKENS
            kwargs[quirks.token_param] = budget
        if quirks.effort:
            effort = _pick_effort(efforts, quirks.efforts)
            if effort:
                kwargs["reasoning_effort"] = effort
        if json_mode and quirks.json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        return kwargs

    def _raise_if_unavailable(self, model: str, exc: APIStatusError) -> None:
        code = str(getattr(exc, "code", "") or "")
        message = _error_message(exc)
        lowered = message.lower()
        if exc.status_code == 404 or code == "model_not_found":
            raise ModelGone(model, message) from exc
        if code in ("insufficient_quota", "billing_hard_limit_reached") or "insufficient_quota" in lowered:
            raise QuotaExhausted(message) from exc
        if exc.status_code == 401 or code == "invalid_api_key":
            raise KeyRejected(message) from exc

    def _adjust(self, model: str, quirks: _ModelQuirks, exc: APIStatusError) -> bool:
        """Change the request after a 400 that names a parameter. False when nothing fits."""
        param = str(getattr(exc, "param", "") or "")
        message = _error_message(exc)
        lowered = message.lower()

        def learned(note: str) -> bool:
            quirks.notes.append(note)
            logger.info("OpenAI model %s: %s", model, note)
            return True

        if param == "temperature" or "'temperature'" in lowered:
            if quirks.temperature:
                quirks.temperature = False
                return learned("takes only the default temperature")
        if param == "max_tokens" or "'max_tokens'" in lowered:
            if quirks.token_param != "max_completion_tokens":
                quirks.token_param = "max_completion_tokens"
                return learned("takes max_completion_tokens instead of max_tokens")
        if param == "max_completion_tokens" or "'max_completion_tokens'" in lowered:
            if quirks.token_param != "max_tokens":
                quirks.token_param = "max_tokens"
                return learned("takes max_tokens instead of max_completion_tokens")
        if param == "reasoning_effort" or "reasoning_effort" in lowered:
            supported = _supported_values(message)
            if supported and quirks.efforts != supported:
                quirks.efforts = supported
                return learned(f"takes reasoning_effort {', '.join(supported)}")
            if quirks.effort:
                quirks.effort = False
                return learned("takes no reasoning_effort")
        if param == "response_format" or "response_format" in lowered:
            if quirks.json_mode:
                quirks.json_mode = False
                return learned("takes no JSON response format")
        return False


def _pick_effort(wanted: tuple[str, ...], supported: tuple[str, ...] | None) -> str | None:
    if not wanted:
        return None
    if supported is None:
        return wanted[0]
    for effort in wanted:
        if effort in supported:
            return effort
    # None of the wanted efforts exists: the model's cheapest one.
    return supported[0] if supported else None


def _unique(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
