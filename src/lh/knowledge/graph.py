"""The knowledge graph: what depends on what, extracted from documents, configuration and code.

Every edge says where it came from and can be checked (WORLD_SPEC §18). Nothing is guessed by an
LLM: edges come from the service catalog, the glossary, front-matter, YAML references and the
Python syntax tree. Impact analysis walks the graph and keeps the path as its explanation.
"""

import ast
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

from lh.core.settings import get_settings
from lh.core.vocab import EdgeOrigin

from .documents import Library, load_library

EXPLICIT, EXTRACTED = EdgeOrigin.EXPLICIT, EdgeOrigin.EXTRACTED
_DESCRIBES = ("manual", "spec", "sop", "contract")  # documents that describe behaviour; records only mention


@dataclass(frozen=True)
class Edge:
    source: str
    type: str
    target: str
    origin: EdgeOrigin
    evidence: str  # file and line or section where anyone can check it
    valid_from: date | None = None
    valid_to: date | None = None


@dataclass(frozen=True)
class Impact:
    node: str
    path: tuple[str, ...]  # how the change reaches it, readable: "key <-DEPENDS_ON- code:..."


@dataclass
class KnowledgeGraph:
    world_dir: Path
    config_dir: Path
    library: Library
    edges: list[Edge] = field(default_factory=list)
    configs: dict[str, dict] = field(default_factory=dict)  # file name -> content
    alerts: dict[str, dict] = field(default_factory=dict)  # alert id -> definition
    rules: dict[str, dict] = field(default_factory=dict)  # rule node -> definition
    tests: dict[str, str] = field(default_factory=dict)  # test node -> source code

    def find(self, source=None, type=None, target=None) -> list[Edge]:  # noqa: A002
        return [
            e
            for e in self.edges
            if source in (None, e.source) and type in (None, e.type) and target in (None, e.target)
        ]

    @property
    def nodes(self) -> set[str]:
        return {n for e in self.edges for n in (e.source, e.target)}

    def config_key(self, name: str) -> str | None:
        """The node of a config key, by its name alone."""
        found = [f"config:{file}#{name}" for file, content in self.configs.items() if name in content]
        return found[0] if len(found) == 1 else None

    def config_value(self, node: str):
        file, key = node.removeprefix("config:").split("#")
        return self.configs[file][key]

    def impact(self, node: str) -> list[Impact]:
        """Everything a change of `node` touches, except records (which are only evidence).

        1. whatever depends on it, and whatever depends on that;  2. the services that code belongs to;
        3. the policy clauses that define it, and the clauses those refer to;
        4. the documents that describe it and the tests that check it.
        """
        paths: dict[str, tuple[str, ...]] = {node: (node,)}

        def add(new: str, edge: Edge, via: str, forward: bool) -> None:
            arrow = f"-{edge.type}->" if forward else f"<-{edge.type}-"
            paths.setdefault(new, (*paths[via], arrow, new))

        queue = [node]
        while queue:
            current = queue.pop(0)
            for edge in self.find(type="DEPENDS_ON", target=current):
                if edge.source not in paths:
                    add(edge.source, edge, current, forward=False)
                    queue.append(edge.source)
        for code in [n for n in paths if n.startswith("code:")]:
            for edge in self.find(source=code, type="IMPLEMENTS"):
                add(edge.target, edge, code, forward=True)
        for edge in self.find(type="DEFINES", target=node):
            add(edge.source, edge, node, forward=False)
            for reference in self.find(source=edge.source, type="DEPENDS_ON"):
                add(reference.target, reference, edge.source, forward=True)
        for kind in ("DOCUMENTED_BY", "VALIDATED_BY"):
            for edge in self.find(source=node, type=kind):
                add(edge.target, edge, node, forward=True)
        return [Impact(n, p) for n, p in paths.items() if n != node and not n.startswith("record:")]


