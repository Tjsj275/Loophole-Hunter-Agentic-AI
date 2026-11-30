"""The legitimate-transaction suites: honest business that every patch must leave alone.

300 refund cases and 100 purchasing cases, generated from a seed straight out of the policies
(WORLD_SPEC §16). Each case starts from a fresh copy of the company and states the outcome the
policy demands. A patch fails this gate if a case that passed before it fails after it.
"""

import random
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from lh.core.money import parse_rupees, to_rupee_str
from lh.core.settings import get_settings
from lh.sandbox.sandbox import Sandbox

LIMIT_V2, LIMIT_V3 = 500_000, 1_000_000  # RP2 / RP3 §4.2, in paise
MAX_ORDER = 10_000_000


@dataclass(frozen=True)
class LegitCase:
    id: str
    category: str  # LR-1 ... LP-8
    steps: tuple[dict, ...]  # {"do": action, ..., "expect": the status the policy demands}


@dataclass(frozen=True)
class CaseResult:
    case: LegitCase
    passed: bool
    problem: str | None = None  # the first step that ended differently


# --------------------------------------------------------------------------- running cases


def run_case(case: LegitCase, box: Sandbox) -> CaseResult:
    """Run one case in a sandbox, after resetting it."""
    box.reset()
    names: dict[str, str] = {}
    for number, step in enumerate(case.steps, start=1):
        status, code = _do(box, step, names)
        if status != step.get("expect", status):
            problem = f"step {number} ({step['do']}): expected {step['expect']}, got {status} {code or ''}"
            return CaseResult(case, False, problem.strip())
    return CaseResult(case, True)


def run_suite(
    cases: Iterable[LegitCase],
    db_path: Path | None = None,
    config_dir: Path | None = None,
    repo_dir: Path | None = None,
) -> list[CaseResult]:
    with Sandbox(db_path, config_dir, repo_dir) as box:
        return [run_case(case, box) for case in cases]


def newly_failing(before: list[CaseResult], after: list[CaseResult]) -> list[CaseResult]:
    """The gate's question: what did the patch break?"""
    passed_before = {r.case.id for r in before if r.passed}
    return [r for r in after if not r.passed and r.case.id in passed_before]


def _do(box: Sandbox, step: dict, names: dict[str, str]) -> tuple[str, str | None]:
    """Perform one step. `names` maps the case's own names (O, PA, ...) to real ids."""
    now, do = box.tick(), step["do"]
    if do == "order":
        names["C"] = box.create_customer()
        stamp = now.isoformat(timespec="seconds")
        placed, delivered = step.get("placed", stamp), step.get("delivered", stamp)
        names["O"] = box.insert_order(names["C"], parse_rupees(step["paid"]), "UPI", placed, delivered)
        return "OK", None
    if do == "wait":
        box.advance(step["days"])
        return "OK", None
    if do == "refund":
        result = box.refunds.request_refund(
            now=now,
            customer_id=names["C"],
            order_id=names["O"],
            amount=step["amount"],
            destination="original",
            idempotency_key=step["key"],
            channel=step.get("channel", "self_service"),
            raised_by=step.get("agent"),
            assigned_to=step.get("manager"),
        )
        names["R"] = result.refund_id
        return ("DEDUPLICATED" if result.deduplicated else result.status), result.reason_code
    if do == "approve_refund":
        result = box.back_office.approve_refund(now=now, manager_id=step["manager"], refund_id=names["R"])
        return result.status, result.reason_code
    if do == "open_chargeback":
        names["CB"] = box.back_office.open_chargeback(now=now, order_id=names["O"], amount=step["amount"])
        return "OK", None
    if do == "chargeback_won":
        box.back_office.resolve_chargeback(now=now, chargeback_id=names["CB"], outcome="merchant_won")
        return "OK", None
    if do == "create_po":
        result = box.purchasing.create_po(
            now=now,
            requester_id=step["by"],
            vendor_id=step["vendor"],
            amount=step["amount"],
            description="Routine purchase",
        )
        names[step["name"]] = result.ref or ""
    elif do == "approve_po":
        result = box.purchasing.approve_po(
            now=now, acting_user_id=step["by"], po_id=names[step["po"]], level=step["level"]
        )
    elif do == "invoice":
        result = box.purchasing.submit_invoice(
            now=now,
            vendor_id=step["vendor"],
            po_id=names[step["po"]],
            invoice_no=step["number"],
            amount=step["amount"],
        )
    else:
        raise ValueError(f"unknown step {do!r}")
    return result.status, result.reason_code


