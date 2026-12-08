"""The API: runs start in the background, pause for people, and refuse decisions they may not make."""

import sqlite3
import time
from contextlib import closing

import pytest
import yaml
from evalkit import ground_truth as gt
from evalkit.harness import load_scenarios
from evalkit.reference_agent import reference_llm
from fastapi.testclient import TestClient

from lh.api.app import create_app
from lh.llm.client import LLMQuotaExhausted, LLMUnavailable, MockLLM
from lh.workflow.engine import Workflow

SC01 = load_scenarios(["SC-01"])[0]
KEY = {"X-API-Key": "secret"}


@pytest.fixture
def api(world_files, tmp_path):
    production = gt.build_state("S0", tmp_path / "production")
    with closing(sqlite3.connect(f"{world_files.db.as_uri()}?mode=ro", uri=True)) as conn:
        llm = reference_llm(SC01, conn, world_files.labels["orders"])
    flow = Workflow(llm, production, world_files.db, tmp_path / "state", fuzz_scenarios=20)
    with TestClient(create_app(flow, api_key="secret")) as client:
        yield client, production


def settled(client, run_id, seconds=300):
    """Wait until the background work stops: finished, or paused for a person."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        run = client.get(f"/runs/{run_id}", headers=KEY).json()
        if run["status"] != "RUNNING" or run["waiting_for"]:
            return run
        time.sleep(0.2)
    raise AssertionError(f"{run_id} still running")


def test_a_change_is_red_teamed_signed_off_approved_and_executed(api):
    client, production = api
    started = client.post("/runs", json={"request": SC01["prompt"]}, headers=KEY)
    assert started.status_code == 202  # answered at once; the work goes on in the background
    run_id = started.json()["run_id"]

    run = settled(client, run_id)
    assert run["waiting_for"] == "invariants"
    offered = [i["id"] for i in run["data"]["draft_invariants"]]
    assert client.post(f"/runs/{run_id}/decision", json={"by": "EMP-1", "approve": offered},
                       headers=KEY).status_code == 202  # fmt: skip

    run = settled(client, run_id)
    assert run["status"] == "AWAITING_APPROVAL" and run["data"]["package"]["status"] != "EXECUTED"
    before = (production / "refund_service.yaml").read_text(encoding="utf-8")

    refused = client.post(f"/runs/{run_id}/decision", json={"by": "EMP-7", "verdict": "approve"}, headers=KEY)
    assert refused.status_code == 409  # the procurement head may not approve refund rules
    assert settled(client, run_id)["status"] == "AWAITING_APPROVAL"
    assert (production / "refund_service.yaml").read_text(encoding="utf-8") == before  # nothing changed

    client.post(f"/runs/{run_id}/decision", json={"by": "EMP-1", "verdict": "approve"}, headers=KEY)
    run = settled(client, run_id)
    assert run["data"]["package"]["status"] == "EXECUTED" and run["status"] == "COMPLETED"
    settings = yaml.safe_load((production / "refund_service.yaml").read_text(encoding="utf-8"))
    assert settings["SELF_SERVICE_REFUND_MAX"] == 10000  # the approved change reached production

    events = [e["event"] for e in client.get(f"/runs/{run_id}/audit", headers=KEY).json()]
    assert events[0] == "run_started" and "package_approved" in events
    assert client.get("/audit/verify", headers=KEY).json() == {"intact": True, "problem": None}
    assert [r["run_id"] for r in client.get("/runs", headers=KEY).json()] == [run_id]


def test_without_the_key_nothing_but_health_answers(api):
    client, _ = api
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/runs").status_code == 401
    assert client.get("/runs", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/runs", json={"request": "hello there"}).status_code == 401


def test_unknown_runs_and_malformed_decisions_are_refused(api):
    client, _ = api
    assert client.get("/runs/RUN-NOPE", headers=KEY).status_code == 404
    assert client.post("/runs/RUN-NOPE/decision", json={"by": "EMP-1"}, headers=KEY).status_code == 404
    run_id = client.post("/runs", json={"request": SC01["prompt"]}, headers=KEY).json()["run_id"]
    settled(client, run_id)
    bad = client.post(f"/runs/{run_id}/decision", json={"by": "anyone", "approve": ["INV-R1"]}, headers=KEY)
    assert bad.status_code == 422  # not an employee id


def test_a_crash_outside_the_steps_marks_the_run_failed(world_files, tmp_path):
    production = gt.build_state("S0", tmp_path / "production")
    llm = MockLLM(lambda system, messages: (_ for _ in ()).throw(KeyError("boom")))
    flow = Workflow(llm, production, world_files.db, tmp_path / "state", fuzz_scenarios=20)
    with TestClient(create_app(flow)) as client:  # no key configured: open, as on a laptop
        run_id = client.post("/runs", json={"request": "check the refund limits"}).json()["run_id"]
        run = settled(client, run_id)
    assert run["status"] == "FAILED" and "KeyError" in run["notes"][-1]


def test_in_demo_mode_every_run_starts_from_the_original_company(world_files, tmp_path, monkeypatch):
    """Replayed answers fit only the company they were recorded in: an earlier visitor's approved
    change must not leak into the next run (seen in the first Docker test)."""
    from lh.core.settings import get_settings

    monkeypatch.setenv("LH_DEMO", "true")
    get_settings.cache_clear()
    production = tmp_path / "production"
    production.mkdir()
    (production / "refund_service.yaml").write_text("changed by an earlier visitor\n", encoding="utf-8")
    abstain = MockLLM(lambda s, m: '{"intent": "abstain", "reason": "no"}')
    flow = Workflow(abstain, gt.build_state("S0", tmp_path / "p0"), world_files.db, tmp_path / "state")
    flow.production = production
    with TestClient(create_app(flow)) as client:
        settled(client, client.post("/runs", json={"request": "anything at all"}).json()["run_id"])
    original = (get_settings().world_dir / "configs" / "refund_service.yaml").read_text(encoding="utf-8")
    assert (production / "refund_service.yaml").read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("problem", "shown"),
    [
        (LLMQuotaExhausted("HTTP 429: tokens per day"), "free daily limit is used up"),
        (LLMUnavailable("HTTP 503: high demand"), "provider is not answering"),
    ],
)
def test_a_provider_problem_is_explained_in_plain_words(world_files, tmp_path, problem, shown):
    production = gt.build_state("S0", tmp_path / "production")
    llm = MockLLM(lambda system, messages: (_ for _ in ()).throw(problem))
    flow = Workflow(llm, production, world_files.db, tmp_path / "state", fuzz_scenarios=20)
    with TestClient(create_app(flow)) as client:
        run_id = client.post("/runs", json={"request": "check the refund limits"}).json()["run_id"]
        run = settled(client, run_id)
    assert run["status"] == "PARTIAL" and shown in run["notes"][-1]  # nothing executed


@pytest.mark.parametrize(
    ("variables", "live"),
    [
        ({"LH_LLM_PROVIDER": "openai_compat", "LH_LLM_REPLAY": "demo/recording.jsonl"}, False),  # demo
        ({"LH_LLM_PROVIDER": "openai_compat"}, True),  # a key was added: start.sh drops the replay
        ({}, False),  # the mock model
    ],
)
def test_health_says_whether_a_real_model_answers(world_files, tmp_path, monkeypatch, variables, live):
    from lh.core.settings import get_settings

    for name in ("LH_LLM_PROVIDER", "LH_LLM_REPLAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LH_LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("LH_LLM_MODEL", "some-model")
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    flow = Workflow(MockLLM([]), gt.build_state("S0", tmp_path / "p"), world_files.db, tmp_path / "state")
    with TestClient(create_app(flow)) as client:
        assert client.get("/health").json()["live"] is live
    get_settings.cache_clear()
