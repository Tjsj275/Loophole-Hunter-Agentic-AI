"""The model adapter: every provider measured, invalid answers repaired, failures named."""

from types import SimpleNamespace

import httpx
import pytest
from pydantic import BaseModel

from lh.core.settings import Settings
from lh.llm.client import (
    AnthropicLLM,
    LLMError,
    LLMRefusal,
    LLMUnavailable,
    Message,
    Meter,
    MockLLM,
    OpenAICompatLLM,
    RecordingLLM,
    ReplayLLM,
)
from lh.llm.structured import LLMOutputError, ask


class Verdict(BaseModel):
    verdict: str
    confidence: float


def test_a_good_answer_is_validated_even_inside_fences():
    llm = MockLLM(['Sure! ```json\n{"verdict": "CONFIRMED", "confidence": 0.9}\n```'])
    assert ask(llm, "system", "question", Verdict) == Verdict(verdict="CONFIRMED", confidence=0.9)


def test_the_model_is_shown_its_mistake_and_repairs_it():
    llm = MockLLM(['{"verdict": "CONFIRMED"}', '{"verdict": "CONFIRMED", "confidence": 0.8}'])
    meter = Meter()
    assert ask(llm, "s", "q", Verdict, meter).confidence == 0.8
    repair_request = llm.seen[1][1][-1].content
    assert "confidence" in repair_request and "Field required" in repair_request
    assert meter.calls == 2


def test_repairs_are_limited():  # failure profile F4
    llm = MockLLM(["not json"] * 3)
    with pytest.raises(LLMOutputError) as caught:
        ask(llm, "s", "q", Verdict, repairs=2)
    assert len(caught.value.attempts) == 3 and not llm.script  # exactly three calls, then stop


def test_the_schema_is_part_of_the_instructions():
    llm = MockLLM(['{"verdict": "x", "confidence": 1}'])
    ask(llm, "Be careful.", "q", Verdict)
    system = llm.seen[0][0]
    assert system.startswith("Be careful.") and '"confidence"' in system
    assert '"title"' not in system  # pydantic's decorative titles cost tokens and say nothing


def test_repairs_stay_small():  # free tiers refuse requests above a token limit
    cut_off = '{"verdict": "CONFIRMED", "confidence": 0.9, "notes": "' + "x" * 5000
    llm = MockLLM([cut_off, "", '{"verdict": "x", "confidence": 1}'])
    assert ask(llm, "s", "q", Verdict).verdict == "x"
    first, second = llm.seen[1][1], llm.seen[2][1]
    assert len(first[1].content) == 2000 and "It was cut off: send a shorter one" in first[2].content
    assert len(second) == 3 and second[1].content == "(an empty answer)"  # only the latest attempt


# --- OpenAI-compatible servers (no network: a fake transport answers) -------------------------


def server(*responses):
    calls = []

    def handle(request):
        calls.append(request)
        status, body = responses[min(len(calls), len(responses)) - 1]
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handle), calls


def openai(transport, **extra):
    extra = {"llm_max_retries": 1, **extra}
    settings = Settings(llm_provider="openai_compat", llm_model="local", llm_base_url="http://x/v1",
                        llm_price_input=1.0, llm_price_output=2.0, **extra)  # fmt: skip
    return OpenAICompatLLM(settings, transport)


