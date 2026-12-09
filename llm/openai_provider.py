"""OpenAI implementation of the LLMProvider interface.

Per SDD §3.3 and SRS FR-2.
Enforces strict JSON schema parsing, hot prompt file reloading, and retry logic.
"""

from collections.abc import Callable
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any
from pydantic import BaseModel, Field
from openai import OpenAIError

from adapters.base import RawProduct
from llm.base import HighlightSelectionResult, LLMProvider, PromptLoader, SelectionResult
from llm.openai_chat import (
    DEFAULT_FAST_MODEL,
    DEFAULT_MODEL,
    LOWEST_EFFORTS,
    OPENAI_TIMEOUT_SECONDS,
    REPLACEMENT_MODEL,
    ChatCaller,
    ChatReply,
    KeyRejected,
    LLMUnavailable,
    ModelGone,
    QuotaExhausted,
    retirement_date,
)

logger = logging.getLogger(__name__)

__all__ = ["FilePromptLoader", "OpenAIProvider", "OPENAI_TIMEOUT_SECONDS"]

# The same trouble is reported to the admins at most this often.
ALERT_REPEAT_SECONDS = 6 * 3600


class FilePromptLoader:
    """Loads prompt from disk fresh on each execution (SRS FR-2.3)."""

    def __init__(self, prompt_path: str | Path) -> None:
        self.prompt_path = Path(prompt_path)

    def load_prompt(self) -> str:
        if not self.prompt_path.exists():
            logger.warning("Prompt file not found at %s, using fallback.", self.prompt_path)
            return (
                "Select the best fashion items for a high-end Telegram and Instagram audience. "
                "Write an elegant 1-2 sentence marketing description for each."
            )
        try:
            return self.prompt_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.error("Error reading prompt file %s: %s", self.prompt_path, exc)
            return "Curate stylish fashion items and write short elegant descriptions."


class _SelectedItemSchema(BaseModel):
    external_id: str = Field(description="The unique external_id of the selected product")
    title: str | None = Field(default=None, description="Refined, accurate product title translated into Russian")
    description: str = Field(description="Captivating marketing description in Russian for Telegram/Instagram")


class _SelectionResponseSchema(BaseModel):
    selected_products: list[_SelectedItemSchema] = Field(default_factory=list)


