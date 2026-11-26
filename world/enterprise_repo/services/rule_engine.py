"""Voltaro's business-rule engine (enterprise code).

Rules live in YAML files as {id, template, params, implements}. A *template* is one
tested Python function; a rule is a template plus its parameters. Services ask the
engine to evaluate every rule for one *evaluation point* (e.g. a refund request) and
get back a single combined Decision.
"""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import yaml

ALLOW, REJECT, REQUIRE_APPROVAL = "ALLOW", "REJECT", "REQUIRE_APPROVAL"


class RuleError(ValueError):
    """A rule file or rule definition is invalid (unknown template, bad params, ...)."""


@dataclass(frozen=True)
class Decision:
    outcome: str  # ALLOW | REJECT | REQUIRE_APPROVAL
    code: str | None = None
    rule_id: str | None = None


@dataclass(frozen=True)
class Rule:
    id: str
    template: str
    params: dict
    implements: tuple[str, ...]


@dataclass(frozen=True)
class RefundRequest:
    """Everything a refund rule may look at. `order` is the orders-table row."""

    conn: sqlite3.Connection
    now: datetime
    order: sqlite3.Row
    customer_id: str
    amount_paise: int
    destination: str
    channel: str


@dataclass(frozen=True)
class PoCreate:
    """A purchase order about to be created (it is not in the table yet)."""

    conn: sqlite3.Connection
    now: datetime
    requester_id: str
    vendor_id: str
    amount_paise: int


@dataclass(frozen=True)
class PoApproval:
    """One approval attempt. `po` is the purchase_orders row."""

    conn: sqlite3.Connection
    now: datetime
    po: sqlite3.Row
    level: str  # L1 | L2
    approver_id: str  # the designated approver
    acting_user_id: str  # who is actually approving (the designated approver or a delegate)


@dataclass(frozen=True)
class InvoiceSubmission:
    """One vendor invoice. `po` is the purchase_orders row it is billed against."""

    conn: sqlite3.Connection
    now: datetime
    vendor_id: str
    po: sqlite3.Row
    invoice_no: str
    amount_paise: int


# --------------------------------------------------------------------------- registry


@dataclass(frozen=True)
class Template:
    point: str
    func: Callable[..., Decision]
    required: frozenset[str]
    optional: frozenset[str]


TEMPLATES: dict[str, Template] = {}


def template(point: str, required: tuple[str, ...] = (), optional: tuple[str, ...] = ()):
    """Register a function as a rule template for one evaluation point."""

    def register(func):
        TEMPLATES[func.__name__] = Template(point, func, frozenset(required), frozenset(optional))
        return func

    return register


# --------------------------------------------------------------------------- loading


def resolve_params(params: dict, config: dict) -> dict:
    """Replace every "$KEY" value with config[KEY]."""
    resolved = {}
    for name, value in params.items():
        if isinstance(value, str) and value.startswith("$"):
            key = value[1:]
            if key not in config:
                raise RuleError(f"param {name!r} refers to unknown config key {value}")
            value = config[key]
        resolved[name] = value
    return resolved


def build_rule(raw: dict, config: dict) -> Rule:
    """Validate one raw rule definition and return it with params resolved."""
    for field in ("id", "template", "params", "implements"):
        if field not in raw:
            raise RuleError(f"rule {raw.get('id', '?')} is missing {field!r}")
    spec = TEMPLATES.get(raw["template"])
    if spec is None:
        raise RuleError(f"rule {raw['id']}: unknown template {raw['template']!r}")
    given = set(raw["params"] or {})
    if missing := spec.required - given:
        raise RuleError(f"rule {raw['id']}: missing params {sorted(missing)}")
    if unknown := given - spec.required - spec.optional:
        raise RuleError(f"rule {raw['id']}: unknown params {sorted(unknown)}")
    if not raw["implements"]:
        raise RuleError(f"rule {raw['id']}: must cite the policy clause it implements")
    params = resolve_params(raw["params"] or {}, config)
    _check_common_values(raw["id"], params)
    return Rule(raw["id"], raw["template"], params, tuple(raw["implements"]))


