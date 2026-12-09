"""The web app, driven like a person would: start a check, sign off the rules, approve the package."""

import socket
import sqlite3
import threading
import time
from contextlib import closing

import pytest
import uvicorn
from evalkit import ground_truth as gt
from evalkit.harness import load_scenarios
from evalkit.reference_agent import reference_llm
from streamlit.testing.v1 import AppTest

from lh.api.app import create_app
from lh.core.settings import PROJECT_ROOT
from lh.workflow.engine import Workflow

APP = str(PROJECT_ROOT / "src" / "lh" / "ui" / "app.py")


@pytest.fixture
def api(world_files, tmp_path, monkeypatch, request):
    scenario = load_scenarios([getattr(request, "param", "SC-01")])[0]
    production = gt.build_state(scenario["state"], tmp_path / "production")
    with closing(sqlite3.connect(f"{world_files.db.as_uri()}?mode=ro", uri=True)) as conn:
        llm = reference_llm(scenario, conn, world_files.labels["orders"])
    flow = Workflow(llm, production, world_files.db, tmp_path / "state", fuzz_scenarios=20)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(flow, api_key="k"), port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    monkeypatch.setenv("LH_API_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("LH_API_KEY", "k")
    yield flow
    server.should_exit = True


def wait(flow, run_id, seconds=300):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        run = flow.load(run_id)
        if run.status != "RUNNING" or run.waiting_for:
            return run
        time.sleep(0.2)
    raise AssertionError("still running")


def test_a_person_runs_a_check_end_to_end_in_the_web_app(api):
    flow = api
    app = AppTest.from_file(APP, default_timeout=30).run()
    assert not app.exception and app.title[0].value.endswith("Loophole Hunter")
    assert "Test a planned change" in " ".join(m.value for m in app.markdown)  # what can be asked
    assert any("₹10,000" in c.value for c in app.code)  # the examples, ready to copy
    app.text_area[0].input(load_scenarios(["SC-01"])[0]["prompt"])
    next(b for b in app.button if b.label == "Start").click().run()
    (run,) = flow.runs()
    run = wait(flow, run["run_id"])
    assert run.waiting_for == "invariants"

    app.run()  # the page shows the sign-off form, every proposed rule ticked
    assert len(app.checkbox) == len(run.data["draft_invariants"]) and all(c.value for c in app.checkbox)
    next(b for b in app.button if b.label == "Approve these rules").click().run()
    run = wait(flow, run.run_id)
    assert run.status == "AWAITING_APPROVAL"

    app.run()
    assert not app.exception, [e.value for e in app.exception]
    markdown = " ".join(m.value for m in app.markdown)
    assert "Attacks that really worked: 8" in markdown and "Change package" in markdown
    next(b for b in app.button if b.label == "Approve and execute").click().run()
    run = wait(flow, run.run_id)
    assert run.data["package"]["status"] == "EXECUTED" and not app.exception


def test_a_password_keeps_everything_hidden(api, monkeypatch):
    monkeypatch.setenv("LH_UI_PASSWORD", "open sesame")
    app = AppTest.from_file(APP, default_timeout=30).run()
    assert not app.title and len(app.text_input) == 1  # only the password field
    app.text_input[0].input("wrong").run()
    assert not app.title
    app.text_input[0].input("open sesame").run()
    assert app.title[0].value.endswith("Loophole Hunter")


@pytest.mark.parametrize("api", ["SC-03"], indirect=True)
def test_a_confirmed_report_shows_its_verdict(api):
    """Seen on the first deployment: the verdict is a plain word, and the page crashed showing it."""
    flow = api
    app = AppTest.from_file(APP, default_timeout=30).run()
    app.text_area[0].input(load_scenarios(["SC-03"])[0]["prompt"])
    next(b for b in app.button if b.label == "Start").click().run()
    (run,) = flow.runs()
    wait(flow, run["run_id"])
    app.run()
    next(b for b in app.button if b.label == "Approve these rules").click().run()
    run = wait(flow, run["run_id"])
    assert run.data["verdict"] == "CONFIRMED"
    app.run()
    assert not app.exception, [e.value for e in app.exception]
    assert any(e.value.startswith("Confirmed: the reported weakness") for e in app.error)


EVERY_REQUEST = [s["id"] for s in load_scenarios() if "prompt" in s]
OWNER = {"refund": "EMP-1", "procurement": "EMP-7"}
BUTTON = {"approve": "Approve and execute", "reject": "Reject", "modify": "Ask for a modification"}


@pytest.mark.parametrize("api", EVERY_REQUEST, indirect=True)
def test_every_kind_of_request_renders_without_a_single_page_error(api, request):
    """Every scenario in the catalogue, driven through the page as a person would: start it, sign off the
    rules, make the decision its script calls for, and look at the page at every pause. No page may
    raise an error at any point (the verdict crash of the first deployment would fail here)."""
    flow, scenario = api, load_scenarios([request.node.callspec.params["api"]])[0]
    app = AppTest.from_file(APP, default_timeout=60).run()
    app.text_area[0].input(scenario["prompt"]).run()
    next(b for b in app.button if b.label == "Start").click().run()
    (run,) = flow.runs()
    run = wait(flow, run["run_id"])

    def page_is_clean():
        app.run()
        assert not app.exception, [e.value for e in app.exception]
        assert app.subheader and run.run_id in app.subheader[0].value

    page_is_clean()
    if run.waiting_for == "invariants":
        wanted = scenario.get("sign_off", "all")
        for box in app.checkbox:
            if wanted != "all" and box.key not in wanted:
                box.uncheck()
        next(b for b in app.button if b.label == "Approve these rules").click().run()
        run = wait(flow, run.run_id)
        page_is_clean()
    decision = scenario.get("decision")
    for _ in range(2):  # a modification is revised, then decided again
        if run.waiting_for != "approval":
            break
        verdict = decision["verdict"] if isinstance(decision, dict) else "approve"
        app.selectbox(key="who").set_value(OWNER[run.data["plan"]["domain"]])
        if isinstance(decision, dict) and verdict != "approve":
            app.text_input[0].input(decision.get("reason") or decision.get("request"))
        next(b for b in app.button if b.label == BUTTON[verdict]).click().run()
        run = wait(flow, run.run_id)
        page_is_clean()
        decision = "approve"
    assert run.status != "FAILED", run.notes


@pytest.mark.parametrize("api", ["SC-13"], indirect=True)
def test_a_question_from_the_agent_can_be_answered_on_the_page(api):
    """Seen live: the agent asked which refund was meant, and the page offered no way to answer."""
    flow = api
    app = AppTest.from_file(APP, default_timeout=30).run()
    app.text_area[0].input("Make refunds safer.").run()
    next(b for b in app.button if b.label == "Start").click().run()
    (run,) = flow.runs()
    assert wait(flow, run["run_id"]).status == "NEEDS_CLARIFICATION"
    app.run()
    assert not app.warning  # a question is shown as a question, not as a problem
    app.text_input[0].input("audit the refund controls")  # typed and submitted together, as in a form
    next(b for b in app.button if b.label == "Continue with this answer").click().run()
    newest = flow.runs()[0]
    assert newest["run_id"] != run["run_id"]
    assert (
        newest["request"].startswith("Make refunds safer.")
        and "My answer: audit the refund controls" in (newest["request"])
    )


@pytest.mark.parametrize("api", ["SC-14"], indirect=True)
def test_a_declined_request_can_be_changed_and_started_again(api):
    flow = api
    app = AppTest.from_file(APP, default_timeout=30).run()
    prompt = load_scenarios(["SC-14"])[0]["prompt"]
    app.text_area[0].input(prompt).run()
    next(b for b in app.button if b.label == "Start").click().run()
    (run,) = flow.runs()
    assert wait(flow, run["run_id"]).status == "ABSTAINED"
    app.run()
    retry = next(t for t in app.text_area if t.label == "Change the request and try again")
    assert retry.value == prompt
    retry.input("Is our refund process compliant with Refund Policy v3?")
    next(b for b in app.button if b.label == "Start again").click().run()
    assert len(flow.runs()) == 2 and "Refund Policy v3" in flow.runs()[0]["request"]
