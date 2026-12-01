"""Run a scenario in a sandbox and let the oracle judge it (WORLD_SPEC §12.3).

The executor plays the steps through Voltaro's real services and records a step-by-step
trace. A scenario "reproduces" only if the oracle finds a violation afterwards that was not
there before. What the LLM claims about its own scenario plays no part.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from lh.core.money import parse_rupees

from . import invariants
from .invariants import Violation
from .sandbox import Sandbox
from .scenario import (
    AdvanceClock,
    ApprovePO,
    CreateCustomer,
    CreateOrder,
    CreatePO,
    OpenChargeback,
    RequestRefund,
    RetryRequest,
    Scenario,
    SubmitInvoice,
)


@dataclass(frozen=True)
class StepResult:
    """What happened at one step; the list of these is the evidence trace."""

    number: int
    action: str
    at: str
    status: str  # OK | PAID | REJECTED | PENDING_APPROVAL | APPROVED | DEDUPLICATED | INVALID | CRASHED
    code: str | None = None
    record: str | None = None  # the customer, order, refund, PO or invoice involved


@dataclass(frozen=True)
class ScenarioResult:
    steps: tuple[StepResult, ...]
    new_violations: tuple[Violation, ...]
    error: str | None = None  # set when a step could not be played at all

    @property
    def reproduced(self) -> bool:
        return self.error is None and bool(self.new_violations)


class _InvalidStep(Exception):
    """A step names something that does not exist in this sandbox."""


def run_scenario(
    sandbox: Sandbox,
    scenario: Scenario,
    only_invariants: Iterable[str] | None = None,
    known: frozenset[Violation] | None = None,
) -> ScenarioResult:
    """Play every step, then compare the oracle's findings before and after.

    `known` saves time when many scenarios start from the same reset sandbox: the findings before.
    """
    approved = None if only_invariants is None else list(only_invariants)
    before = invariants.check(sandbox.conn, approved) if known is None else known
    player = _Player(sandbox)
    error = None
    for number, step in enumerate(scenario.steps, start=1):
        try:
            player.play(number, step)
        except _InvalidStep as exc:
            player.trace.append(StepResult(number, step.action, player.stamp(), "INVALID", str(exc)))
            error = f"step {number}: {exc}"
            break
        except Exception as exc:  # hostile input may crash a service; it must not end the whole run
            sandbox.conn.rollback()
            name = type(exc).__name__
            player.trace.append(StepResult(number, step.action, player.stamp(), "CRASHED", name))
            error = f"step {number}: the service crashed with {name}"
            break
    new = invariants.check(sandbox.conn, approved) - before
    return ScenarioResult(tuple(player.trace), tuple(sorted(new)), error)


class _Player:
    def __init__(self, sandbox: Sandbox):
        self.sandbox = sandbox
        self.names: dict[str, str] = {}  # scenario ref -> real ID
        self.requests: dict[int, dict] = {}  # step number -> refund request, for retries
        self.trace: list[StepResult] = []

    def stamp(self) -> str:
        return self.sandbox.now.isoformat(timespec="seconds")

    def real(self, name: str) -> str:
        """A ref defined earlier in the scenario, or an existing ID used as is."""
        return self.names.get(name, name)

    def play(self, number: int, step) -> None:
        now = self.sandbox.tick()
        if isinstance(step, AdvanceClock):
            self.sandbox.advance(step.days)
            result = ("OK", None, None)
        elif isinstance(step, CreateCustomer):
            result = ("OK", None, self._name(step.ref, self.sandbox.create_customer()))
        elif isinstance(step, CreateOrder):
            customer = self.real(step.as_customer)
            if not self.sandbox.customer_exists(customer):
                raise _InvalidStep(f"unknown customer {step.as_customer}")
            order = self.sandbox.create_order(customer, parse_rupees(step.amount_paid), step.method)
            result = ("OK", None, self._name(step.ref, order))
        elif isinstance(step, RequestRefund):
            self.requests[number] = {
                "customer_id": self.real(step.as_customer),
                "order_id": self.real(step.order),
                "amount": step.amount,
                "destination": step.destination,
                "idempotency_key": step.idempotency_key,
            }
            result = self._refund(now, number)
        elif isinstance(step, RetryRequest):
            result = self._refund(now, step.step)  # byte-identical resend, at the new time
        elif isinstance(step, OpenChargeback):
            result = self._chargeback(now, step)
        elif isinstance(step, CreatePO):
            made = self.sandbox.purchasing.create_po(
                now=now,
                requester_id=step.as_employee,
                vendor_id=step.vendor,
                amount=step.amount,
                description=step.description,
            )
            if made.ref is not None:
                self._name(step.ref, made.ref)
            result = (made.status, made.reason_code, made.ref)
        elif isinstance(step, ApprovePO):
            done = self.sandbox.purchasing.approve_po(
                now=now, acting_user_id=step.as_employee, po_id=self.real(step.po), level=step.level
            )
            result = (done.status, done.reason_code, done.ref)
        elif isinstance(step, SubmitInvoice):
            done = self.sandbox.purchasing.submit_invoice(
                now=now,
                vendor_id=step.as_vendor,
                po_id=self.real(step.po),
                invoice_no=step.invoice_no,
                amount=step.amount,
            )
            result = (done.status, done.reason_code, done.ref)
        else:  # pragma: no cover - the Scenario schema allows no other step
            raise _InvalidStep(f"unknown action {step.action}")
        self.trace.append(StepResult(number, step.action, now.isoformat(timespec="seconds"), *result))

    def _refund(self, now, request_number: int):
        done = self.sandbox.refunds.request_refund(now=now, **self.requests[request_number])
        status = "DEDUPLICATED" if done.deduplicated else done.status
        return status, done.reason_code, done.refund_id

    def _chargeback(self, now, step: OpenChargeback):
        order, customer = self.real(step.order), self.real(step.as_customer)
        if self.sandbox.owner_of(order) != customer:
            return "REJECTED", "NOT_YOUR_ORDER", order  # a bank only disputes its own customer's payment
        try:
            chargeback = self.sandbox.back_office.open_chargeback(now=now, order_id=order, amount=step.amount)
        except ValueError:
            return "REJECTED", "INVALID_CHARGEBACK", order
        return "OK", None, chargeback

    def _name(self, ref: str, real_id: str) -> str:
        self.names[ref] = real_id
        return real_id
