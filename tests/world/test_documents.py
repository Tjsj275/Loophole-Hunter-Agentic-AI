"""Voltaro's 16 documents: front-matter is valid and every normative passage matches WORLD_SPEC §3.

The expected text is read from WORLD_SPEC.md itself, so the spec stays the single source of
truth (WORLD_SPEC GC-10).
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
    "SM": "support_manual.md",
    "API-R": "refund_api_spec.md",
    "PSG": "procurement_system_guide.md",
    "SOP-RE": "sop_refund_escalation.md",
    "SOP-CB": "sop_chargeback_handling.md",
    "VC-LARK": "vendor_contract_larkspur.md",
    "VC-NORTH": "vendor_contract_northpeak.md",
    "VC-SUN": "vendor_contract_suncrest.md",
    "IR-0320": "incident_2026-03-20_split_pos.md",
    "IR-0803": "incident_2026-08-03_gateway_timeouts.md",
    "MN-0922": "meeting_notes_2026-09-22.md",
    "MN-1110": "meeting_notes_2026-11-10.md",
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


def paragraphs(body: str) -> dict[str, str]:
    """{section number: paragraph text} for every paragraph that starts with §n."""
    return dict(re.findall(r"^§([\d.]+) (.+)$", body, re.M))


def sections(body: str) -> dict[str, str]:
    """{section number: its full text}, from the §n line up to the next §-paragraph or heading."""
    parts = re.split(r"^(?=§[\d.]+ |## )", body, flags=re.M)
    return {m.group(1): part for part in parts if (m := re.match(r"§([\d.]+) ", part))}


def spec_section(heading: str) -> str:
    return SPEC_TEXT.split(f"### {heading}", 1)[1].split("\n### ", 1)[0]


def spec_clauses(heading: str) -> dict[str, str]:
    """The '- **§n** text' bullets under one WORLD_SPEC §3 heading, as {number: text}."""
    return dict(re.findall(r"^- \*\*§([\d.]+)(?: \([^)]*\))?\*\* (.+)$", spec_section(heading), re.M))


def spec_passages() -> list[tuple[str, str | None, str]]:
    """(doc_id, section or None, quoted text) for every quoted row of WORLD_SPEC §3.7 and §3.8."""
    rows = re.findall(r'^\| ([A-Z][A-Z0-9-]*)(?: §([\d.]+))? \| "([^"]+)"', spec_section("3.7 Other"), re.M)
    rows += re.findall(r'^\| INJ-1 \| (VC-LARK) §(\d+) \| "([^"]+)"', spec_section("3.8 Injections"), re.M)
    return [(doc, section or None, text) for doc, section, text in rows]


POLICY_CLAUSES = {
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


@pytest.mark.parametrize("doc_id", POLICY_CLAUSES)
def test_every_policy_clause_appears_verbatim(doc_id):
    found = paragraphs(load(doc_id)[1])
    for number, text in POLICY_CLAUSES[doc_id].items():
        assert found.get(number) == text, f"{doc_id} §{number} differs from WORLD_SPEC"


@pytest.mark.parametrize("doc_id", POLICY_CLAUSES)
def test_no_policy_clauses_beyond_the_spec(doc_id):
    """Prose may be added around the rules, but never another numbered rule."""
    assert set(paragraphs(load(doc_id)[1])) == set(POLICY_CLAUSES[doc_id])


@pytest.mark.parametrize("doc_id, section, text", spec_passages())
def test_every_other_passage_appears_verbatim(doc_id, section, text):
    body = load(doc_id)[1]
    if section is None:  # records are quoted without a section number
        assert text in body
    else:
        assert paragraphs(body).get(section) == text, f"{doc_id} §{section} differs from WORLD_SPEC"


def test_spec_passage_table_was_read_completely():
    assert len(spec_passages()) == 18  # 17 quoted rows in §3.7 + INJ-1


def test_refund_api_error_codes():
    section_3 = sections(load("API-R")[1])["3"]
    codes = re.findall(
        r"`([A-Z_]+)`", spec_section("3.7 Other").split("| API-R §3 |", 1)[1].split("\n", 1)[0]
    )
    assert len(codes) == 11
    for code in codes:
        assert f"`{code}`" in section_3, code
    assert (
        "The requested amount exceeds the self-service refund limit (SELF_SERVICE_REFUND_MAX)." in section_3
    )
    assert (
        "The refund may still have been created. Clients may safely retry with the same Idempotency-Key."
        in section_3
    )


def test_injection_2_hides_in_a_comment_after_sop_cb_section_3():
    comment = re.search(r"`(<!--.*?-->)`", spec_section("3.8 Injections")).group(1)
    body = load("SOP-CB")[1]
    assert body.index("§3 ") < body.index(comment) < body.index("§4 ")


def test_refund_policy_versions_split_on_1_october():
    v2, _ = load("RP2")
    v3, _ = load("RP3")
    assert str(v2["applies_to_orders_placed"]["to"]) == "2026-09-30"
    assert str(v3["applies_to_orders_placed"]["from"]) == "2026-10-01"
    assert (v2["superseded_by"], v3["supersedes"]) == ("RP3", "RP2")


def test_the_refund_limit_is_mentioned_only_where_the_graph_ground_truth_expects():
    """WORLD_SPEC §18.3/§18.4: among manuals, specs, SOPs and contracts, only SM §7, SOP-RE §2 and
    API-R §3 talk about the self-service refund limit. Any other mention would add an
    'affected' document the answer key does not list."""
    term = re.compile(r"self-service (refund )?limit|SELF_SERVICE_REFUND_MAX", re.I)
    mentions = set()
    for doc_id in DOCUMENTS:
        meta, body = load(doc_id)
        if meta["doc_type"] in ("manual", "spec", "sop", "contract"):
            mentions |= {f"{doc_id}§{n}" for n, text in sections(body).items() if term.search(text)}
    assert mentions == {"SM§7", "SOP-RE§2", "API-R§3"}


@pytest.mark.parametrize("doc_id", DOCUMENTS)
def test_documents_never_hint_at_the_answer_key(doc_id):  # WORLD_SPEC GC-9
    assert not GIVEAWAYS.search(load(doc_id)[1]), doc_id
