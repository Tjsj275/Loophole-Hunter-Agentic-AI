"""The status vocabulary matches the project brief and WORLD_SPEC exactly."""

from lh.core.vocab import ActionClass, EdgeOrigin, EvidenceStatus, ExecutionStatus


def test_evidence_statuses_match_the_brief():
    expected = {"VERIFIED", "PARTIALLY_VERIFIED", "UNVERIFIED", "CONTRADICTED", "NOT_FOUND"}
    assert set(EvidenceStatus) == expected


def test_ui_execution_labels_exist():
    for label in ("RECOMMENDED", "SIMULATED", "AWAITING_APPROVAL", "EXECUTED", "BLOCKED"):
        assert label in set(ExecutionStatus)


def test_values_are_plain_strings():
    assert ActionClass.PROD_WRITE == "PROD_WRITE"
    assert f"{EdgeOrigin.INFERRED}" == "inferred"