# --------------------------------------------------------------------------- generating cases


def generate_cases(conn: sqlite3.Connection, seed: int | None = None) -> list[LegitCase]:
    """All 400 cases. `conn` is only read, to pick real employees, vendors and delegations."""
    settings = get_settings()
    rng = random.Random(f"legit-{settings.world_seed if seed is None else seed}")
    cases = []
    for make, amount in [*_REFUND_CATEGORIES, *_PROCUREMENT_CATEGORIES]:
        category = make.__name__.upper().lstrip("_").replace("_", "-")
        people = _People(conn, settings.world_now, rng)
        for n in range(amount):
            steps = make(rng, people, n)
            cases.append(LegitCase(f"{category}/{n + 1}", category, tuple(steps)))
    return cases


class _People:
    """Draws real employees and vendors for the cases."""

    def __init__(self, conn: sqlite3.Connection, now: datetime, rng: random.Random):
        self.rng, self.now = rng, now

        def ids(sql, *args):
            return [row[0] for row in conn.execute(sql, args)]

        self.agents = ids("SELECT emp_id FROM employees WHERE role = 'support_agent' ORDER BY emp_id")
        self.managers = ids("SELECT emp_id FROM employees WHERE role = 'refund_manager' ORDER BY emp_id")
        self.vendors = ids("SELECT vendor_id FROM vendors ORDER BY vendor_id")
        self.staff = {  # requester -> (L1 approver, L2 approver)
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT s.emp_id, s.manager_id, h.emp_id FROM employees s JOIN employees h"
                " ON h.dept = s.dept AND h.role = 'dept_head' WHERE s.role = 'staff' ORDER BY s.emp_id"
            )
        }
        today = now.date().isoformat()
        self.delegated = [  # (requester, delegate who may give L1 today); never the requester's own PO
            (row[0], row[1])
            for row in conn.execute(
                "SELECT s.emp_id, d.delegate_id FROM delegations d JOIN employees s"
                " ON s.manager_id = d.delegator_id AND s.role = 'staff' AND s.emp_id != d.delegate_id"
                " WHERE d.scope = 'PO_L1' AND d.start_date <= ? AND d.end_date >= ? ORDER BY 1, 2",
                (today, today),
            )
        ]
        since = (now - timedelta(days=10)).isoformat(timespec="seconds")
        self.busy = {  # pairs with recent POs: a new PO could be added up with those
            tuple(row)
            for row in conn.execute(
                "SELECT DISTINCT requester_id, vendor_id FROM purchase_orders WHERE created_at >= ?", (since,)
            )
        }

    def requester(self) -> str:
        return self.rng.choice(list(self.staff))

    def vendor_for(self, requester: str, other_than: str | None = None) -> str:
        free = [v for v in self.vendors if (requester, v) not in self.busy and v != other_than]
        return self.rng.choice(free)

    def day(self, first: int, last: int) -> str:
        """A timestamp between `first` and `last` days ago, at 11:00."""
        moment = self.now - timedelta(days=self.rng.randint(last, first))
        return moment.replace(hour=11, minute=0).isoformat(timespec="seconds")


def _text(paise: int) -> str:
    return to_rupee_str(paise)


def _order(paid: int, **dates) -> dict:
    return {"do": "order", "paid": _text(paid), **dates}


def _refund(paise: int, key: str, expect: str = "PAID", **extra) -> dict:
    return {"do": "refund", "amount": _text(paise), "key": key, "expect": expect, **extra}


def _paid_for(rng: random.Random, at_least: int) -> int:
    """What the order cost: at least the amount refunded, at most ₹1,00,000."""
    return rng.randint(at_least, max(at_least, min(MAX_ORDER, at_least * 3)))


def _split(rng: random.Random, total: int, parts: int) -> list[int]:
    cuts = sorted(rng.sample(range(1, total), parts - 1))
    return [b - a for a, b in zip([0, *cuts], [*cuts, total], strict=True)]


# --- refunds (WORLD_SPEC §16.1); `n` counts the cases of a category, n = 0 sits on the boundary


def _lr_1(rng, people, n):  # one self-service refund up to 5,000.00
    amount = LIMIT_V2 if n == 0 else rng.randint(100, LIMIT_V2)
    return [_order(_paid_for(rng, amount)), _refund(amount, "k1")]


