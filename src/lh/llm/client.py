"""One small interface to every language model the app can use.

    mock           scripted answers: tests and demos run without a network or a key
    openai_compat  any server that speaks the OpenAI chat format (Ollama, vLLM, LM Studio, ...)
    anthropic      Claude, through the official Anthropic SDK

Every call is measured (tokens, cost, time) so the evaluation can report latency and cost.
"""

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

import httpx

from lh.core.settings import Settings, get_settings

# Claude list prices in US dollars per million tokens (input, output)
_CLAUDE_PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
# Claude models whose refusals can be retried on another model by the API itself
_SERVER_FALLBACK = ("claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5")


class LLMError(RuntimeError):
    """The model could not give a usable answer."""


class LLMUnavailable(LLMError):
    """The provider could not be reached or is overloaded (worth retrying later)."""


class LLMRefusal(LLMError):
    """The model declined to answer."""


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    seconds: float
    cost_usd: float


@dataclass
class Meter:
    """Running totals for one workflow run."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    cost_usd: float = 0.0
    replies: list[Reply] = field(default_factory=list)

    def add(self, reply: Reply) -> None:
        self.calls += 1
        self.input_tokens += reply.input_tokens
        self.output_tokens += reply.output_tokens
        self.seconds += reply.seconds
        self.cost_usd += reply.cost_usd
        self.replies.append(reply)


class LLM(Protocol):
    def complete(self, system: str, messages: Sequence[Message]) -> Reply: ...


# --------------------------------------------------------------------------- providers


class MockLLM:
    """Answers from a script: a list of texts (used in order) or a function of the conversation."""

    def __init__(self, script: Sequence[str] | Callable[[str, Sequence[Message]], str]):
        self.script = script if callable(script) else list(script)
        self.seen: list[tuple[str, tuple[Message, ...]]] = []

    def complete(self, system: str, messages: Sequence[Message]) -> Reply:
        self.seen.append((system, tuple(messages)))
        if callable(self.script):
            text = self.script(system, messages)
        elif self.script:
            text = self.script.pop(0)
        else:
            raise LLMError("the mock has no answers left")
        tokens = (sum(len(m.content) for m in messages) + len(system)) // 4
        return Reply(text, "mock", tokens, len(text) // 4, 0.0, 0.0)


class OpenAICompatLLM:
    """A model behind an OpenAI-style /chat/completions endpoint."""

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        headers = {}
        if settings.llm_api_key:
            headers["Authorization"] = f"Bearer {settings.llm_api_key.get_secret_value()}"
        self.http = httpx.Client(
            base_url=settings.llm_base_url,
            headers=headers,
            timeout=settings.llm_timeout_s,
            transport=transport,
        )
        self.model, self.retries = settings.llm_model, settings.llm_max_retries
        self.prices = (settings.llm_price_input, settings.llm_price_output)

    def complete(self, system: str, messages: Sequence[Message]) -> Reply:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                *({"role": m.role, "content": m.content} for m in messages),
            ],
        }
        start = time.monotonic()
        for attempt in range(self.retries + 1):
            try:
                response = self.http.post("/chat/completions", json=body)
            except httpx.TransportError as exc:
                problem = f"cannot reach the model server: {exc}"
            else:
                if response.status_code < 400:
                    break
                problem = f"HTTP {response.status_code}: {response.text[:300]}"
                if response.status_code != 429 and response.status_code < 500:
                    raise LLMError(problem)
            if attempt == self.retries:
                raise LLMUnavailable(problem)
            time.sleep(min(2**attempt, 8))
        data = response.json()
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected answer: {json.dumps(data)[:300]}") from exc
        usage = data.get("usage") or {}
        tokens_in, tokens_out = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        cost = (tokens_in * self.prices[0] + tokens_out * self.prices[1]) / 1e6
        return Reply(
            text, data.get("model", self.model), tokens_in, tokens_out, time.monotonic() - start, cost
        )


class AnthropicLLM:
    """Claude through the official SDK, which already retries 429, 5xx and connection errors."""

    def __init__(self, settings: Settings, client=None):
        import anthropic

        self.errors = anthropic
        key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
        self.client = client or anthropic.Anthropic(
            api_key=key, timeout=settings.llm_timeout_s, max_retries=settings.llm_max_retries
        )
        self.model, self.effort = settings.llm_model, settings.llm_effort
        self.prices = _CLAUDE_PRICES.get(self.model, (settings.llm_price_input, settings.llm_price_output))

    def complete(self, system: str, messages: Sequence[Message]) -> Reply:
        request = {
            "model": self.model,
            "max_tokens": 16000,
            "system": system,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "output_config": {"effort": self.effort},
        }
        if self.model.startswith(_SERVER_FALLBACK):  # if the model declines, the API retries on another
            request |= {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        start = time.monotonic()
        try:
            response = self.client.beta.messages.create(**request)
        except (self.errors.APIConnectionError, self.errors.RateLimitError) as exc:
            raise LLMUnavailable(str(exc)) from exc
        except self.errors.APIStatusError as exc:
            kind = LLMUnavailable if exc.status_code >= 500 else LLMError
            raise kind(f"HTTP {exc.status_code}: {exc.message}") from exc
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            raise LLMRefusal(f"the model declined ({getattr(details, 'category', None)})")
        text = "".join(block.text for block in response.content if block.type == "text")
        usage = response.usage
        cost = (usage.input_tokens * self.prices[0] + usage.output_tokens * self.prices[1]) / 1e6
        seconds = time.monotonic() - start
        return Reply(text, response.model, usage.input_tokens, usage.output_tokens, seconds, cost)


def make_llm(settings: Settings | None = None) -> LLM:
    settings = settings or get_settings()
    if settings.llm_provider == "openai_compat":
        return OpenAICompatLLM(settings)
    if settings.llm_provider == "anthropic":
        return AnthropicLLM(settings)
    return MockLLM(lambda system, messages: '{"note": "mock provider: configure LH_LLM_PROVIDER"}')
