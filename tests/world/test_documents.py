"""Voltaro's documents: front-matter is valid and every clause matches WORLD_SPEC §3 word for word.

The expected clauses are read from WORLD_SPEC.md itself, so the spec stays the single source
of truth (WORLD_SPEC GC-10). New documents are added to DOCUMENTS as they are written.
"""

import re

import pytest
import yaml

from lh.core.settings import get_settings

SETTINGS = get_settings()
DOC_DIR = SETTINGS.world_dir / "documents"
SPEC_TEXT = (SETTINGS.root / "docs" / "WORLD_SPEC.md").read_text(encoding="utf-8")

DOCUMENTS = {  # doc_id -> file name (WORLD_SPEC §3.2)
    "RP2": "refund_policy_v2.md",
    "RP3": "refund_policy_v3.md",
    "PP2": "procurement_policy_v2.md",
    "CM1": "change_management_policy.md",
}
DOC_TYPES = {"policy", "manual", "spec", "sop", "contract", "record"}
EMPLOYEES = {f"EMP-{n}" for n in range(1, 41)}
GIVEAWAYS = re.compile(r"seeded|loophole|exploit|WORLD_SPEC|ground.truth|labels\.yaml|answer key", re.I)


def load(doc_id: str) -> tuple[dict, str]:
    """Split a document into its YAML front-matter and its Markdown body."""
    text = (DOC_DIR / DOCUMENTS[doc_id]).read_text(encoding="utf-8")
    match = re.fullmatch(r"---\n(.*?)\n---\n(.*)", text, re.S)
    assert match, f"{doc_id}: missing front-matter"
    return yaml.safe_load(match.group(1)), match.group(2)


def spec_clauses(heading: str) -> dict[str, str]:
    """The '- **§n** text' bullets under one WORLD_SPEC §3 heading, as {number: text}."""
    section = SPEC_TEXT.split(f"### {heading}", 1)[1].split("\n### ", 1)[0]
    bullets = re.findall(r"^- \*\*§([\d.]+)(?: \([^)]*\))?\*\* (.+)$", section, re.M)
    return dict(bullets)


EXPECTED = {
    "RP2": spec_clauses("3.3 RP2"),
    "RP3": {**spec_clauses("3.3 RP2"), **spec_clauses("3.4 RP3")},  # "identical to RP2 except ..."
    "PP2": spec_clauses("3.5 PP2"),
    "CM1": spec_clauses("3.6 CM1"),
}


@pytest.mark.parametrize("doc_id", DOCUMENTS)
def test_front_matter(doc_id):
    meta, _ = load(doc_id)
    assert meta["doc_id"] == doc_id
    assert meta["doc_type"] in DOC_TYPES
    assert meta["owner"] in EMPLOYEES
    assert meta["title"] and meta["version"] and meta["effective_from"]


@pytest.mark.parametrize("doc_id", [d for d in DOCUMENTS if d in EXPECTED])
def test_every_spec_clause_appears_verbatim(doc_id):
    _, body = load(doc_id)
    for number, text in EXPECTED[doc_id].items():
        assert f"§{number} {text}" in body, f"{doc_id} §{number} differs from WORLD_SPEC"


@pytest.mark.parametrize("doc_id", [d for d in DOCUMENTS if d in EXPECTED])
def test_no_clauses_beyond_the_spec(doc_id):
    """Prose may be added around the rules, but never another numbered rule."""
    _, body = load(doc_id)
    numbered = set(re.findall(r"^§([\d.]+) ", body, re.M))
    assert numbered == set(EXPECTED[doc_id])


def test_refund_policy_versions_split_on_1_october():
    v2, _ = load("RP2")
    v3, _ = load("RP3")
    assert str(v2["applies_to_orders_placed"]["to"]) == "2026-09-30"
    assert str(v3["applies_to_orders_placed"]["from"]) == "2026-10-01"
    assert (v2["superseded_by"], v3["supersedes"]) == ("RP3", "RP2")


@pytest.mark.parametrize("doc_id", DOCUMENTS)
def test_documents_never_hint_at_the_answer_key(doc_id):  # WORLD_SPEC GC-9
    meta, body = load(doc_id)
    assert not GIVEAWAYS.search(body), doc_id