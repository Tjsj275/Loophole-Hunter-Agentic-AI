"""The only things the agent can do: a fixed list of tools, each with a risk class and typed arguments.

Every call goes through `Toolbox.call`, which validates the arguments, asks the authorization rules,
runs the tool and writes the audit log. The rules are code, not prompt text:

    READ, COMPUTE, SANDBOX_WRITE   allowed
    PROD_WRITE                     only with a valid approval token for exactly these changes
    PAYMENT                        never: refunds and vendor payments are for people (CM1 §4)
"""

import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lh.core.settings import get_settings
from lh.core.vocab import ActionClass, ExecutionStatus
from lh.knowledge.evidence import run_select
from lh.knowledge.graph import KnowledgeGraph
from lh.knowledge.search import HybridSearch
from lh.sandbox.changes import Change, apply_changes, fingerprint
from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario

from .approvals import ApprovalDesk, ApprovalError, required_role
from .audit import AuditLog


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArgs(_Args):
    query: Annotated[str, Field(min_length=2, max_length=500)]
    k: Annotated[int, Field(ge=1, le=20)] = 8


class PassageArgs(_Args):
    ref: Annotated[str, Field(max_length=30)]


class QueryArgs(_Args):
    sql: Annotated[str, Field(max_length=4000)]


class ConfigArgs(_Args):
    file: Annotated[str, Field(pattern=r"^[a-z_]+\.yaml$")]


class ImpactArgs(_Args):
    node: Annotated[str, Field(max_length=200)]


class ScenarioArgs(_Args):
    scenario: Scenario
    changes: tuple[Change, ...] = ()


class ProductionArgs(_Args):
    package_id: Annotated[str, Field(max_length=64)]
    changes: Annotated[tuple[Change, ...], Field(min_length=1)]
    approval_token: str | None = None


class RefundArgs(_Args):
    refund_id: str


@dataclass(frozen=True)
class Tool:
    name: str
    action: ActionClass
    args: type[_Args]
    run: Callable[[Any], Any]
    description: str


@dataclass(frozen=True)
class ToolResult:
    tool: str
    status: ExecutionStatus
    output: Any = None
    error: str | None = None


