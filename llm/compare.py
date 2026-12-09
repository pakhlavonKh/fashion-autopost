"""Compare OpenAI models on the same products before switching the bot over.

    python main.py --compare-models                       # gpt-4.1 vs the configured models
    python main.py --compare-models gpt-4.1 gpt-6.2-sol   # any list

Each model gets the very same candidates and the live prompt.txt, alone (no
fallback to another model), and is asked to pick products and to name products
in Russian. Nothing is published and nothing is written: colour translations,
which the bot saves to its dictionary, are not part of the comparison.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
import logging
import re
import time
from typing import Any

from adapters.base import RawProduct
from llm.openai_chat import DEFAULT_FAST_MODEL, DEFAULT_MODEL, ChatCaller
from llm.openai_provider import FilePromptLoader, OpenAIProvider, _usage_text

logger = logging.getLogger(__name__)

BASELINE_MODEL = "gpt-4.1"
MAX_CANDIDATES = 30
TITLE_SAMPLES = 8
_CYRILLIC = re.compile(r"[А-Яа-яЁё]")


@dataclass
class ModelRun:
    model: str
    picked: list[tuple[str, str]] = field(default_factory=list)  # (external_id, Russian title)
    selection_seconds: float = 0.0
    selection_usage: str = ""
    selection_error: str = ""
    titles: dict[str, str] = field(default_factory=dict)  # store title -> Russian title or error
    title_seconds: list[float] = field(default_factory=list)


def default_models(config: Any) -> list[str]:
    configured = [config.openai.model, config.openai.fast_model] if config is not None else []
    models: list[str] = []
    for name in [BASELINE_MODEL, *configured, DEFAULT_MODEL, DEFAULT_FAST_MODEL]:
        name = (name or "").strip()
        if name and name not in models:
            models.append(name)
    return models


def load_candidates(repo: Any, limit: int = MAX_CANDIDATES) -> tuple[list[RawProduct], str]:
    """Products the bot would choose from: the newest unpublished ones it scraped."""
    rows: list[Any] = []
    origin = ""
    reader = getattr(repo, "get_recent_products", None)
    if callable(reader):
        rows = reader(limit=limit, statuses=["new"])
        origin = "новые товары из базы (ещё не опубликованы)"
        if len(rows) < 5:
            rows = reader(limit=limit)
            origin = "последние товары из базы"
    products = [_raw_from_record(row) for row in rows]
    products = [p for p in products if p is not None]
    if products:
        return products, origin

    from adapters.aggregator_client import MockAggregatorClient
    from adapters.aggregator_adapter import AggregatorAPIAdapter

    adapter = AggregatorAPIAdapter(client=MockAggregatorClient(), stores=["zara", "mango"])
    return adapter.fetch_products()[:limit], "пример товаров (база пуста)"


def _raw_from_record(row: Any) -> RawProduct | None:
    try:
        return RawProduct(
            external_id=str(row.external_id),
            source=str(row.source or ""),
            title=str(row.title or ""),
            price=Decimal(str(row.price_original or 0)),
            currency=str(row.currency_original or "EUR"),
            photo_url=str(row.photo_url or ""),
            product_url=str(row.product_url or ""),
            in_stock=True,
        )
    except Exception as exc:
        logger.info("Skipping product %s in the comparison: %s", getattr(row, "external_id", "?"), exc)
        return None


def run_model(
    api_key: str,
    model: str,
    candidates: list[RawProduct],
    prompt: str,
    max_items: int,
    title_samples: Sequence[str],
    client_factory: Any = None,
) -> ModelRun:
    provider = OpenAIProvider(
        api_key=api_key,
        model=model,
        fast_model=model,
        max_retries=0,
        fallback=False,
        client_factory=client_factory,
    )
    run = ModelRun(model=model)

    started = time.monotonic()
    try:
        selections = provider.select_products(candidates, prompt, max_items)
    except Exception as exc:  # select_products reports its own errors; this is a safety net
        selections = []
        run.selection_error = str(exc)
    run.selection_seconds = time.monotonic() - started
    if provider.last_selection_reply is not None:
        run.selection_usage = _usage_text(provider.last_selection_reply.usage)
    if provider.last_selection_error is not None and not run.selection_error:
        run.selection_error = str(provider.last_selection_error)
    run.picked = [(s.external_id, s.title or "") for s in selections]

    for title in title_samples:
        started = time.monotonic()
        try:
            translated = provider.translate_title(title)
        except Exception as exc:
            translated = None
            run.titles[title] = f"ошибка: {exc}"
        run.title_seconds.append(time.monotonic() - started)
        if title not in run.titles:
            run.titles[title] = translated or "— нет ответа —"
    return run


def compare_models(
    api_key: str,
    models: Sequence[str],
    candidates: list[RawProduct],
    prompt: str,
    *,
    origin: str = "",
    max_items: int = 5,
    client_factory: Any = None,
) -> str:
    """Run every model on the same input and return a plain-text report."""
    ChatCaller.forget_everything()
    max_items = max(1, min(max_items, len(candidates)))
    title_samples = [p.title for p in candidates if p.title and not _CYRILLIC.search(p.title)][:TITLE_SAMPLES]
    by_id = {p.external_id: p for p in candidates}

    runs = [
        run_model(api_key, model, candidates, prompt, max_items, title_samples, client_factory)
        for model in models
    ]
    return format_report(runs, candidates, by_id, origin=origin, max_items=max_items)


def format_report(
    runs: list[ModelRun],
    candidates: list[RawProduct],
    by_id: dict[str, RawProduct],
    *,
    origin: str,
    max_items: int,
) -> str:
    lines = [
        f"Сравнение моделей OpenAI: {len(candidates)} товаров ({origin or 'кандидаты'}), "
        f"отбор {max_items} лучших по prompt.txt. Ничего не публикуется.",
        "",
        "=== Отбор товаров",
    ]
    baseline = next((r for r in runs if r.model == BASELINE_MODEL and not r.selection_error), None)
    for run in runs:
        head = f"--- {run.model}: {run.selection_seconds:.1f} c"
        if run.selection_usage:
            head += f", токены: {run.selection_usage}"
        lines.append(head)
        if run.selection_error:
            lines.append(f"    ОШИБКА: {run.selection_error[:300]}")
            continue
        if not run.picked:
            lines.append("    ничего не выбрано")
        for external_id, title in run.picked:
            product = by_id.get(external_id)
            store = f"{product.source} · {product.title} · {product.price} {product.currency}" if product else "?"
            lines.append(f"    {title or '(без названия)'}  ←  {store}")
        if baseline is not None and run is not baseline:
            common = {i for i, _ in run.picked} & {i for i, _ in baseline.picked}
            lines.append(f"    совпадает с {BASELINE_MODEL}: {len(common)} из {len(baseline.picked)}")

    if runs and runs[0].titles:
        lines += ["", "=== Названия на русском (как их увидят в канале)"]
        for store_title in runs[0].titles:
            lines.append(f"  {store_title}")
            for run in runs:
                lines.append(f"    {run.model:16s} {run.titles.get(store_title, '')}")
        lines += ["", "=== Время ответа на перевод названия (админ ждёт его в боте)"]
        for run in runs:
            if run.title_seconds:
                ordered = sorted(run.title_seconds)
                median = ordered[len(ordered) // 2]
                lines.append(f"  {run.model:16s} медиана {median:.1f} c, максимум {ordered[-1]:.1f} c")

    failed = [r.model for r in runs if r.selection_error or any(t.startswith("ошибка") for t in r.titles.values())]
    lines += ["", "Итог: " + ("ошибки у " + ", ".join(failed) if failed else "все модели ответили без ошибок.")]
    return "\n".join(lines)


def compare_from_config(config: Any, models: Sequence[str] | None = None, max_items: int = 5) -> str:
    """The comparison as main.py runs it: the bot's database, key and prompt."""
    from storage.repository import SqlAlchemyProductRepository

    api_key = config.openai.api_key
    if not api_key or "mock" in api_key.lower():
        return "OPENAI_API_KEY не задан в .env: сравнивать нечем."
    repo = SqlAlchemyProductRepository(config.db_url)
    candidates, origin = load_candidates(repo)
    if not candidates:
        return "Нет товаров для сравнения."
    prompt = FilePromptLoader(config.prompt_path).load_prompt()
    return compare_models(
        api_key,
        list(models) if models else default_models(config),
        candidates,
        prompt,
        origin=origin,
        max_items=max_items,
    )