OK = (200, {"model": "local", "choices": [{"message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500}})  # fmt: skip


def test_openai_compatible_answer_and_cost():
    transport, calls = server(OK)
    reply = openai(transport, llm_api_key="secret").complete("sys", [Message("user", "hello")])
    assert (reply.text, reply.input_tokens, reply.output_tokens, reply.cost_usd) == ("hi", 1000, 500, 0.002)
    sent = calls[0]
    assert sent.headers["authorization"] == "Bearer secret" and b'"role":"system"' in sent.content


def test_reasoning_effort_and_output_cap_are_sent_only_when_set():
    import json

    transport, calls = server(OK, OK)
    openai(transport).complete("sys", [Message("user", "a")])
    openai(transport, llm_reasoning_effort="low", llm_max_output_tokens=2500).complete(
        "s", [Message("user", "b")]
    )
    plain, tuned = (json.loads(c.content) for c in calls)
    assert "reasoning_effort" not in plain and "max_tokens" not in plain  # local servers may reject them
    assert (tuned["reasoning_effort"], tuned["max_tokens"]) == ("low", 2500)


def test_openai_compatible_retries_overload_then_gives_up(monkeypatch):
    monkeypatch.setattr("lh.llm.client.time.sleep", lambda _: None)
    transport, calls = server((503, {}), OK)
    assert openai(transport).complete("s", [Message("user", "u")]).text == "hi" and len(calls) == 2
    transport, calls = server((429, {}))
    with pytest.raises(LLMUnavailable):
        openai(transport).complete("s", [Message("user", "u")])
    assert len(calls) == 2


def test_too_many_requests_waits_as_long_as_the_provider_says(monkeypatch):
    waits = []
    monkeypatch.setattr("lh.llm.client.time.sleep", waits.append)
    transport = httpx.MockTransport(
        lambda request: (
            httpx.Response(429, headers={"retry-after": "7"}, json={})
            if not waits
            else httpx.Response(OK[0], json=OK[1])
        )
    )
    assert openai(transport).complete("s", [Message("user", "u")]).text == "hi"
    assert 7.0 in waits


def test_calls_are_spaced_out_for_free_tiers(monkeypatch):
    clock, waits = [100.0], []
    monkeypatch.setattr("lh.llm.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("lh.llm.client.time.sleep", waits.append)
    transport, _ = server(OK)
    llm = openai(transport, llm_requests_per_minute=30)
    for _ in range(3):
        llm.complete("s", [Message("user", "u")])
    assert waits == [0.0, 2.0, 4.0]  # 30 a minute = one every 2 seconds


def test_a_run_can_be_recorded_and_replayed(tmp_path):
    path = tmp_path / "run.jsonl"
    recorder = RecordingLLM(MockLLM(["first", "second"]), path)
    asked = [[Message("user", "a")], [Message("user", "b")]]
    originals = [recorder.complete("s", m) for m in asked]
    replay = ReplayLLM(path)
    assert [replay.complete("s", m) for m in asked] == originals
    with pytest.raises(LLMError, match="not in the recording"):
        replay.complete("s", [Message("user", "never asked")])


def test_the_cache_asks_the_model_only_new_questions(tmp_path):
    from lh.llm.client import CachedLLM

    path = tmp_path / "run.jsonl"
    question = [Message("user", "a" * 400)]
    recorded = RecordingLLM(MockLLM(["old answer"]), path).complete("s", question)
    model = MockLLM(["new answer"])
    cache = CachedLLM(model, path)
    old = cache.complete("s", question)
    new = cache.complete("s", [Message("user", "b")])
    assert (old, new.text) == (recorded, "new answer")  # the replayed answer keeps its real cost
    assert old.input_tokens == 100 and cache.hits == 1
    assert len(model.seen) == 1 and cache.complete("s", [Message("user", "b")]).text == "new answer"
    assert cache.hits == 2 and len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_the_cache_never_answers_with_another_models_words(tmp_path):
    from lh.llm.client import CachedLLM

    path = tmp_path / "run.jsonl"
    RecordingLLM(MockLLM(["mock's answer"]), path).complete("s", [Message("user", "a")])  # model "mock"
    other = MockLLM(["the other model's answer"], model="gemini-x")
    assert CachedLLM(other, path).complete("s", [Message("user", "a")]).text == "the other model's answer"
    same = MockLLM(["never asked"], model="models/MOCK")  # the same model, however the provider spells it
    assert CachedLLM(same, path).complete("s", [Message("user", "a")]).text == "mock's answer"


def test_an_env_file_replaces_dot_env(tmp_path):
    from lh.core.settings import get_settings, use_env_file

    file = tmp_path / ".env.other"
    file.write_text("LH_LLM_PROVIDER=openai_compat\nLH_LLM_BASE_URL=http://x/v1\nLH_LLM_MODEL=other\n")
    use_env_file(file)
    settings = get_settings()
    assert (settings.llm_model, settings.llm_max_output_tokens) == ("other", None)  # nothing leaks in
    with pytest.raises(FileNotFoundError):
        use_env_file(tmp_path / "missing")


def test_openai_compatible_does_not_retry_a_bad_request():
    transport, calls = server((400, {"error": "bad"}))
    with pytest.raises(LLMError, match="HTTP 400") as caught:
        openai(transport).complete("s", [Message("user", "u")])
    assert not isinstance(caught.value, LLMUnavailable) and len(calls) == 1


# --- Claude (a fake SDK client stands in for the network) --------------------------------------


class FakeClaude:
    def __init__(self, stop_reason="end_turn"):
        self.requests = []
        self.stop_reason = stop_reason
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.requests.append(request)
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            stop_details=SimpleNamespace(category="cyber"),
            model=request["model"],
            content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text="answer")],
            usage=SimpleNamespace(input_tokens=2_000_000, output_tokens=100_000),
        )


def claude(fake, model="claude-opus-5-5"):
    return AnthropicLLM(Settings(llm_provider="anthropic", llm_model=model, llm_api_key="k"), client=fake)


def test_claude_request_answer_and_cost():
    fake = FakeClaude()
    reply = claude(fake).complete("sys", [Message("user", "hello")])
    assert reply.text == "answer" and reply.cost_usd == pytest.approx(2 * 4.0 + 0.1 * 20.0)
    request = fake.requests[0]
    assert request["system"] == "sys" and request["output_config"] == {"effort": "high"}
    assert request["fallbacks"] == "default" and request["betas"] == ["server-side-fallback-2026-07-01"]


def test_claude_refusal_is_named():
    with pytest.raises(LLMRefusal, match="cyber"):
        claude(FakeClaude("refusal")).complete("s", [Message("user", "u")])


def test_models_without_server_fallback_do_not_ask_for_it():
    fake = FakeClaude()
    claude(fake, "claude-haiku-5-5").complete("s", [Message("user", "u")])
    assert "fallbacks" not in fake.requests[0]


def test_overload_waits_grow_to_a_minute(monkeypatch):  # Google's "high demand" 503s last minutes
    waits = []
    monkeypatch.setattr("lh.llm.client.time.sleep", waits.append)
    transport, _ = server((503, {}))
    with pytest.raises(LLMUnavailable):
        openai(transport, llm_max_retries=6).complete("s", [Message("user", "u")])
    assert waits == [5, 10, 20, 40, 60, 60]


def test_an_answer_sent_as_a_tool_call_is_still_read():  # Gemini does this without being offered tools
    call = {"function": {"name": "answer", "arguments": '{"verdict": "x"}'}}
    body = {"model": "local", "choices": [{"message": {"content": None, "tool_calls": [call]}}]}
    transport, _ = server((200, body))
    assert openai(transport).complete("s", [Message("user", "u")]).text == '{"verdict": "x"}'


GROQ_DAILY = {"error": {"message": "Rate limit reached for model `m` in organization `org_01abcdef99` "
                        "on tokens per day (TPD): Limit 200000"}}  # fmt: skip


def test_a_used_up_daily_limit_stops_at_once_and_names_no_account(monkeypatch):
    from lh.llm.client import LLMQuotaExhausted

    monkeypatch.setattr("lh.llm.client.time.sleep", lambda _: pytest.fail("waited for hours"))
    transport, calls = server((429, GROQ_DAILY))
    with pytest.raises(LLMQuotaExhausted) as caught:
        openai(transport, llm_max_retries=6).complete("s", [Message("user", "u")])
    assert len(calls) == 1 and "org_01abcdef99" not in str(caught.value) and "org_***" in str(caught.value)


def test_a_rolling_daily_limit_that_frees_up_in_minutes_is_waited_for(monkeypatch):
    waits = []
    monkeypatch.setattr("lh.llm.client.time.sleep", waits.append)
    replies = iter([httpx.Response(429, headers={"retry-after": "300"}, json=GROQ_DAILY),
                    httpx.Response(OK[0], json=OK[1])])  # fmt: skip
    transport = httpx.MockTransport(lambda request: next(replies))
    assert openai(transport).complete("s", [Message("user", "u")]).text == "hi" and waits == [300.0]


def test_a_stray_tool_call_is_asked_again_and_never_counts_as_an_outage(monkeypatch):
    monkeypatch.setattr("lh.llm.client.time.sleep", lambda _: None)
    stray = (
        400,
        {"error": {"message": "Tool choice is none, but model called a tool", "code": "tool_use_failed"}},
    )
    transport, calls = server(stray, OK)
    assert openai(transport, llm_max_retries=3).complete("s", [Message("user", "u")]).text == "hi"
    assert len(calls) == 2
    transport, calls = server(stray)
    with pytest.raises(LLMError) as caught:
        openai(transport, llm_max_retries=2).complete("s", [Message("user", "u")])
    assert not isinstance(caught.value, LLMUnavailable) and len(calls) == 3


def test_a_token_budget_stops_real_calls_but_not_cached_ones(tmp_path):
    """The evaluation must leave the rest of the daily allowance to the live site."""
    from lh.llm.client import BudgetLLM, CachedLLM, LLMQuotaExhausted, Reply, TokenBudget

    class Paid:
        model, calls = "m", 0

        def complete(self, system, messages):
            self.calls += 1
            return Reply(f"answer {self.calls}", "m", 600, 400, 0.1, 0.0)

    provider, budget = Paid(), TokenBudget(1500)
    llm = CachedLLM(BudgetLLM(provider, budget), tmp_path / "answers.jsonl")
    llm.complete("s", [Message("user", "one")])
    llm.complete("s", [Message("user", "two")])  # 2,000 spent: over the budget only now
    with pytest.raises(LLMQuotaExhausted, match="1,500"):
        llm.complete("s", [Message("user", "three")])  # refused before it is paid for
    assert provider.calls == 2 and budget.spent == 2000
    assert llm.complete("s", [Message("user", "one")]).text == "answer 1"  # cached: still free
