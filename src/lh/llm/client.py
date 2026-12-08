"""One small interface to every language model the app can use.

    mock           scripted answers: tests and demos run without a network or a key
    openai_compat  any server that speaks the OpenAI chat format (Ollama, vLLM, LM Studio, ...)
    anthropic      Claude, through the official Anthropic SDK

Every call is measured (tokens, cost, time) so the evaluation can report latency and cost.
"""

import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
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


class LLMQuotaExhausted(LLMUnavailable):
    """The provider's daily limit is used up: nothing will work until it resets."""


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

    def __init__(self, script: Sequence[str] | Callable[[str, Sequence[Message]], str], model: str = "mock"):
        self.model = model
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
        return Reply(text, self.model, tokens, len(text) // 4, 0.0, 0.0)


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
        self.options = {  # sent only when set: not every server knows them
            k: v
            for k, v in (
                ("reasoning_effort", settings.llm_reasoning_effort),
                ("max_tokens", settings.llm_max_output_tokens),
            )
            if v is not None
        }
        self.prices = (settings.llm_price_input, settings.llm_price_output)
        self.spacing = 60 / settings.llm_requests_per_minute if settings.llm_requests_per_minute else 0.0
        self._next_slot = 0.0
        self._lock = threading.Lock()

    def complete(self, system: str, messages: Sequence[Message]) -> Reply:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                *({"role": m.role, "content": m.content} for m in messages),
            ],
            **self.options,
        }
        start = time.monotonic()
        for attempt in range(self.retries + 1):
            self._wait_for_slot()
            wait = min(5 * 2**attempt, 60)  # 5, 10, 20, 40, 60 s: overload spikes can last minutes
            try:
                response = self.http.post("/chat/completions", json=body)
            except httpx.TransportError as exc:
                problem = f"cannot reach the model server: {exc}"
            else:
                if response.status_code < 400:
                    break
                problem = f"HTTP {response.status_code}: {_redacted(response.text)[:300]}"
                if response.status_code == 400 and "tool_use_failed" in response.text:
                    if attempt == self.retries:
                        raise LLMError(problem)  # the model's own failure, not an outage
                    continue  # gpt-oss called a built-in tool nobody offered: a sampling accident, ask again
                if response.status_code != 429 and response.status_code < 500:
                    raise LLMError(problem)
                asked = _retry_after(response)
                if response.status_code == 429 and _daily_limit(response.text):
                    if asked is None or asked > LONGEST_WAIT:
                        raise LLMQuotaExhausted(problem)  # retrying for hours helps nobody
                wait = min(asked, LONGEST_WAIT) if asked is not None else wait
            if attempt == self.retries:
                raise LLMUnavailable(problem)
            time.sleep(wait)
        data = response.json()
        try:
            text = _text(data["choices"][0]["message"])
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected answer: {json.dumps(data)[:300]}") from exc
        usage = data.get("usage") or {}
        tokens_in, tokens_out = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        cost = (tokens_in * self.prices[0] + tokens_out * self.prices[1]) / 1e6
        return Reply(
            text, data.get("model", self.model), tokens_in, tokens_out, time.monotonic() - start, cost
        )

    def _wait_for_slot(self) -> None:
        """Free tiers allow a number of requests per minute: space the calls out evenly."""
        if not self.spacing:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next_slot)
            self._next_slot = start + self.spacing
        time.sleep(start - now)


def _text(message: dict) -> str:
    """The answer text. Some models (Gemini) answer through a tool call even when no tool was
    offered: its arguments are then the answer, and the schema check still decides if it is valid."""
    if message.get("content"):
        return message["content"]
    calls = message.get("tool_calls") or []
    return calls[0]["function"].get("arguments") or "" if calls else ""


LONGEST_WAIT = 600.0  # seconds: a rolling daily limit (Groq) often frees up within minutes


def _retry_after(response: httpx.Response) -> float | None:
    """How long the provider says to wait after "too many requests", if it says."""
    try:
        return float(response.headers["retry-after"])
    except (KeyError, ValueError):
        return None


def _redacted(body: str) -> str:
    """Provider errors may name the account (Groq: "organization `org_...`"); reports must not."""
    return re.sub(r"org_[A-Za-z0-9]+", "org_***", body)


