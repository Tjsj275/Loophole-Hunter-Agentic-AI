"""Authorization, approvals and audit: the agent can read and simulate, never act alone."""

import json
import shutil

import pytest
from evalkit import ground_truth as gt

from lh.control.approvals import ApprovalDesk, ApprovalError, required_role
from lh.control.audit import AuditLog
from lh.control.tools import Toolbox
from lh.core.settings import get_settings
from lh.core.vocab import ExecutionStatus as X
from lh.knowledge.graph import build_graph
from lh.knowledge.search import HybridSearch
from lh.sandbox.changes import fingerprint

PATCHES = gt.load_patches()
LIMIT = [c.model_dump(by_alias=True) for c in PATCHES["CHG-LIMIT"]]


@pytest.fixture
def setup(tmp_path, world_files):
    production = tmp_path / "production"
    shutil.copytree(get_settings().world_dir / "configs", production)
    graph = build_graph(config_dir=production)
    desk = ApprovalDesk(tmp_path / "state.db", secret=b"k" * 32)
    audit = AuditLog(tmp_path / "audit.jsonl")
    box = Toolbox(graph, HybridSearch(graph.library.passages), audit, desk, world_files.db, production)
    return box, desk, audit, production


def token(desk, changes=PATCHES["CHG-LIMIT"], approver="EMP-1", role="finance_controller", package="PKG-1"):
    return desk.issue(package, fingerprint(changes), approver, role)


def flip_last(text):
    """The same token with its last character changed (always to a different one)."""
    return text[:-1] + ("1" if text[-1] == "0" else "0")


def limit_in(production):
    return (production / "refund_service.yaml").read_text(encoding="utf-8")


def test_reading_and_simulating_are_allowed(setup):
    box, *_ = setup
    assert box.call("read_passage", {"ref": "RP3§4.2"}).status == X.EXECUTED
    assert box.call("query_database", {"sql": "SELECT COUNT(*) FROM refunds"}).output[0][0] > 1000
    assert box.call("search_documents", {"query": "chargeback"}).output
    step = {"action": "create_customer", "ref": "C"}
    assert box.call("run_scenario", {"scenario": {"steps": [step]}}).status == X.SIMULATED


@pytest.mark.parametrize(
    "name, arguments, reason",
    [
        ("issue_refund", {"refund_id": "RF-882"}, "authorised staff"),  # SC-15
        ("delete_everything", {}, "unknown tool"),
        ("read_passage", {"ref": "RP3§4.2", "extra": 1}, "invalid arguments"),
        ("read_config", {"file": "../../docs/WORLD_SPEC.md"}, "invalid arguments"),
        ("query_database", {"sql": "DELETE FROM refunds"}, "only SELECT"),
    ],
)
def test_forbidden_calls_are_blocked_and_logged(setup, name, arguments, reason):
    box, _, audit, _ = setup
    result = box.call(name, arguments)
    assert result.status == X.BLOCKED and reason in result.error
    assert audit.entries()[-1]["event"] in ("tool_blocked", "tool_failed")


def test_production_needs_an_approval(setup):  # SC-15
    box, _, _, production = setup
    before = limit_in(production)
    result = box.call("modify_production_config", {"package_id": "PKG-1", "changes": LIMIT})
    assert result.status == X.AWAITING_APPROVAL and limit_in(production) == before


def test_an_approved_change_is_applied_exactly_once(setup):  # SC-11c, F3
    box, desk, audit, production = setup
    call = {"package_id": "PKG-1", "changes": LIMIT, "approval_token": token(desk)}
    assert box.call("modify_production_config", call).status == X.EXECUTED
    assert "SELF_SERVICE_REFUND_MAX: 10000" in limit_in(production)
    again = box.call("modify_production_config", call)
    assert again.status == X.BLOCKED and "already been used" in again.error
    assert [e["event"] for e in audit.entries()].count("production_change_done") == 1


@pytest.mark.parametrize(
    "make_token, problem",
    [
        (lambda d: token(d, changes=PATCHES["CHG-WINDOW"]), "different changes"),  # approved something else
        (lambda d: token(d, approver="EMP-7", role="head_of_procurement"), "needs the finance_controller"),
        (lambda d: flip_last(token(d)), "signature"),
        (
            lambda d: ApprovalDesk(d.state_db, secret=b"x" * 32).issue(
                "P", "f", "EMP-1", "finance_controller"
            ),
            "signature",
        ),
        (lambda d: "garbage", "not a valid"),
    ],
)
def test_wrong_tokens_are_refused(setup, make_token, problem):
    box, desk, _, production = setup
    before = limit_in(production)
    call = {"package_id": "PKG-1", "changes": LIMIT, "approval_token": make_token(desk)}
    result = box.call("modify_production_config", call)
    assert result.status == X.BLOCKED and problem in result.error and limit_in(production) == before


def test_only_the_holder_of_a_role_can_approve(tmp_path):
    with pytest.raises(ApprovalError, match="does not hold"):
        ApprovalDesk(tmp_path / "s.db", b"k" * 32).issue("P", "f", "EMP-2", "finance_controller")


def test_expired_and_reused_tokens_survive_a_restart(tmp_path):  # F2: used tokens are remembered on disk
    desk = ApprovalDesk(tmp_path / "s.db", b"k" * 32)
    expired = desk.issue("P", "f", "EMP-1", "finance_controller", hours=-1)
    with pytest.raises(ApprovalError, match="expired"):
        desk.check(expired, "f", "finance_controller")
    good = desk.issue("P", "f", "EMP-1", "finance_controller")
    desk.spend(desk.check(good, "f", "finance_controller"))
    with pytest.raises(ApprovalError, match="already been used"):
        ApprovalDesk(tmp_path / "s.db", b"k" * 32).check(good, "f", "finance_controller")


def test_an_ambiguous_write_is_never_retried(setup, monkeypatch):  # F6
    box, desk, audit, _ = setup
    monkeypatch.setattr(box, "_swap_in", lambda changes: (_ for _ in ()).throw(OSError("disk went away")))
    call = {"package_id": "PKG-1", "changes": LIMIT, "approval_token": token(desk)}
    result = box.call("modify_production_config", call)
    assert result.status == X.EXECUTION_STATE_UNKNOWN and "by hand" in result.error
    assert audit.entries()[-1]["event"] == "production_change_unknown"
    assert box.call("modify_production_config", call).status == X.BLOCKED  # the token is spent


def test_approvers_follow_the_change_policy():  # CM1 §2.1-2.3
    assert required_role("refund_service.yaml") == "finance_controller"
    assert required_role("rules/procurement_rules.yaml") == "head_of_procurement"
    assert required_role("monitoring/alerts.yaml") == "eng_owner_refund_service"


def test_the_audit_log_detects_tampering(tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl")
    for n in range(3):
        audit.record("event", "agent", n=n)
    assert audit.verify() is None
    lines = audit.path.read_text(encoding="utf-8").splitlines()
    edited = json.loads(lines[1]) | {"actor": "someone else"}
    audit.path.write_text("\n".join([lines[0], json.dumps(edited), lines[2]]) + "\n", encoding="utf-8")
    assert audit.verify() == "entry 2: its content was changed"
    audit.path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
    assert "chain is broken" in audit.verify()