class OpenAIProvider:
    """Production OpenAI provider with JSON mode, retries, and fallback handling.

    `model` picks the products; `fast_model` translates titles and colours and
    sorts stories into Highlights, where an admin may be waiting for the answer.
    Each falls back to the other, then to OpenAI's named replacement model, when
    OpenAI no longer serves it. `alert` receives a Russian message for the admins
    when GPT cannot work (model gone, no credit, key rejected), at most once per
    kind of trouble every ALERT_REPEAT_SECONDS.
    """

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        temperature: float = 0.7,
        max_retries: int = 1,
        fast_model: str | None = None,
        reasoning_effort: str = "low",
        alert: Callable[[str], None] | None = None,
        client_factory: Callable[..., Any] | None = None,
        fallback: bool = True,
    ) -> None:
        self.api_key = api_key
        self.model = (model or "").strip() or DEFAULT_MODEL
        self.fast_model = (fast_model or "").strip() or DEFAULT_FAST_MODEL
        self.temperature = temperature
        self.max_retries = max_retries
        self.reasoning_effort = (reasoning_effort or "").strip() or "low"
        self.alert = alert
        # False only to judge one model on its own (the comparison tool).
        self.fallback = fallback
        # The last selection's answer or error, for diagnostics.
        self.last_selection_reply: ChatReply | None = None
        self.last_selection_error: Exception | None = None
        self._is_mock = not api_key or "mock" in api_key.lower()
        self._alerted_at: dict[str, float] = {}
        self._alert_lock = threading.Lock()
        self._chat = ChatCaller(
            api_key,
            timeout_seconds=OPENAI_TIMEOUT_SECONDS,
            client_factory=client_factory,
            on_model_gone=self._on_model_gone,
        )
        if not self._is_mock:
            for name in _unique([self.model, self.fast_model]):
                shutdown = retirement_date(name)
                if shutdown:
                    logger.warning(
                        "OpenAI model %s is shut down by OpenAI on %s. Set OPENAI_MODEL=%s and "
                        "OPENAI_FAST_MODEL=%s in .env; until then the bot switches over by itself "
                        "once the model stops answering.",
                        name,
                        shutdown,
                        DEFAULT_MODEL,
                        DEFAULT_FAST_MODEL,
                    )

    @property
    def selection_models(self) -> list[str]:
        """Models that pick products, the first one preferred."""
        if not self.fallback:
            return [self.model]
        return _unique([self.model, self.fast_model, REPLACEMENT_MODEL])

    @property
    def fast_models(self) -> list[str]:
        """Models for short tasks (translations, Highlights), the first one preferred."""
        if not self.fallback:
            return [self.fast_model]
        return _unique([self.fast_model, self.model, REPLACEMENT_MODEL])

    def _fast_reply(
        self,
        system_instruction: str,
        user_content: str,
        *,
        temperature: float,
        max_output_tokens: int | None = None,
        json_mode: bool = False,
    ) -> ChatReply:
        return self._chat.complete(
            self.fast_models,
            [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_content},
            ],
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            efforts=LOWEST_EFFORTS,
            json_mode=json_mode,
        )

    # --- admin alerts -----------------------------------------------------------

    def _send_alert(self, key: str, text: str) -> None:
        if self.alert is None:
            return
        now = time.monotonic()
        with self._alert_lock:
            last = self._alerted_at.get(key)
            if last is not None and now - last < ALERT_REPEAT_SECONDS:
                return
            self._alerted_at[key] = now
        try:
            self.alert(text)
        except Exception:
            logger.exception("Could not send the GPT alert to the admins")

    def _on_model_gone(self, model: str, detail: str, next_model: str | None) -> None:
        if next_model:
            text = (
                f"⚠️ OpenAI больше не отвечает моделью {model}: {detail}\n\n"
                f"Бот сам перешёл на {next_model} и работает дальше. Чтобы закрепить это, "
                f"поменяйте на сервере в .env OPENAI_MODEL={DEFAULT_MODEL} и "
                f"OPENAI_FAST_MODEL={DEFAULT_FAST_MODEL} и перезапустите бота."
            )
        else:
            text = (
                f"🚨 OpenAI не отвечает ни одной из моделей бота (последняя: {model}): {detail}\n\n"
                "GPT не работает: товары публикуются без отбора, названия остаются на языке магазина. "
                f"Проверьте OPENAI_MODEL и OPENAI_FAST_MODEL в .env на сервере."
            )
        self._send_alert(f"model_gone:{model}", text)

    def _report_unavailable(self, exc: LLMUnavailable) -> None:
        """Tell the admins why GPT cannot work. A gone model was reported when it went."""
        if isinstance(exc, ModelGone):
            return
        detail = str(exc)[:400]
        if isinstance(exc, QuotaExhausted):
            text = (
                f"🚨 На счёте OpenAI закончились деньги: {detail}\n\n"
                "Пока баланс не пополнен (platform.openai.com → Settings → Billing), "
                "товары публикуются без отбора GPT, а названия остаются на языке магазина."
            )
        elif isinstance(exc, KeyRejected):
            text = (
                f"🚨 OpenAI отклоняет ключ API: {detail}\n\n"
                "Проверьте OPENAI_API_KEY в .env на сервере. Пока ключ не работает, товары "
                "публикуются без отбора GPT, а названия остаются на языке магазина."
            )
        else:
            text = f"🚨 GPT недоступен: {detail}"
        self._send_alert(exc.kind, text)

    def select_products(
        self,
        candidates: list[RawProduct],
        prompt: str,
        max_items: int,
    ) -> list[SelectionResult]:
        """Send candidate products to OpenAI and return strictly parsed SelectionResults."""
        if not candidates:
            return []

        if self._is_mock:
            logger.info("OpenAIProvider running in mock mode: selecting up to %d items.", max_items)
            return self._mock_selection(candidates, max_items)

        # Prepare candidate payload for the LLM
        candidate_payload = [
            {
                "external_id": c.external_id,
                "brand": c.source,
                "title": c.title,
                "price": float(c.price),
                "currency": c.currency,
                "product_url": c.product_url,
            }
            for c in candidates
        ]

        system_instruction = (
            f"{prompt}\n\n"
            f"You may select at most {max_items} products.\n"
            "The product name (title) MUST be written in Russian.\n"
            "The description MUST be an empty string. Never invent a color, a size range, "
            "fabric, composition, or heel height: those facts are copied from the store page.\n"
            "You MUST respond ONLY with a valid JSON object matching this structure:\n"
            "{\n"
            '  "selected_products": [\n'
            '    {"external_id": "<id>", "title": "<translated Russian title>", "description": "<description in Russian>"}\n'
            "  ]\n"
            "}"
        )

        attempts = 0
        last_error: Exception | None = None
        self.last_selection_reply = None
        self.last_selection_error = None
        messages = [
            {"role": "system", "content": system_instruction},
            {
                "role": "user",
                "content": f"Here are the candidate products:\n{json.dumps(candidate_payload, indent=2)}",
            },
        ]

        while attempts <= self.max_retries:
            attempts += 1
            try:
                logger.info(
                    "Calling OpenAI (models=%s, attempt=%d/%d) with %d candidates",
                    ", ".join(self.selection_models),
                    attempts,
                    self.max_retries + 1,
                    len(candidate_payload),
                )
                reply = self._chat.complete(
                    self.selection_models,
                    messages,
                    temperature=self.temperature,
                    efforts=(self.reasoning_effort,),
                    json_mode=True,
                )

                self.last_selection_reply = reply
                parsed = self._parse_json_response(reply.text or "{}", candidates)
                logger.info(
                    "OpenAI selection succeeded on %s in %.1fs: %d items chosen (%s)",
                    reply.model,
                    reply.seconds,
                    len(parsed),
                    _usage_text(reply.usage),
                )
                return parsed[:max_items]

            except LLMUnavailable as exc:
                # Asking again cannot help: no model, no credit, or no valid key.
                last_error = exc
                self._report_unavailable(exc)
                logger.error("OpenAI cannot select products: %s", exc)
                break

            except (OpenAIError, json.JSONDecodeError, ValueError) as exc:
                last_error = exc
                logger.warning(
                    "OpenAI selection attempt %d failed: %s",
                    attempts,
                    exc,
                )

        self.last_selection_error = last_error
        if isinstance(last_error, QuotaExhausted) or (
            last_error
            and any(err_token in str(last_error).lower() for err_token in ("insufficient_quota", "credit_balance_exhausted", "quota"))
        ):
            logger.warning(
                "OpenAI credit balance is exhausted ($0 balance on platform.openai.com). "
                "Falling back to template descriptions so publishing to Telegram completes. Error: %s",
                last_error,
            )
            return self._mock_selection(candidates, max_items)

        if isinstance(last_error, LLMUnavailable):
            return []

        logger.error(
            "OpenAI selection exhausted all %d attempts. Skipping cycle gracefully per FR-2.6. Last error: %s",
            self.max_retries + 1,
            last_error,
        )
        self._send_alert(
            "selection_failed",
            f"⚠️ GPT не смог отобрать товары (попыток: {attempts}, модели: {', '.join(self.selection_models)}): "
            f"{str(last_error)[:400]}\n\nПока это так, автопостинг берёт первый подходящий товар без отбора GPT.",
        )
        return []

    def _parse_json_response(self, raw_json: str, candidates: list[RawProduct]) -> list[SelectionResult]:
        """Parse and validate JSON string against Pydantic schema and known candidate IDs."""
        data = json.loads(raw_json)
        validated = _SelectionResponseSchema.model_validate(data)

        # Single-candidate shortcut: when there is only one product to translate,
        # the LLM can only have meant that one product regardless of whether it
        # echoed the external_id back verbatim. Using the real ID from the
        # candidate avoids silently discarding the Russian title when GPT
        # returns a slightly malformed ID (e.g. for manually-submitted links).
        if len(candidates) == 1 and len(validated.selected_products) == 1:
            item = validated.selected_products[0]
            return [
                SelectionResult(
                    external_id=candidates[0].external_id,
                    description=item.description.strip(),
                    title=item.title.strip() if item.title else None,
                )
            ]

        valid_ids = {c.external_id for c in candidates}
        results: list[SelectionResult] = []

        for item in validated.selected_products:
            if item.external_id in valid_ids:
                results.append(
                    SelectionResult(
                        external_id=item.external_id,
                        description=item.description.strip(),
                        title=item.title.strip() if item.title else None,
                    )
                )
            else:
                logger.warning("LLM returned unknown external_id '%s', ignoring.", item.external_id)

        return results

    def _mock_selection(self, candidates: list[RawProduct], max_items: int) -> list[SelectionResult]:
        """Deterministic mock selector for local offline testing."""
        selected: list[SelectionResult] = []
        for product in candidates[:max_items]:
            desc = (
                f"Элегантная модель от {product.source.upper()}. "
                "Безупречный силуэт, премиальные материалы и идеальная посадка для современного гардероба."
            )
            selected.append(SelectionResult(external_id=product.external_id, description=desc, title=product.title))
        return selected

    def select_highlight(
        self,
        product: dict[str, Any],
        existing_highlights: list[str],
    ) -> HighlightSelectionResult:
        """Select an existing Highlight or suggest creating a new Highlight using ChatGPT."""
        clean_highlights = [h.strip() for h in existing_highlights if h and h.strip()]

        if self._is_mock:
            return self._mock_highlight_selection(product, clean_highlights)

        payload = {
            "product": {
                "name": str(product.get("name") or product.get("title") or ""),
                "category": str(product.get("category") or ""),
                "description": str(product.get("description") or product.get("description_gpt") or ""),
            },
            "existingHighlights": clean_highlights,
        }

        system_instruction = (
            "You are an AI fashion classifier for Instagram Highlights.\n"
            "Given product information (name, category, description) and a list of existing Instagram Highlights, "
            "select the most appropriate Highlight for this product.\n"
            "Prefer an existing Highlight over creating a new one.\n\n"
            "You MUST respond ONLY with a JSON object in one of two formats:\n"
            "If an existing Highlight is suitable:\n"
            '{"highlight": "ExistingHighlightName", "confidence": 0.95}\n\n'
            "If no existing Highlight is suitable and a new one should be created:\n"
            '{"highlight": null, "createHighlight": true, "suggestedName": "SuggestedName", "confidence": 0.90}\n'
            "Keep the suggestedName concise (under 16 characters)."
        )

        for attempt in range(self.max_retries + 1):
            try:
                reply = self._fast_reply(
                    system_instruction,
                    json.dumps(payload, ensure_ascii=False),
                    temperature=0.2,
                    json_mode=True,
                )
                raw_json = reply.text or "{}"
                data = json.loads(raw_json)
                highlight = data.get("highlight")
                confidence = float(data.get("confidence") or 1.0)
                create_hl = bool(data.get("createHighlight", False))
                suggested = data.get("suggestedName")

                if highlight:
                    highlight_str = str(highlight).strip()
                    matched = next((h for h in clean_highlights if h.lower() == highlight_str.lower()), None)
                    if matched:
                        return HighlightSelectionResult(highlight=matched, confidence=confidence)
                    else:
                        return HighlightSelectionResult(
                            highlight=None,
                            create_highlight=True,
                            suggested_name=highlight_str[:16],
                            confidence=confidence,
                        )

                return HighlightSelectionResult(
                    highlight=None,
                    create_highlight=create_hl,
                    suggested_name=str(suggested).strip()[:16] if suggested else None,
                    confidence=confidence,
                )
            except LLMUnavailable as exc:
                self._report_unavailable(exc)
                logger.warning("OpenAI cannot pick a Highlight: %s", exc)
                break
            except Exception as exc:
                logger.warning("OpenAI highlight selection attempt %d failed: %s", attempt + 1, exc)

        return self._mock_highlight_selection(product, clean_highlights)

    def _mock_highlight_selection(
        self, product: dict[str, Any], existing_highlights: list[str]
    ) -> HighlightSelectionResult:
        from publishers.instagram_story import detect_highlight
        title = str(product.get("name") or product.get("title") or "")
        desc = str(product.get("description") or product.get("description_gpt") or "")
        cat = str(product.get("category") or "")

        rule_hl = detect_highlight(title, f"{desc}\n{cat}")
        for eh in existing_highlights:
            if eh.lower() == rule_hl.lower() or rule_hl.lower() in eh.lower() or eh.lower() in title.lower():
                return HighlightSelectionResult(highlight=eh, confidence=0.96)

        if existing_highlights:
            for eh in existing_highlights:
                if eh.lower() in title.lower() or (cat and cat.lower() in eh.lower()):
                    return HighlightSelectionResult(highlight=eh, confidence=0.92)

        suggested = rule_hl if rule_hl != "Одежда" else (cat or "Одежда")
        return HighlightSelectionResult(
            highlight=None,
            create_highlight=True,
            suggested_name=suggested[:16],
            confidence=0.90,
        )

    def translate_color(self, raw_color: str) -> str | None:
        """Translate a brand shade into Russian with local caching."""
        if not raw_color or not raw_color.strip():
            return None

        clean = raw_color.strip()
        if not re.search(r"[a-zA-Z]", clean):
            return clean.casefold()
        # An article number («Ref. 1150/864/131») is not a shade; asking the
        # model to translate one only invites an invented colour.
        if re.search(r"^(?:ref|art|sku|cod|code)\b|\d{3,}", clean, flags=re.IGNORECASE):
            return None

        from core.color_names import russian_color, save_color_translation
        ru = russian_color(clean)
        if not re.search(r"[a-zA-Z]", ru):
            return ru

        if self._is_mock:
            return None

        system_instruction = (
            "You are an expert fashion translator for a luxury clothing store.\n"
            "Translate the given fashion color / shade name into Russian in lowercase.\n"
            "Output ONLY the Russian color name (1-3 words, e.g. 'песочно-коричневый', 'дымчатый индиго', 'светлый хаки').\n"
            "Do not include quotation marks, markdown, punctuation, or explanations.\n"
            "If the input is not a color name (for example a reference code or a number), output exactly NONE."
        )

        for attempt in range(self.max_retries + 1):
            try:
                reply = self._fast_reply(system_instruction, clean, temperature=0.0, max_output_tokens=30)
                text = reply.text.strip().strip('"\'.,;').casefold()
                if text and re.search(r"[а-яё]", text) and not re.search(r"[a-zA-Z]", text):
                    save_color_translation(clean, text)
                    return text
            except LLMUnavailable as exc:
                self._report_unavailable(exc)
                logger.warning("OpenAI cannot translate colour %r: %s", clean, exc)
                break
            except Exception as exc:
                logger.warning("OpenAI translate_color attempt %d failed for %r: %s", attempt + 1, clean, exc)

        return None

    def translate_title(self, title: str) -> str | None:
        """Short Russian name for a store title, or None when none came back.

        This is a plain translation. It does not carry the curation prompt, so
        a product the admin already chose (a busy print, say) cannot be
        rejected here the way select_products would reject it.
        """
        clean = " ".join((title or "").split())
        if not clean:
            return None
        if re.search(r"[А-Яа-яЁё]", clean):
            return clean
        if self._is_mock:
            return None

        system_instruction = (
            "You translate fashion product names from any store language into Russian.\n"
            "Output ONLY a short, natural Russian product name (1-6 words), capitalised like a sentence, "
            "e.g. 'Рубашка-баллон с цветочным принтом', 'Ботильоны с пряжкой', 'Трикотажный кардиган'.\n"
            "Keep what the garment is and its key detail. Do not add the brand, color, size, price, "
            "quotation marks, punctuation at the end, or any explanation."
        )

        for attempt in range(self.max_retries + 1):
            try:
                reply = self._fast_reply(system_instruction, clean, temperature=0.2, max_output_tokens=40)
                text = " ".join(reply.text.split()).strip("\"'«».,;: ")
                if text and len(text) <= 80 and re.search(r"[А-Яа-яЁё]", text):
                    return text
                logger.warning("OpenAI translate_title gave no Russian name for %r: %r", clean, text)
            except LLMUnavailable as exc:
                self._report_unavailable(exc)
                logger.warning("OpenAI cannot translate title %r: %s", clean, exc)
                break
            except Exception as exc:
                logger.warning("OpenAI translate_title attempt %d failed for %r: %s", attempt + 1, clean, exc)

        return None


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    return [item for item in items if item and not (item in seen or seen.add(item))]


def _usage_text(usage: Any) -> str:
    if usage is None:
        return "no usage reported"
    details = getattr(usage, "completion_tokens_details", None)
    reasoning = getattr(details, "reasoning_tokens", None) if details is not None else None
    text = f"{getattr(usage, 'prompt_tokens', '?')} in, {getattr(usage, 'completion_tokens', '?')} out"
    if reasoning:
        text += f", {reasoning} of them reasoning"
    return text
