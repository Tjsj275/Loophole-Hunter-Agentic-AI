"""The public demo: every example it offers must replay to its end from the shipped recording.

A recording stops replaying as soon as one question differs from the recorded one (a prompt change,
a different clock, a changed gate). This test catches that before a deploy, not a visitor."""

import shutil
from pathlib import Path

import pytest
import yaml

from lh.core.settings import PROJECT_ROOT, get_settings
from lh.core.vocab import RunStatus
from lh.llm.client import ReplayLLM
from lh.workflow.engine import Workflow

DEMO = PROJECT_ROOT / "demo"
RECORDED = [e for e in yaml.safe_load((DEMO / "requests.yaml").read_text("utf-8")) if e.get("recorded")]


@pytest.mark.parametrize("example", RECORDED, ids=[e["title"][:30] for e in RECORDED])
def test_every_recorded_example_replays_to_its_end(example, world_files, tmp_path):
    production = tmp_path / "production"
    shutil.copytree(get_settings().world_dir / "configs", production)
    llm = ReplayLLM(DEMO / "recording.jsonl")  # as the deployed demo does: Dockerfile LH_LLM_REPLAY
    flow = Workflow(llm, production, world_files.db, tmp_path / "state", secret=b"k" * 32)
    run = flow.start(example["request"])
    if run.waiting_for == "invariants":  # the web app offers every drafted rule, all ticked
        rules = [i["id"] for i in run.data["draft_invariants"]]
        run = flow.resume(run.run_id, {"by": "EMP-1", "approve": rules})
    assert not any("not in the recording" in note for note in run.notes), run.notes
    assert run.status != RunStatus.FAILED
    if run.waiting_for == "approval":  # the approval step works too: execute, then verify
        run = flow.resume(run.run_id, {"by": "EMP-1", "verdict": "approve"})
        assert run.data["package"]["status"] == "EXECUTED" and run.data["verification"]["still_open"] == []


def test_the_recording_holds_no_secrets():
    text = (DEMO / "recording.jsonl").read_text("utf-8")
    assert "org_" not in text and "gsk_" not in text and "AIza" not in text
    assert Path(DEMO / "recording.jsonl").stat().st_size < 2_000_000