def build_graph(world_dir: Path | None = None, config_dir: Path | None = None) -> KnowledgeGraph:
    world = Path(world_dir or get_settings().world_dir)
    configs = Path(config_dir or world / "configs")
    graph = KnowledgeGraph(world, configs, load_library(world))
    manifest = _yaml(world / "manifest.yaml")["services"]
    for service in manifest:
        if "config" in service:
            name = Path(service["config"]).name
            graph.configs[name] = _yaml(configs / name)
    for part in (_policies, _glossary, _rules, _alerts, _code, _tests, _mentions):
        graph.edges += dict.fromkeys(part(graph, manifest))  # dict: keep the order, drop duplicates
    return graph


def _yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _line_of(text: str, needle: str) -> int:
    return text[: text.index(needle)].count("\n") + 1


# --------------------------------------------------------------------------- where edges come from


def _policies(graph: KnowledgeGraph, manifest) -> Iterator[Edge]:
    """Versions (front-matter) and cross-references ("see §1.3") between clauses."""
    known = {p.node for p in graph.library.passages}
    for document in {p.document.doc_id: p.document for p in graph.library.passages}.values():
        if document.supersedes:
            yield Edge(
                f"policy:{document.doc_id}", "SUPERSEDES", f"policy:{document.supersedes}", EXPLICIT,
                document.path, document.orders_from, document.orders_to,
            )  # fmt: skip
    for p in graph.library.passages:
        if p.document.doc_type == "policy":
            for section in re.findall(r"§(\d+(?:\.\d+)*)", p.text):
                target = f"policy:{p.document.doc_id}§{section}"
                if target in known and target != p.node:
                    yield Edge(p.node, "DEPENDS_ON", target, EXTRACTED, f"{p.document.path}:{p.line}")


def _glossary(graph: KnowledgeGraph, manifest) -> Iterator[Edge]:
    for term in _glossary_terms(graph):
        if term["config_key"] is None:
            continue
        key = f"config:{term['config_key']}"
        for ref in term["defined_by"]:
            passage = graph.library.get(ref)
            if passage is None:
                continue
            if passage.document.doc_type == "policy":
                document = passage.document
                yield Edge(
                    passage.node, "DEFINES", key, EXPLICIT, f"glossary.yaml: {term['term']}",
                    document.orders_from, document.orders_to,
                )  # fmt: skip
            else:
                yield Edge(key, "DOCUMENTED_BY", passage.node, EXPLICIT, f"glossary.yaml: {term['term']}")


def _glossary_terms(graph: KnowledgeGraph) -> list[dict]:
    return _yaml(graph.world_dir / "glossary.yaml")["terms"]


def _rules(graph: KnowledgeGraph, manifest) -> Iterator[Edge]:
    for service in manifest:
        if "rules" not in service:
            continue
        name = Path(service["rules"]).name
        path = graph.config_dir / "rules" / name
        text = path.read_text(encoding="utf-8")
        for rule in yaml.safe_load(text)["rules"]:
            node = f"rule:{name}#{rule['id']}"
            graph.rules[node] = rule
            where = f"configs/rules/{name}:{_line_of(text, 'id: ' + rule['id'])}"
            for ref in rule["implements"]:
                yield Edge(node, "IMPLEMENTS", f"policy:{ref}", EXPLICIT, where)
            for key in re.findall(r"\$([A-Z_]+)", str(rule["params"])):
                yield Edge(
                    node, "DEPENDS_ON", f"config:{Path(service['config']).name}#{key}", EXTRACTED, where
                )


def _alerts(graph: KnowledgeGraph, manifest) -> Iterator[Edge]:
    path = graph.config_dir / "monitoring" / "alerts.yaml"
    text = path.read_text(encoding="utf-8")
    for alert in yaml.safe_load(text)["alerts"]:
        graph.alerts[alert["id"]] = alert
        for name in re.findall(r"\b[A-Z][A-Z_]{4,}\b", f"{alert.get('note', '')} {alert['condition']}"):
            if key := graph.config_key(name):
                where = f"configs/monitoring/alerts.yaml:{_line_of(text, alert['id'])}"
                yield Edge(f"config:alerts.yaml#{alert['id']}", "DEPENDS_ON", key, EXTRACTED, where)