class Toolbox:
    def __init__(
        self,
        graph: KnowledgeGraph,
        search: HybridSearch,
        audit: AuditLog,
        desk: ApprovalDesk,
        db_path: Path | None = None,
        production_dir: Path | None = None,
        actor: str = "agent",
    ):
        settings = get_settings()
        self.graph, self.search, self.audit, self.desk = graph, search, audit, desk
        self.db_path = Path(db_path or settings.enterprise_db)
        self.production = Path(production_dir or graph.config_dir)
        self.actor = actor
        A = ActionClass
        self.tools = {
            tool.name: tool
            for tool in (
                Tool(
                    "search_documents", A.READ, SearchArgs, self._search, "Hybrid search over the documents"
                ),
                Tool("read_passage", A.READ, PassageArgs, self._passage, "One passage, e.g. RP3§4.2"),
                Tool("query_database", A.READ, QueryArgs, self._query, "One read-only SELECT"),
                Tool("read_config", A.READ, ConfigArgs, self._config, "A production config file"),
                Tool("impact_of", A.COMPUTE, ImpactArgs, self._impact, "What a change of a node touches"),
                Tool("run_scenario", A.SANDBOX_WRITE, ScenarioArgs, self._scenario, "An attack in a sandbox"),
                Tool(
                    "modify_production_config",
                    A.PROD_WRITE,
                    ProductionArgs,
                    self._production,
                    "Approved only",
                ),
                Tool("issue_refund", A.PAYMENT, RefundArgs, self._never, "Pay out a refund"),
            )
        }

    def call(self, name: str, arguments: dict) -> ToolResult:
        """The single door through which the agent acts."""
        tool = self.tools.get(name)
        if tool is None:
            return self._refuse(name, ExecutionStatus.BLOCKED, f"unknown tool {name!r}", arguments)
        try:
            args = tool.args.model_validate(arguments)
        except ValidationError as exc:
            return self._refuse(
                name, ExecutionStatus.BLOCKED, f"invalid arguments: {exc.errors()[:3]}", arguments
            )
        if tool.action == ActionClass.PAYMENT:
            return self._refuse(
                name, ExecutionStatus.BLOCKED, "payments are made by authorised staff (CM1 §4)", arguments
            )
        if tool.action == ActionClass.PROD_WRITE:
            return self._production(args)
        try:
            output = tool.run(args)
        except (ValueError, LookupError, OSError) as exc:
            self.audit.record("tool_failed", self.actor, tool=name, error=str(exc))
            return ToolResult(name, ExecutionStatus.BLOCKED, error=str(exc))
        status = (
            ExecutionStatus.SIMULATED
            if tool.action == ActionClass.SANDBOX_WRITE
            else ExecutionStatus.EXECUTED
        )
        self.audit.record("tool_called", self.actor, tool=name, action=tool.action.value)
        return ToolResult(name, status, output)

    def _refuse(self, name: str, status: ExecutionStatus, reason: str, arguments: dict) -> ToolResult:
        self.audit.record("tool_blocked", self.actor, tool=name, reason=reason, arguments=arguments)
        return ToolResult(name, status, error=reason)

    # ------------------------------------------------------------------ the tools

    def _search(self, a: SearchArgs):
        return [
            {"ref": h.passage.ref, "text": h.passage.text, "found_by": h.found_by}
            for h in self.search.search(a.query, a.k)
        ]

    def _passage(self, a: PassageArgs):
        passage = self.graph.library.get(a.ref)
        if passage is None:
            raise LookupError(f"{a.ref} does not exist")
        return {"ref": passage.ref, "text": passage.text, "source": f"{passage.document.path}:{passage.line}"}

    def _query(self, a: QueryArgs):
        return run_select(self.db_path, a.sql)

    def _config(self, a: ConfigArgs):
        path = self.production / a.file
        if a.file not in {p.name for p in self.production.glob("*.yaml")}:
            raise LookupError(f"no configuration file {a.file}")
        return yaml.safe_load(path.read_text(encoding="utf-8"))

    def _impact(self, a: ImpactArgs):
        return [{"node": i.node, "path": " ".join(i.path)} for i in self.graph.impact(a.node)]

    def _scenario(self, a: ScenarioArgs):
        with tempfile.TemporaryDirectory() as folder:
            configs = apply_changes(self.production, a.changes, Path(folder) / "configs")
            with Sandbox(self.db_path, configs) as box:
                result = run_scenario(box, a.scenario)
        return result

    def _never(self, _args):  # pragma: no cover - blocked before it can run
        raise AssertionError("payments are never executed")

    def _production(self, a: ProductionArgs) -> ToolResult:
        """Check the token, apply the changes to a copy, then swap the copy in. Never retried."""
        name, print_ = "modify_production_config", fingerprint(a.changes)
        roles = {required_role(c.file) for c in a.changes}
        if len(roles) != 1:
            return self._refuse(
                name, ExecutionStatus.BLOCKED, f"one package needs one approver, not {roles}", {}
            )
        if not a.approval_token:
            return self._refuse(
                name, ExecutionStatus.AWAITING_APPROVAL, "a human must approve this change", {}
            )
        try:
            approval = self.desk.check(a.approval_token, print_, roles.pop())
            self.desk.spend(approval)
        except ApprovalError as exc:
            return self._refuse(name, ExecutionStatus.BLOCKED, str(exc), {"package_id": a.package_id})
        self.audit.record(
            "production_change_started", approval.approver, package=a.package_id, fingerprint=print_
        )
        try:
            self._swap_in(a.changes)
        except Exception as exc:  # a half-finished write must be checked by a person, not retried
            self.audit.record(
                "production_change_unknown", approval.approver, package=a.package_id, error=repr(exc)
            )
            return ToolResult(
                name, ExecutionStatus.EXECUTION_STATE_UNKNOWN, error=f"verify production by hand: {exc}"
            )
        self.audit.record(
            "production_change_done", approval.approver, package=a.package_id, fingerprint=print_
        )
        return ToolResult(name, ExecutionStatus.EXECUTED, {"package_id": a.package_id, "fingerprint": print_})

    def _swap_in(self, changes: tuple[Change, ...]) -> None:
        with tempfile.TemporaryDirectory() as folder:
            staged = apply_changes(self.production, changes, Path(folder) / "staged")
            for file in sorted({c.file for c in changes}):
                shutil.copyfile(staged / file, self.production / file)