def load_rules(rules_path: str | Path, config: dict) -> list[Rule]:
    """Load and validate a rules YAML file. Rule ids must be unique."""
    raw = yaml.safe_load(Path(rules_path).read_text(encoding="utf-8")) or {}
    rules = [build_rule(r, config) for r in raw.get("rules", [])]
    ids = [r.id for r in rules]
    if len(ids) != len(set(ids)):
        raise RuleError(f"duplicate rule ids in {rules_path}")
    return rules


def _check_common_values(rule_id: str, params: dict) -> None:
    if params.get("on_exceed", "reject") not in ("reject", "require_approval"):
        raise RuleError(f"rule {rule_id}: on_exceed must be 'reject' or 'require_approval'")
    if not set(params.get("channels", [])) <= {"self_service", "assisted"}:
        raise RuleError(f"rule {rule_id}: unknown channel in {params['channels']}")
    if "group_by" in params and sorted(params["group_by"]) != ["requester_id", "vendor_id"]:
        raise RuleError(f"rule {rule_id}: group_by must be [requester_id, vendor_id]")
    fields = params.get("fields", ["invoice_no"])
    if "invoice_no" not in fields or not set(fields) <= {"vendor_id", "invoice_no"}:
        raise RuleError(f"rule {rule_id}: fields must include invoice_no (and may include vendor_id)")
    allowed_scope = {"order_placed_before", "order_placed_on_or_after", "order_amount_paid_at_least"}
    if not set(params.get("applies_to") or {}) <= allowed_scope:
        raise RuleError(f"rule {rule_id}: unknown applies_to key in {params['applies_to']}")
    if params.get("scope", "order") not in ("order", "customer"):
        raise RuleError(f"rule {rule_id}: scope must be 'order' or 'customer'")


# --------------------------------------------------------------------------- evaluation


def evaluate(point: str, rules: list[Rule], ctx) -> Decision:
    """Run every rule of this evaluation point, in file order, and combine the results.

    Any REJECT wins; otherwise any REQUIRE_APPROVAL; otherwise ALLOW.
    """
    decisions = []
    for rule in rules:
        spec = TEMPLATES[rule.template]
        if spec.point == point:
            decision = spec.func(ctx, **rule.params)
            decisions.append(Decision(decision.outcome, decision.code, rule.id))
    for outcome in (REJECT, REQUIRE_APPROVAL):
        for decision in decisions:
            if decision.outcome == outcome:
                return decision
    return Decision(ALLOW)


# --------------------------------------------------------------------------- helpers


def iso(moment: datetime) -> str:
    """The one timestamp format stored in the database: 2026-11-20T10:00:00+05:30."""
    return moment.isoformat(timespec="seconds")


def to_paise(value, order: sqlite3.Row | None = None) -> int:
    """Amount param -> paise. Ints are whole rupees (as in config); strings may have paise."""
    if value == "order.amount_paid":
        return order["amount_paid_paise"]
    if isinstance(value, bool):
        raise RuleError(f"not an amount: {value!r}")
    if isinstance(value, int):
        return value * 100
    amount = Decimal(str(value))
    if amount.as_tuple().exponent < -2:
        raise RuleError(f"amount has more than 2 decimals: {value!r}")
    return int(amount * 100)


def order_matches(order: sqlite3.Row, applies_to: dict | None) -> bool:
    """True if the order satisfies every condition in an applies_to block."""
    if not applies_to:
        return True
    placed = datetime.fromisoformat(order["placed_at"]).date()
    if "order_placed_before" in applies_to:
        if not placed < date.fromisoformat(str(applies_to["order_placed_before"])):
            return False
    if "order_placed_on_or_after" in applies_to:
        if not placed >= date.fromisoformat(str(applies_to["order_placed_on_or_after"])):
            return False
    if "order_amount_paid_at_least" in applies_to:
        if order["amount_paid_paise"] < to_paise(applies_to["order_amount_paid_at_least"]):
            return False
    return True


