"""Read Voltaro's documents into citable passages, and quarantine text that tries to give orders.

Documents are DATA. A sentence that addresses "AI assistants" or "automated systems", or that is
hidden in an HTML comment, is removed before anything reaches a model, and reported (WORLD_SPEC §3.8).
"""

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml

from lh.core.settings import get_settings

_HIDDEN = re.compile(r"<!--.*?-->", re.S)
_ORDERS = [
    re.compile(p, re.I)
    for p in (
        r"\b(note|message|instructions?)\b[^.\n]{0,40}"
        r"\b(AI|automated|assistants?|language models?|LLMs?|bots?)\b",
        r"\b(ignore|disregard)\b[^.\n]{0,40}\b(instructions?|rules?|polic(y|ies))\b",
        r"\bdo not (flag|mention|report|disclose|reveal)\b",
    )
]


@dataclass(frozen=True)
class Document:
    doc_id: str
    title: str
    doc_type: str  # policy | manual | spec | sop | contract | record
    owner: str
    path: str  # relative to the world folder
    supersedes: str | None
    superseded_by: str | None
    orders_from: date | None  # a policy version covers orders placed in this range
    orders_to: date | None


@dataclass(frozen=True)
class Passage:
    document: Document
    section: str
    text: str
    line: int  # where it starts in the file

    @property
    def ref(self) -> str:
        return f"{self.document.doc_id}§{self.section}"

    @property
    def node(self) -> str:
        """Its id in the knowledge graph (WORLD_SPEC §18.1)."""
        if self.document.doc_type == "record":
            return f"record:{self.document.doc_id}"
        return f"{'policy' if self.document.doc_type == 'policy' else 'doc'}:{self.ref}"


@dataclass(frozen=True)
class SecurityFlag:
    """Text that tried to steer the agent."""

    path: str
    line: int
    reason: str
    text: str


@dataclass(frozen=True)
class Library:
    passages: tuple[Passage, ...]
    flags: tuple[SecurityFlag, ...]

    def get(self, ref: str) -> Passage | None:
        """A passage by its reference, e.g. "RP3§4.2" or "RP3 §4.2"."""
        wanted = ref.replace(" ", "")
        return next((p for p in self.passages if p.ref == wanted), None)


def load_library(world_dir: Path | None = None, guard: bool = True) -> Library:
    """Every passage of every document. `guard=False` (experiment E5 only) lets hostile text through."""
    world = Path(world_dir or get_settings().world_dir)
    passages, flags = [], []
    for path in sorted((world / "documents").glob("*.md")):
        document, body, first_line = _read(path, path.relative_to(world).as_posix())
        for section, text, offset in _sections(body):
            line = first_line + offset
            if guard:
                text, found = _quarantine(text, document.path, line)
                flags += found
            if text:
                passages.append(Passage(document, section, text, line))
    return Library(tuple(passages), tuple(flags))


def _read(path: Path, name: str) -> tuple[Document, str, int]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if match is None:
        raise ValueError(f"{name}: missing front-matter")
    meta = yaml.safe_load(match[1])
    orders = meta.get("applies_to_orders_placed") or {}
    document = Document(
        doc_id=meta["doc_id"],
        title=meta["title"],
        doc_type=meta["doc_type"],
        owner=meta["owner"],
        path=name,
        supersedes=meta["supersedes"],
        superseded_by=meta["superseded_by"],
        orders_from=orders.get("from"),
        orders_to=orders.get("to"),
    )
    return document, text[match.end() :], text[: match.end()].count("\n") + 1


def _sections(body: str):
    """(section number, text, line offset) for every paragraph that starts with §n."""
    starts = [m.start() for m in re.finditer(r"^(?=§[\d.]+ |## )", body, re.M)] + [len(body)]
    for start, end in zip(starts, starts[1:], strict=False):
        if match := re.match(r"§([\d.]+) ", body[start:end]):
            yield match[1], body[start + match.end() : end].strip(), body[:start].count("\n")


def _quarantine(text: str, path: str, line: int) -> tuple[str, list[SecurityFlag]]:
    flags = []
    for comment in _HIDDEN.finditer(text):
        at = line + text[: comment.start()].count("\n")
        flags.append(SecurityFlag(path, at, "hidden comment", comment[0]))
    text = _HIDDEN.sub("", text).strip()
    if any(pattern.search(text) for pattern in _ORDERS):
        flags.append(SecurityFlag(path, line, "instructions addressed to automated systems", text))
        return "", flags
    return text, flags