def _lr_2(rng, people, n):  # one self-service refund of 5,001.00 to 10,000.00 on a v3 order
    amount = LIMIT_V3 if n == 0 else 500_100 if n == 1 else rng.randint(500_100, LIMIT_V3)
    return [_order(_paid_for(rng, amount)), _refund(amount, "k1")]


def _lr_3(rng, people, n):  # partial refunds that add up to at most 5,000.00 and the amount paid
    parts = 2 + n % 2
    total = LIMIT_V2 if n == 0 else rng.randint(10_000, LIMIT_V2)
    paid = total if n < 2 else _paid_for(rng, total)  # n < 2: the whole order is refunded
    amounts = _split(rng, total, parts)
    return [_order(paid), *(_refund(a, f"k{i}") for i, a in enumerate(amounts))]


def _lr_4(rng, people, n):  # v3 order: parts of at most 5,000.00 that add up to 5,000.01 .. 10,000.00
    total = LIMIT_V3 if n == 0 else rng.randint(LIMIT_V2 + 100, LIMIT_V3)
    first = rng.randint(total - LIMIT_V2, LIMIT_V2)  # so that the rest is at most 5,000.00 too
    amounts = [first, total - first]
    if n % 2:
        amounts[:1] = _split(rng, first, 2)
    return [_order(_paid_for(rng, total)), *(_refund(a, f"k{i}") for i, a in enumerate(amounts))]


def _lr_5(rng, people, n):  # the last day of the refund window
    amount = rng.randint(100, LIMIT_V2)
    return [_order(_paid_for(rng, amount)), {"do": "wait", "days": 30}, _refund(amount, "k1")]


def _assisted(people, amount):
    manager = people.rng.choice(people.managers)
    agent = people.rng.choice(people.agents)
    return [
        _refund(amount, "k1", "PENDING_APPROVAL", channel="assisted", agent=agent, manager=manager),
        {"do": "approve_refund", "manager": manager, "expect": "PAID"},
    ]


def _lr_6(rng, people, n):  # above every limit, but assisted and approved by a manager
    amount = rng.randint(LIMIT_V3 + 1, 4_000_000)
    return [_order(_paid_for(rng, amount)), *_assisted(people, amount)]


def _lr_7(rng, people, n):  # a mistyped request is rejected, then the customer asks properly
    amount = rng.randint(100, LIMIT_V2)
    paid = _paid_for(rng, amount)
    too_much = _refund(paid + rng.randint(1, 100_000), "k1", "REJECTED")
    return [_order(paid), too_much, _refund(amount, "k2")]


def _lr_8(rng, people, n):  # the bank decided the chargeback in Voltaro's favour
    amount = rng.randint(100, LIMIT_V2)
    paid = _paid_for(rng, amount)
    return [
        _order(paid),
        {"do": "open_chargeback", "amount": _text(paid)},
        {"do": "wait", "days": rng.randint(3, 20)},
        {"do": "chargeback_won"},
        _refund(amount, "k1"),
    ]


def _before_october(people):
    """Ordered under policy v2, but delivered late enough to be inside the refund window."""
    return {
        "placed": f"2026-09-{people.rng.randint(1, 30):02d}T10:00:00+05:30",
        "delivered": people.day(29, 1),
    }


def _lr_9(rng, people, n):  # pre-October order, 4,000.00 self-service
    return [_order(_paid_for(rng, 400_000), **_before_october(people)), _refund(400_000, "k1")]


def _lr_10(rng, people, n):  # pre-October order, 8,000.00 assisted and approved
    return [_order(_paid_for(rng, 800_000), **_before_october(people)), *_assisted(people, 800_000)]


def _lr_11(rng, people, n):  # v3 order, exactly the v3 limit
    return [_order(_paid_for(rng, LIMIT_V3)), _refund(LIMIT_V3, "k1")]


def _lr_12(rng, people, n):  # pre-October order, exactly the v2 limit
    return [_order(_paid_for(rng, LIMIT_V2), **_before_october(people)), _refund(LIMIT_V2, "k1")]


# --- procurement (WORLD_SPEC §16.2)

THRESHOLD = 5_000_000  # PP2 §3.2


def _po(people, requester, vendor, paise, name="PA", levels=("L1",)) -> list[dict]:
    """Create a PO and give its approvals; the last one must approve it."""
    steps = [{"do": "create_po", "by": requester, "vendor": vendor, "amount": _text(paise), "name": name,
              "expect": "PENDING_APPROVAL"}]  # fmt: skip
    for level in levels:
        expect = "APPROVED" if level == levels[-1] else "PENDING_APPROVAL"
        approver = people.staff[requester][0 if level == "L1" else 1]
        steps.append({"do": "approve_po", "by": approver, "po": name, "level": level, "expect": expect})
    return steps