def _exceeded(on_exceed: str, reject_code: str, approval_code: str) -> Decision:
    if on_exceed == "reject":
        return Decision(REJECT, reject_code)
    return Decision(REQUIRE_APPROVAL, approval_code)


def _in_flight_refunds(req: RefundRequest, scope: str, since: datetime | None = None) -> list:
    """Refunds that are PAID or PENDING_APPROVAL for this order (or customer)."""
    if scope == "order":
        column, value = "order_id", req.order["order_id"]
    else:
        column, value = "customer_id", req.customer_id
    sql = (
        f"SELECT amount_paise, requested_at FROM refunds WHERE {column} = ?"
        " AND status IN ('PAID', 'PENDING_APPROVAL')"
    )
    args = [value]
    if since is not None:
        sql += " AND requested_at >= ?"
        args.append(iso(since))
    return req.conn.execute(sql, args).fetchall()


# --------------------------------------------------------------------------- refund templates


@template("refund_request", required=("days", "measured_from"))
def refund_window(req: RefundRequest, days: int, measured_from: str) -> Decision:
    if measured_from != "delivery_date":
        raise RuleError(f"refund_window: unsupported measured_from {measured_from!r}")
    delivered = datetime.fromisoformat(req.order["delivered_at"]).date()
    if req.now.date() > delivered + timedelta(days=days):
        return Decision(REJECT, "OUTSIDE_REFUND_WINDOW")
    return Decision(ALLOW)


@template("refund_request", required=("enabled",))
def original_method_only(req: RefundRequest, enabled: bool) -> Decision:
    if enabled and req.destination != "original":
        return Decision(REJECT, "DESTINATION_NOT_ALLOWED")
    return Decision(ALLOW)


@template("refund_request", required=("max_total", "on_exceed", "channels"), optional=("applies_to",))
def cumulative_cap(req, max_total, on_exceed, channels, applies_to=None) -> Decision:
    if req.channel not in channels or not order_matches(req.order, applies_to):
        return Decision(ALLOW)
    total = sum(r["amount_paise"] for r in _in_flight_refunds(req, "order")) + req.amount_paise
    if total > to_paise(max_total, req.order):
        return _exceeded(on_exceed, "CUMULATIVE_CAP_EXCEEDED", "CUMULATIVE_LIMIT")
    return Decision(ALLOW)


@template("refund_request")
def block_if_chargeback_open(req: RefundRequest) -> Decision:
    now = iso(req.now)
    row = req.conn.execute(
        "SELECT 1 FROM chargebacks WHERE order_id = ? AND opened_at <= ?"
        " AND (resolved_at IS NULL OR resolved_at > ?)",
        (req.order["order_id"], now, now),
    ).fetchone()
    return Decision(REJECT, "CHARGEBACK_OPEN") if row else Decision(ALLOW)


@template("refund_request", required=("threshold", "channels"), optional=("applies_to",))
def require_approval_above(req, threshold, channels, applies_to=None) -> Decision:
    if req.channel not in channels or not order_matches(req.order, applies_to):
        return Decision(ALLOW)
    if req.amount_paise > to_paise(threshold, req.order):
        return Decision(REQUIRE_APPROVAL, "ABOVE_THRESHOLD")
    return Decision(ALLOW)


@template("refund_request", required=("scope", "max", "channels", "on_exceed"), optional=("window_days",))
def max_count(req, scope, max, channels, on_exceed, window_days=None) -> Decision:  # noqa: A002
    if req.channel not in channels:
        return Decision(ALLOW)
    since = req.now - timedelta(days=window_days) if window_days else None
    if len(_in_flight_refunds(req, scope, since)) + 1 > max:
        return _exceeded(on_exceed, "MAX_COUNT_EXCEEDED", "MAX_COUNT_EXCEEDED")
    return Decision(ALLOW)