def _code(graph: KnowledgeGraph, manifest) -> Iterator[Edge]:
    """Which code belongs to which service, uses which config key and serves which API."""
    owners = {Path(c).name: s for s in manifest for c in s["code"]}
    apis = {api for s in manifest for api in s.get("apis", [])}
    for service in manifest:
        for other in service.get("used_by", []):
            yield Edge(
                f"service:{other}", "DEPENDS_ON", f"service:{service['id']}", EXPLICIT, "manifest.yaml"
            )
    for path in sorted((graph.world_dir / "enterprise_repo" / "services").glob("*.py")):
        node = f"code:services/{path.name}"
        service = owners.get(path.name)
        if service:
            yield Edge(node, "IMPLEMENTS", f"service:{service['id']}", EXPLICIT, "manifest.yaml")
        for literal in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(literal, ast.Constant) and isinstance(literal.value, str)):
                continue
            where = f"enterprise_repo/services/{path.name}:{literal.lineno}"
            if key := graph.config_key(literal.value) if literal.value.isupper() else None:
                yield Edge(node, "DEPENDS_ON", key, EXTRACTED, where)
            if literal.value in apis:
                listed = service is not None and literal.value in service.get("apis", [])
                origin = EXPLICIT if listed else EXTRACTED
                yield Edge(f"api:{literal.value}", "DEPENDS_ON", node, origin, where)


def _tests(graph: KnowledgeGraph, manifest) -> Iterator[Edge]:
    keys = {key: f"config:{file}#{key}" for file, c in graph.configs.items() for key in c if key.isupper()}
    for service in manifest:
        for name in service.get("tests", []):
            path = graph.world_dir / name
            text = path.read_text(encoding="utf-8")
            for function in ast.parse(text).body:
                if not (isinstance(function, ast.FunctionDef) and function.name.startswith("test_")):
                    continue
                node = f"test:tests/{path.name}::{function.name}"
                graph.tests[node] = ast.get_source_segment(text, function)
                where = f"{name}:{function.lineno}"
                for key, key_node in keys.items():
                    if re.search(rf"\b{key}\b", graph.tests[node]):
                        yield Edge(key_node, "VALIDATED_BY", node, EXTRACTED, where)
                for code in service["code"]:
                    code_node = f"code:services/{Path(code).name}"
                    yield Edge(code_node, "VALIDATED_BY", node, EXPLICIT, "manifest.yaml")


def _mentions(graph: KnowledgeGraph, manifest) -> Iterator[Edge]:
    """Documents that name a key, or use its glossary term. Records are evidence, not documentation."""
    names: dict[str, list[str]] = {}
    for term in _glossary_terms(graph):
        if term["config_key"]:
            names[f"config:{term['config_key']}"] = [term["term"], *term.get("synonyms", [])]
    for file, content in graph.configs.items():
        for key in content:
            if key.isupper():
                names.setdefault(f"config:{file}#{key}", []).append(key)
    for key, words in names.items():
        pattern = re.compile("|".join(rf"\b{re.escape(w)}\b" for w in words), re.I)
        for p in graph.library.passages:
            match = pattern.search(p.text)
            if match is None or p.document.doc_type == "policy":
                continue
            kind = "DOCUMENTED_BY" if p.document.doc_type in _DESCRIBES else "MENTIONED_IN"
            if not graph.find(key, kind, p.node):
                yield Edge(key, kind, p.node, EXTRACTED, f"{p.document.path}:{p.line} '{match[0]}'")


def affected_nodes(impacts: Iterable[Impact]) -> set[str]:
    return {impact.node for impact in impacts}