def _daily_limit(body: str) -> bool:
    """Groq says "tokens per day (TPD)", Google "...PerDay..."."""
    return re.search(r"per ?day|\bTPD\b|\bRPD\b", body, re.IGNORECASE) is not None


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


# --------------------------------------------------------------------------- record and replay


def _key(system: str, messages: Sequence[Message]) -> str:
    conversation = json.dumps([system, [asdict(m) for m in messages]], ensure_ascii=False)
    return hashlib.sha256(conversation.encode("utf-8")).hexdigest()


class RecordingLLM:
    """Passes calls on to a real model and saves every answer, so a run can be replayed for free."""

    def __init__(self, inner: LLM, path: Path):
        self.inner, self.path = inner, Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def complete(self, system: str, messages: Sequence[Message]) -> Reply:
        reply = self.inner.complete(system, messages)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"key": _key(system, messages), "reply": asdict(reply)}) + "\n")
        return reply


class ReplayLLM:
    """Answers from a recording; a question that was never recorded is an error, not a guess."""

    def __init__(self, path: Path, model: str = ""):
        """`model` keeps only that model's answers (a recording may hold several models)."""
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        replies = ((r["key"], Reply(**r["reply"])) for r in map(json.loads, lines) if r)
        wanted = _model_name(model)
        self.answers = {k: r for k, r in replies if not wanted or _model_name(r.model) == wanted}

    def complete(self, system: str, messages: Sequence[Message]) -> Reply:
        reply = self.answers.get(_key(system, messages))
        if reply is None:
            raise LLMError("this question is not in the recording")
        return reply


class CachedLLM(RecordingLLM):
    """Answers a question from the recording if it was asked before, otherwise asks the model and
    records it: only new questions spend quota. Runs are deterministic, so a run cut off by the
    provider resumes exactly where it stopped. A replayed answer keeps its real cost (the run
    reports what it costs as a whole); `hits` counts the answers that were not asked again."""

    def __init__(self, inner: LLM, path: Path):
        super().__init__(inner, path)
        # only this model's own answers: another model's would silently corrupt a comparison
        model = getattr(inner, "model", "")
        self.known = ReplayLLM(self.path, model).answers if self.path.exists() else {}
        self.hits = 0

    def complete(self, system: str, messages: Sequence[Message]) -> Reply:
        key = _key(system, messages)
        if key in self.known:
            self.hits += 1
            return self.known[key]
        self.known[key] = reply = super().complete(system, messages)
        return reply


@dataclass
class TokenBudget:
    """Tokens one job may spend (shared by all the models it creates)."""

    limit: int
    spent: int = 0


class BudgetLLM:
    """Stops asking the model once a token budget is spent, so the rest of the provider's daily
    allowance stays free for other work (the live site shares it). It stops like a used-up daily
    limit (LLMQuotaExhausted): an evaluation ends cleanly and the same command continues later.
    Only real calls count: put it inside a cache, so replayed answers cost nothing."""

    def __init__(self, inner: LLM, budget: TokenBudget):
        self.inner, self.budget = inner, budget
        self.model = getattr(inner, "model", "")

    def complete(self, system: str, messages: Sequence[Message]) -> Reply:
        if self.budget.spent >= self.budget.limit:
            raise LLMQuotaExhausted(f"this job's token budget ({self.budget.limit:,}) is spent")
        reply = self.inner.complete(system, messages)
        self.budget.spent += reply.input_tokens + reply.output_tokens
        return reply


def _model_name(name: str) -> str:
    return name.lower().removeprefix("models/")


def make_llm(settings: Settings | None = None) -> LLM:
    settings = settings or get_settings()
    if settings.llm_replay:
        return ReplayLLM(settings.llm_replay)
    if settings.llm_provider == "openai_compat":
        llm = OpenAICompatLLM(settings)
    elif settings.llm_provider == "anthropic":
        llm = AnthropicLLM(settings)
    else:
        return MockLLM(lambda system, messages: '{"note": "mock provider: configure LH_LLM_PROVIDER"}')
    if settings.llm_record:
        return (CachedLLM if settings.llm_cache else RecordingLLM)(llm, settings.llm_record)
    return llm
