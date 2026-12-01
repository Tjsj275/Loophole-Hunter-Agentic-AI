"""The knowledge graph matches WORLD_SPEC §18: edges, impact, conflicts, gaps."""

import ast

import pytest
from evalkit import ground_truth as gt

from lh.core.settings import get_settings
from lh.knowledge.analysis import analyse_changes, find_conflicts, missing_implementations
from lh.knowledge.graph import affected_nodes, build_graph

GRAPH = build_graph()
KEY = "config:refund_service.yaml#SELF_SERVICE_REFUND_MAX"
IDEMPOTENCY = "config:refund_service.yaml#IDEMPOTENCY_ENFORCED"
LIMIT_TESTS = "test:tests/test_refund_limits.py::"
PATCHES = gt.load_patches()

EXPECTED_EDGES = [  # §18.3, without the computed CONFLICTS_WITH rows
    ("policy:RP3§4.2", "DEFINES", KEY, "explicit"),
    ("policy:RP2§4.2", "DEFINES", KEY, "explicit"),
    ("policy:RP3", "SUPERSEDES", "policy:RP2", "explicit"),
    ("policy:RP3§4.2", "DEPENDS_ON", "policy:RP3§1.3", "extracted"),
    ("code:services/refund_service.py", "DEPENDS_ON", KEY, "extracted"),
    ("api:POST /v1/refunds", "DEPENDS_ON", "code:services/refund_service.py", "explicit"),
    ("code:services/refund_service.py", "IMPLEMENTS", "service:refund-service", "explicit"),
    (KEY, "VALIDATED_BY", LIMIT_TESTS + "test_accepts_amount_at_limit", "extracted"),
    (KEY, "VALIDATED_BY", LIMIT_TESTS + "test_rejects_amount_above_limit", "extracted"),
    (KEY, "DOCUMENTED_BY", "doc:SM§7", "extracted"),
    (KEY, "DOCUMENTED_BY", "doc:SOP-RE§2", "extracted"),
    (KEY, "DOCUMENTED_BY", "doc:API-R§3", "extracted"),
    ("config:alerts.yaml#refund_near_limit", "DEPENDS_ON", KEY, "extracted"),
    (KEY, "MENTIONED_IN", "record:MN-0922", "extracted"),
    (KEY, "MENTIONED_IN", "record:MN-1110", "extracted"),
]
MUST_UPDATE = {
    "doc:SM§7",
    LIMIT_TESTS + "test_rejects_amount_above_limit",
    "config:alerts.yaml#refund_near_limit",
}
REVIEW = {  # §18.4
    "code:services/refund_service.py", "api:POST /v1/refunds", "service:refund-service", "policy:RP3§4.2",
    "policy:RP2§4.2", "policy:RP3§1.3", "doc:API-R§3", "doc:SOP-RE§2",
    LIMIT_TESTS + "test_accepts_amount_at_limit",
}  # fmt: skip


@pytest.mark.parametrize("source, kind, target, origin", EXPECTED_EDGES)
def test_expected_edges_exist(source, kind, target, origin):
    (edge,) = GRAPH.find(source, kind, target)
    assert edge.origin == origin and edge.evidence


def test_no_other_edges_touch_the_key():
    touching = {(e.source, e.type, e.target) for e in GRAPH.edges if KEY in (e.source, e.target)}
    assert touching == {e[:3] for e in EXPECTED_EDGES if KEY in e}


def test_policy_edges_carry_their_validity():
    old, new = (GRAPH.find(f"policy:{v}§4.2", "DEFINES", KEY)[0] for v in ("RP2", "RP3"))
    assert (str(old.valid_from), str(old.valid_to)) == ("2026-04-01", "2026-09-30")
    assert (str(new.valid_from), new.valid_to) == ("2026-10-01", None)


def test_code_evidence_points_at_the_real_line():
    (edge,) = GRAPH.find("code:services/refund_service.py", "DEPENDS_ON", KEY)
    path, line = edge.evidence.split(":")
    text = (get_settings().world_dir / path).read_text(encoding="utf-8").splitlines()[int(line) - 1]
    assert "SELF_SERVICE_REFUND_MAX" in text


def test_impact_of_the_limit_change_is_exactly_the_spec():  # SC-01
    result = analyse_changes(GRAPH, PATCHES["CHG-LIMIT"])
    assert {m.node for m in result.must_update} == MUST_UPDATE
    assert {i.node for i in result.review} == REVIEW
    assert {m.node: m.new_value for m in result.must_update}["config:alerts.yaml#refund_near_limit"] == "9000"
    paths = {i.node: " ".join(i.path) for i in result.review}
    assert paths["api:POST /v1/refunds"].endswith(
        "<-DEPENDS_ON- code:services/refund_service.py <-DEPENDS_ON- api:POST /v1/refunds"
    )


def test_other_keys_have_their_own_impact():
    window = affected_nodes(GRAPH.impact("config:refund_service.yaml#REFUND_WINDOW_DAYS"))
    assert {"rule:refund_rules.yaml#R-01", "policy:RP3§4.4"} <= window and "doc:SM§7" not in window
    threshold = affected_nodes(GRAPH.impact("config:procurement_service.yaml#SECOND_APPROVAL_THRESHOLD"))
    assert {"rule:procurement_rules.yaml#PR-01", "policy:PP2§3.2", "doc:PSG§2"} <= threshold
    assert not any("refund" in node for node in threshold)


def test_conflicts_of_production():  # CF-1, CF-2, CF-3 (and the policy side of CF-3)
    assert {(c.first, c.second) for c in find_conflicts(GRAPH)} == {
        (KEY, "policy:RP3§4.2"),
        ("doc:SM§7", "policy:RP3§4.2"),
        ("doc:API-R§2.1", IDEMPOTENCY),
        (IDEMPOTENCY, "policy:RP3§4.6"),
    }


def test_conflicts_follow_the_configuration(tmp_path):
    def pairs(state):
        graph = build_graph(config_dir=gt.build_state(state, tmp_path / state))
        return {(c.first, c.second) for c in find_conflicts(graph)}

    assert pairs("S2") == {("doc:SM§7", "policy:RP3§4.2")}  # only the manual is still wrong
    assert ("config:refund_service.yaml#REFUND_WINDOW_DAYS", "policy:RP3§4.4") in pairs("S2W")  # SC-09


def test_missing_implementations(tmp_path):
    assert set(missing_implementations(GRAPH)) == {"policy:RP3§4.3", "policy:RP3§4.5", "policy:PP2§3.3"}
    patched = build_graph(config_dir=gt.build_state("S0P", tmp_path / "x"))
    assert set(missing_implementations(patched)) == {"policy:PP2§3.3"}


def test_the_graph_never_uses_the_answer_key():
    import lh.knowledge.graph as module

    source = ast.parse(open(module.__file__, encoding="utf-8").read())
    names = {n.value for n in ast.walk(source) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert not any("WORLD_SPEC.md" in n or "ground_truth" in n or "labels" in n for n in names)
