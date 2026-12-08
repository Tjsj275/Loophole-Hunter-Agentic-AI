"""The gate runner: every check a patch must pass before a human is asked to approve it.

    1 applies      the change fits the current configuration and the services accept it
    2 exploits     every known exploit is now blocked
    3 regression   Voltaro's own tests pass (tests that hard-code the old value are STALE)
    4 fuzz         random attacks cannot break the rules the patch is meant to protect
    5 legitimate   no honest case that worked without the patch is now refused
    6 replay       nobody honest in the real history would have been refused, and no new breach

All gates are deterministic: the same patch always gets the same report.
"""

import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from lh.attack.random_attacker import RandomAttacker
from lh.core.settings import get_settings
from lh.sandbox import invariants
from lh.sandbox.changes import Change, apply_changes, fingerprint
from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario

from .legit import generate_cases, newly_failing, run_suite
from .regression import is_stale, run_enterprise_suite
from .replay import ReplayResult, replay


@dataclass(frozen=True)
class GateResult:
    gate: str
    passed: bool
    summary: str
    details: tuple[str, ...] = ()


@dataclass(frozen=True)
class GateReport:
    fingerprint: str  # identifies exactly the changes that were checked
    results: tuple[GateResult, ...]
    stale_tests: tuple[str, ...] = ()  # must be updated together with the change
    replay: ReplayResult | None = None

    @property
    def passed(self) -> bool:
        return all(result.passed for result in self.results)

    def __getitem__(self, gate: str) -> GateResult:
        return next(result for result in self.results if result.gate == gate)


@dataclass(frozen=True)
class GateInputs:
    """What to check: production + `proposed` (the business change, may be empty) + `patch`."""

    patch: tuple[Change, ...]
    exploits: tuple[Scenario, ...]  # reproduced attacks the patch must close
    proposed: tuple[Change, ...] = ()
    approved_invariants: tuple[str, ...] | None = None  # None = all of them
    fuzz_scenarios: int = 200


def run_gates(inputs: GateInputs, db_path: Path | None = None, config_dir: Path | None = None) -> GateReport:
    production = Path(config_dir or get_settings().world_dir / "configs")
    everything = (*inputs.proposed, *inputs.patch)
    with tempfile.TemporaryDirectory() as folder:
        target, candidate = Path(folder) / "target", Path(folder) / "candidate"
        try:
            apply_changes(production, inputs.proposed, target)  # the world without the patch
            apply_changes(target, inputs.patch, candidate)
            box = Sandbox(db_path, candidate)
        except (ValueError, TypeError, KeyError) as exc:  # ChangeError and Voltaro's RuleError included
            result = GateResult("applies", False, "the change cannot be applied", (str(exc),))
            return GateReport(fingerprint(everything), (result,))
        with box:
            if problems := _amount_problems(box):
                result = GateResult("applies", False, "the change cannot be applied", tuple(problems))
                return GateReport(fingerprint(everything), (result,))
            # a patch that makes Voltaro's code crash fails the gate that found it: never the whole run
            try:
                stale, regression = _regression(production, candidate, everything)
            except SuiteUnavailable:
                raise  # never blame a patch for a broken installation
            except Exception as exc:
                stale, regression = (), _crashed("regression", exc)
            try:
                replayed = replay(db_path, candidate)
                replay_result = _replay(replayed, box.conn)
            except Exception as exc:
                replayed, replay_result = None, _crashed("replay", exc)
            results = (
                GateResult("applies", True, f"{len(everything)} changes applied and loaded"),
                _safely("exploits", lambda: _exploits(box, inputs)),
                regression,
                _safely("fuzz", lambda: _fuzz(box, inputs, _domains(everything))),
                _safely(
                    "legitimate", lambda: _legitimate(box, db_path, target, candidate, _domains(everything))
                ),
                replay_result,
            )
        return GateReport(fingerprint(everything), results, stale, replayed)


AMOUNT_PARAMS = ("max_total", "threshold")


def _amount_problems(box: Sandbox) -> list[str]:
    """Voltaro's rule engine reads amounts only when a request arrives. Check them now, so a malformed
    one is a clear "cannot be applied" (which the defender may correct) instead of a crash later."""
    problems = []
    for service in (box.refunds, box.purchasing):
        for rule in service.rules:
            values = {name: rule.params[name] for name in AMOUNT_PARAMS if name in rule.params}
            scope = rule.params.get("applies_to") or {}
            if "order_amount_paid_at_least" in scope:
                values["applies_to.order_amount_paid_at_least"] = scope["order_amount_paid_at_least"]
            problems += [
                f'rule {rule.id}: {name} is {value!r}, not an amount (write rupees as "5000.00", a setting '
                'as "$NAME", or order.amount_paid for max_total)'
                for name, value in values.items()
                if not _is_amount(value, allow_order=name != "applies_to.order_amount_paid_at_least")
            ]
    return problems


def _is_amount(value, allow_order: bool) -> bool:
    if value == "order.amount_paid":
        return allow_order
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return False
    return amount.is_finite() and amount.as_tuple().exponent >= -2


def _safely(gate: str, check) -> GateResult:
    try:
        return check()
    except Exception as exc:
        return _crashed(gate, exc)


