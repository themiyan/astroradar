"""Provider-agnostic model access.

All model calls go through :class:`LLMClient`, which

* routes to any provider LiteLLM supports, chosen per stage in the config;
* enforces the daily and monthly budget before every call;
* records tokens and cost for every call;
* returns validated, typed output and never trusts free-form text.

The model is given no tools. Paper text is passed as data, so the worst an
injected instruction can do is skew one paper's assessment.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from astroradar.config import Config, StageConfig
from astroradar.db import LLMCall, session_scope, utcnow
from astroradar.keys import provider_of

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)
CompletionFn = Callable[..., Any]
CostFn = Callable[[Any], tuple[float, bool]]


class BudgetExceeded(RuntimeError):
    """The configured spending cap has been reached."""


class LLMOutputError(RuntimeError):
    """The model did not return output matching the requested schema."""


# Providers that cache a prompt prefix only when the request marks it. Others
# (OpenAI, Gemini) cache on their own, and a marker would mean nothing to them.
MARKED_CACHE_PROVIDERS = {"anthropic", "bedrock", "vertex_ai"}


class LLMResult(BaseModel):
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    cost_known: bool = True


def extract_json(text: str) -> Any:
    """Parse the first JSON object or array in ``text``.

    Tolerates code fences and prose around the JSON, which some providers add
    even when asked not to.
    """
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char in "{[":
            try:
                value, _ = decoder.raw_decode(text[index:])
                return value
            except json.JSONDecodeError:
                continue
    raise ValueError("no JSON found in model output")


def _default_completion() -> CompletionFn:
    import litellm  # imported lazily: it is slow to load and tests do not need it

    litellm.suppress_debug_info = True
    return litellm.completion


def _usage(response: Any) -> tuple[int, int, int, int]:
    """(input, output, cache-read, cache-write) tokens. Input includes both cache counts."""
    usage = getattr(response, "usage", None)
    if usage is None and isinstance(response, dict):
        usage = response.get("usage")
    if usage is None:
        return 0, 0, 0, 0

    def read(name: str) -> int:
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, 0)
        return int(value or 0)

    return (
        read("prompt_tokens"),
        read("completion_tokens"),
        read("cache_read_input_tokens"),
        read("cache_creation_input_tokens"),
    )


def _text(response: Any) -> str:
    choice = response["choices"][0] if isinstance(response, dict) else response.choices[0]
    message = choice["message"] if isinstance(choice, dict) else choice.message
    content = message["content"] if isinstance(message, dict) else message.content
    return content or ""


def _cost(response: Any) -> tuple[float, bool]:
    try:
        import litellm

        return float(litellm.completion_cost(completion_response=response)), True
    except Exception:  # unknown model or local provider: record tokens only
        return 0.0, False


class LLMClient:
    def __init__(
        self,
        config: Config,
        session_factory: sessionmaker[Session],
        *,
        completion_fn: CompletionFn | None = None,
        cost_fn: CostFn | None = None,
    ) -> None:
        self.config = config
        self.session_factory = session_factory
        self._completion = completion_fn
        # With an injected completion function (tests, custom adapters) and no
        # cost function, calls are recorded as free.
        self._cost_fn = cost_fn or (_cost if completion_fn is None else lambda _: (0.0, True))

    # -- budget ---------------------------------------------------------------

    def spend_since(self, since: dt.datetime) -> float:
        with session_scope(self.session_factory) as session:
            total = session.scalar(
                select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
                    LLMCall.created_at >= since
                )
            )
        return float(total or 0.0)

    def check_budget(self) -> None:
        now = utcnow()
        budget = self.config.llm.budget
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        month_start = day_start.replace(day=1)
        spent_month = self.spend_since(month_start)
        if spent_month >= budget.monthly_usd:
            raise BudgetExceeded(
                f"Monthly budget reached: ${spent_month:.2f} of ${budget.monthly_usd:.2f}"
            )
        spent_day = self.spend_since(day_start)
        if spent_day >= budget.daily_usd:
            raise BudgetExceeded(
                f"Daily budget reached: ${spent_day:.2f} of ${budget.daily_usd:.2f}"
            )

    # -- calls ----------------------------------------------------------------

    def _call(self, stage: str, cfg: StageConfig, messages: list[dict[str, str]]) -> LLMResult:
        self.check_budget()
        completion = self._completion or _default_completion()
        kwargs: dict[str, Any] = {
            "model": cfg.model,
            "messages": messages,
            "max_tokens": cfg.max_output_tokens,
            "timeout": 180,
            "num_retries": 2,
            # Lets one config work across providers that accept different options.
            "drop_params": True,
        }
        if cfg.reasoning_effort:
            kwargs["reasoning_effort"] = cfg.reasoning_effort
        if cfg.api_base:
            kwargs["api_base"] = cfg.api_base
        if self.config.llm.prompt_cache and provider_of(cfg.model) in MARKED_CACHE_PROVIDERS:
            # The system message is identical across a stage's calls, so it is the
            # part worth keeping. LiteLLM turns this into the provider's marker.
            kwargs["cache_control_injection_points"] = [{"location": "message", "role": "system"}]

        response = completion(**kwargs)
        input_tokens, output_tokens, cache_read, cache_write = _usage(response)
        cost, known = self._cost_fn(response)
        result = LLMResult(
            text=_text(response),
            model=cfg.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            cost_usd=cost,
            cost_known=known,
        )
        with session_scope(self.session_factory) as session:
            session.add(
                LLMCall(
                    stage=stage,
                    model=cfg.model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    cost_usd=cost,
                    cost_known=known,
                )
            )
        return result

    def complete_json(
        self, stage: str, system: str, user: str, schema: type[T], *, repair_attempts: int = 1
    ) -> tuple[T, LLMResult]:
        """Call the stage's model and validate its JSON reply against ``schema``.

        If the reply does not validate, the error is sent back once so the
        model can correct it. A second failure raises :class:`LLMOutputError`.
        """
        cfg = self.config.llm.stage(stage)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        last_error = ""
        for _ in range(repair_attempts + 1):
            result = self._call(stage, cfg, messages)
            try:
                return schema.model_validate(extract_json(result.text)), result
            except (ValueError, ValidationError) as exc:
                last_error = str(exc)
                log.warning("Stage %s returned invalid output: %s", stage, last_error[:300])
                messages = messages + [
                    {"role": "assistant", "content": result.text},
                    {
                        "role": "user",
                        "content": (
                            "That reply did not match the required JSON format: "
                            f"{last_error[:500]}\nReply again with only the corrected JSON."
                        ),
                    },
                ]
        raise LLMOutputError(f"Stage {stage}: invalid output after repair: {last_error[:300]}")