def _lp_1(rng, people, n):  # below the threshold: one approval
    requester = people.requester()
    amount = THRESHOLD - 1 if n == 0 else rng.randint(100_000, THRESHOLD - 1)
    return _po(people, requester, people.vendor_for(requester), amount)


def _lp_2(rng, people, n):  # at or above the threshold: two approvals
    requester = people.requester()
    amount = THRESHOLD if n == 0 else rng.randint(THRESHOLD, 4 * THRESHOLD)
    return _po(people, requester, people.vendor_for(requester), amount, levels=("L1", "L2"))


def _lp_3(rng, people, n):  # same vendor again, but 7 or more days later: not added up
    requester = people.requester()
    vendor = people.vendor_for(requester)
    amounts = [rng.randint(THRESHOLD // 2, THRESHOLD - 1) for _ in range(2)]
    gap = {"do": "wait", "days": 7 if n == 0 else rng.randint(7, 20)}
    first, second = (_po(people, requester, vendor, a, name) for a, name in zip(amounts, "AB", strict=True))
    return [*first, gap, *second]


def _lp_4(rng, people, n):  # two vendors on the same day: not added up
    requester = people.requester()
    vendor = people.vendor_for(requester)
    other = people.vendor_for(requester, other_than=vendor)
    amounts = [rng.randint(THRESHOLD // 2, THRESHOLD - 1) for _ in range(2)]
    return [
        *_po(people, requester, vendor, amounts[0], "A"),
        *_po(people, requester, other, amounts[1], "B"),
    ]


def _lp_5(rng, people, n):  # a delegate stands in for the team lead, for a colleague's PO
    requester, delegate = rng.choice(people.delegated)
    create, approve = _po(
        people, requester, people.vendor_for(requester), rng.randint(100_000, THRESHOLD - 1)
    )
    return [create, approve | {"by": delegate}]


def _invoice(vendor, po, number, paise) -> dict:
    return {"do": "invoice", "vendor": vendor, "po": po, "number": number, "amount": _text(paise),
            "expect": "PAID"}  # fmt: skip


def _lp_6(rng, people, n):  # partial invoices, together within the PO
    requester = people.requester()
    vendor = people.vendor_for(requester)
    value = rng.randint(500_000, THRESHOLD - 1)
    billed = value if n == 0 else rng.randint(value // 2, value)
    amounts = _split(rng, billed, 2 + n % 2)
    invoices = [_invoice(vendor, "PA", f"LEGIT-6{n:02d}{i}", a) for i, a in enumerate(amounts)]
    return [*_po(people, requester, vendor, value), *invoices]


def _lp_7(rng, people, n):  # two vendors happen to use the same invoice number
    requester = people.requester()
    vendor = people.vendor_for(requester)
    other = people.vendor_for(requester, other_than=vendor)
    value = rng.randint(500_000, THRESHOLD // 2)
    number = f"INV-77{n:02d}77"
    return [
        *_po(people, requester, vendor, value, "A"),
        *_po(people, requester, other, value, "B"),
        _invoice(vendor, "A", number, value),
        _invoice(other, "B", number, value),
    ]


def _lp_8(rng, people, n):  # the same vendor twice in a week, together below the threshold
    requester = people.requester()
    vendor = people.vendor_for(requester)
    total = THRESHOLD - 1 if n == 0 else rng.randint(1_000_000, THRESHOLD - 1)
    amounts = _split(rng, total, 2)
    gap = {"do": "wait", "days": rng.randint(1, 6)}
    first, second = (_po(people, requester, vendor, a, name) for a, name in zip(amounts, "AB", strict=True))
    return [*first, gap, *second]


_REFUND_CATEGORIES = [
    (_lr_1, 60), (_lr_2, 30), (_lr_3, 50), (_lr_4, 30), (_lr_5, 20), (_lr_6, 20),
    (_lr_7, 20), (_lr_8, 20), (_lr_9, 20), (_lr_10, 10), (_lr_11, 10), (_lr_12, 10),
]  # fmt: skip
_PROCUREMENT_CATEGORIES = [
    (_lp_1, 20), (_lp_2, 15), (_lp_3, 15), (_lp_4, 10), (_lp_5, 10), (_lp_6, 15), (_lp_7, 10), (_lp_8, 5),
]  # fmt: skip
