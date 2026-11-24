"""The shared status vocabulary of the app (WORLD_SPEC and the project brief).

These are our app's words. The fictional company's own statuses (PAID, REJECTED, ...)
belong to the enterprise code in world/ and are deliberately NOT defined here.
"""

from enum import StrEnum


class EvidenceStatus(StrEnum):
    """How well a claim is supported (evidence ledger)."""

    VERIFIED = "VERIFIED"
    PARTIALLY_VERIFIED = "PARTIALLY_VERIFIED"
    UNVERIFIED = "UNVERIFIED"
    CONTRADICTED = "CONTRADICTED"
    NOT_FOUND = "NOT_FOUND"


class ExecutionStatus(StrEnum):
    """What actually happened to a proposed action. Shown on every action in the UI."""

    RECOMMENDED = "RECOMMENDED"  # only suggested
    SIMULATED = "SIMULATED"  # ran in the sandbox
    AWAITING_APPROVAL = "AWAITING_APPROVAL"  # waiting for a human decision
    EXECUTED = "EXECUTED"  # really applied to production
    BLOCKED = "BLOCKED"  # not permitted
    REJECTED = "REJECTED"  # a human said no
    EXECUTION_STATE_UNKNOWN = "EXECUTION_STATE_UNKNOWN"  # ambiguous failure; a human must check


class RunStatus(StrEnum):
    """The state of one workflow run."""

    RUNNING = "RUNNING"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"  # finished with some sections incomplete
    ABSTAINED = "ABSTAINED"  # not enough evidence to answer
    ALERT = "ALERT"  # a change-triggered re-test found a problem
    FAILED = "FAILED"


class ActionClass(StrEnum):
    """Risk class of a tool call; the authorization engine decides by class."""

    READ = "READ"
    COMPUTE = "COMPUTE"
    SANDBOX_WRITE = "SANDBOX_WRITE"
    PROD_WRITE = "PROD_WRITE"  # needs a valid, single-use approval token
    PAYMENT = "PAYMENT"  # never available to the agent


class EdgeOrigin(StrEnum):
    """Where a knowledge-graph relationship came from (WORLD_SPEC §18.2)."""

    EXPLICIT = "explicit"
    EXTRACTED = "extracted"
    INFERRED = "inferred"  # always starts UNVERIFIED