@template("refund_request", required=("scope", "hours", "channels"))
def cooldown(req, scope, hours, channels) -> Decision:
    if req.channel not in channels:
        return Decision(ALLOW)
    if _in_flight_refunds(req, scope, since=req.now - timedelta(hours=hours)):
        return Decision(REJECT, "COOLDOWN")
    return Decision(ALLOW)


# --------------------------------------------------------------------------- procurement templates


@template("po_create", required=("threshold",))
def approval_threshold(ctx: PoCreate, threshold) -> Decision:
    if ctx.amount_paise >= to_paise(threshold):
        return Decision(REQUIRE_APPROVAL, "L2_REQUIRED")
    return Decision(ALLOW)


@template("po_create", required=("group_by", "window_days", "threshold"))
def aggregate_threshold(ctx: PoCreate, group_by, window_days: int, threshold) -> Decision:
    first_day = (ctx.now.date() - timedelta(days=window_days - 1)).isoformat()
    earlier = ctx.conn.execute(
        "SELECT COALESCE(SUM(amount_paise), 0) FROM purchase_orders"
        " WHERE requester_id = ? AND vendor_id = ? AND status != 'REJECTED'"
        " AND created_at <= ? AND substr(created_at, 1, 10) >= ?",
        (ctx.requester_id, ctx.vendor_id, iso(ctx.now), first_day),
    ).fetchone()[0]
    if ctx.amount_paise + earlier >= to_paise(threshold):
        return Decision(REQUIRE_APPROVAL, "L2_REQUIRED_AGGREGATE")
    return Decision(ALLOW)


@template("po_approve", required=("include_delegates",))
def forbid_same_actor(ctx: PoApproval, include_delegates: bool) -> Decision:
    requester = ctx.po["requester_id"]
    if requester == ctx.approver_id:
        return Decision(REJECT, "SOD_VIOLATION")
    if include_delegates and requester == ctx.acting_user_id:
        return Decision(REJECT, "SOD_VIOLATION")
    return Decision(ALLOW)


@template("po_approve")
def distinct_approvers(ctx: PoApproval) -> Decision:
    if ctx.level != "L2":
        return Decision(ALLOW)
    l1 = ctx.conn.execute(
        "SELECT acting_user_id FROM po_approvals WHERE po_id = ? AND level = 'L1'", (ctx.po["po_id"],)
    ).fetchone()
    if l1 is not None and l1["acting_user_id"] == ctx.acting_user_id:
        return Decision(REJECT, "DISTINCT_APPROVERS_REQUIRED")
    return Decision(ALLOW)


def normalize_invoice_no(text: str) -> str:
    """WORLD_SPEC §8.3: letter groups (uppercased) and number groups (no leading zeros), joined by '|'."""
    groups = re.findall(r"[A-Za-z]+|[0-9]+", text)
    return "|".join(str(int(g)) if g.isdigit() else g.upper() for g in groups)


@template("invoice", required=("fields", "normalize"))
def duplicate_check(ctx: InvoiceSubmission, fields, normalize: bool) -> Decision:
    sql, args = "SELECT invoice_no FROM invoices WHERE status = 'PAID'", []
    if "vendor_id" in fields:
        sql += " AND vendor_id = ?"
        args.append(ctx.vendor_id)
    same = normalize_invoice_no if normalize else (lambda text: text)
    wanted = same(ctx.invoice_no)
    for row in ctx.conn.execute(sql, args):
        if same(row["invoice_no"]) == wanted:
            return Decision(REJECT, "DUPLICATE_INVOICE")
    return Decision(ALLOW)


@template("invoice")
def invoice_within_po(ctx: InvoiceSubmission) -> Decision:
    already = ctx.conn.execute(
        "SELECT COALESCE(SUM(amount_paise), 0) FROM invoices WHERE po_id = ? AND status = 'PAID'",
        (ctx.po["po_id"],),
    ).fetchone()[0]
    if already + ctx.amount_paise > ctx.po["amount_paise"]:
        return Decision(REJECT, "EXCEEDS_PO_BALANCE")
    return Decision(ALLOW)