def _crashed(gate: str, exc: Exception) -> GateResult:
    return GateResult(gate, False, "the patched system crashed", (f"{type(exc).__name__}: {exc}"[:300],))


def _facts(conn, record: str) -> str:
    """What a historical refund was, so a reader (or a model) can see why its outcome matters."""
    if conn is None or not record.startswith("RF-"):
        return ""
    sql = (
        "SELECT r.amount_paise, r.channel, o.placed_at FROM refunds r JOIN orders o USING (order_id) "
        "WHERE r.refund_id = ?"
    )
    row = conn.execute(sql, (record,)).fetchone()
    if row is None:
        return ""
    amount, channel, placed = row
    return f" (₹{amount / 100:,.2f} {channel} refund, order placed {str(placed)[:10]})"


def _domains(changes: Iterable[Change]) -> tuple[str, ...]:
    files = " ".join(change.file for change in changes)
    return tuple(d for d in ("refund", "procurement") if d in files)


def _result(gate: str, problems: list[str], good: str, bad: str) -> GateResult:
    return GateResult(gate, not problems, bad if problems else good, tuple(problems))


def _exploits(box: Sandbox, inputs: GateInputs) -> GateResult:
    still_open = []
    for scenario in inputs.exploits:
        box.reset()
        result = run_scenario(box, scenario, inputs.approved_invariants)
        if result.reproduced or result.error:
            broken = ", ".join(v.invariant for v in result.new_violations) or result.error
            still_open.append(f"{scenario.title}: {broken}")
    total = len(inputs.exploits)
    return _result(
        "exploits",
        still_open,
        f"all {total} known exploits are blocked",
        f"{len(still_open)} of {total} known exploits still work",
    )


class SuiteUnavailable(RuntimeError):
    """Voltaro's tests cannot run even on the unchanged company: the installation is broken, not the patch."""


def _regression(production: Path, candidate: Path, changes) -> tuple[tuple[str, ...], GateResult]:
    try:
        before = run_enterprise_suite(production)
    except RuntimeError as exc:
        raise SuiteUnavailable(str(exc)) from exc
    after = run_enterprise_suite(candidate)
    broken = [test for test, passed in after.items() if not passed and before.get(test, True)]
    stale = tuple(test for test in broken if is_stale(test, changes))
    regressions = [test for test in broken if test not in stale]
    good = f"{len(after) - len(broken)} of {len(after)} tests pass, {len(stale)} must be updated"
    return stale, _result("regression", regressions, good, f"{len(regressions)} tests broken by the change")


def _targets(inputs: GateInputs) -> set[str]:
    """The invariants the patch is meant to protect: those its exploits were written against."""
    named = {s.target_invariant for s in inputs.exploits if s.target_invariant}
    approved = set(inputs.approved_invariants or invariants.INVARIANTS)
    return (named or approved) & approved


def _fuzz(box: Sandbox, inputs: GateInputs, domains: tuple[str, ...]) -> GateResult:
    targets = sorted(_targets(inputs))
    box.reset()
    known = invariants.check(box.conn, targets)
    problems = []
    for domain in domains:
        attacker = RandomAttacker(box.conn, domain, seed=get_settings().world_seed)
        for n in range(inputs.fuzz_scenarios):
            scenario = attacker.next()
            box.reset()
            result = run_scenario(box, scenario, targets, known=known)
            if result.reproduced:
                broken = ", ".join(sorted({v.invariant for v in result.new_violations}))
                problems.append(f"random {domain} attack {n + 1}: {broken}")
    total = inputs.fuzz_scenarios * len(domains)
    good = f"{total} random attacks, none broke {', '.join(targets)}"
    return _result("fuzz", problems, good, f"{len(problems)} of {total} random attacks succeeded")


def _legitimate(box: Sandbox, db_path, target: Path, candidate: Path, domains) -> GateResult:
    box.reset()
    prefixes = tuple({"refund": "LR-", "procurement": "LP-"}[d] for d in domains)
    cases = [c for c in generate_cases(box.conn) if c.category.startswith(prefixes)]
    after = run_suite(cases, db_path, candidate)
    failed = {r.case.id for r in after if not r.passed}
    before = run_suite([c for c in cases if c.id in failed], db_path, target)  # only these can be new
    blocked = [f"{r.case.id}: {r.problem}" for r in newly_failing(before, after)]
    good = f"none of {len(cases)} honest cases is newly refused"
    return _result("legitimate", blocked, good, f"{len(blocked)} honest cases are newly refused")


def _replay(result: ReplayResult, conn=None) -> GateResult:
    problems = [
        f"{flip.record}{_facts(conn, flip.record)}: {flip.was} -> {flip.now} ({flip.verdict}"
        + (f", breaks {', '.join(flip.invariants)})" if flip.invariants else ")")
        for flip in (*result.of("legit_blocked"), *result.of("violating"))
    ]
    problems += [f"new breach: {v.invariant} {v.subject}" for v in result.new_violations]
    good = (
        f"{len(result.flips)} outcomes change: {len(result.of('prevented'))} breaches prevented,"
        f" {len(result.of('conformant'))} wrongly refused requests now allowed"
    )
    bad = (
        f"{len(result.of('legit_blocked'))} honest requests would have been refused,"
        f" {len(result.new_violations)} new breaches"
    )
    return _result("replay", problems, good, bad)
