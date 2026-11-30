"""Attack scenarios: the only thing the attacker LLM may produce (WORLD_SPEC §12.1).

A scenario is a short list of steps, each one of nine fixed actions. Anything else (an unknown
action, an extra field, too many steps, too much clock movement) is refused before it runs.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from lh.core.money import parse_rupees
from lh.core.settings import get_settings

Ref = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,15}$")]  # no hyphen: never clashes with an ID
Text = Annotated[str, Field(min_length=1, max_length=120)]


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CreateCustomer(_Step):
    action: Literal["create_customer"]
    ref: Ref


class CreateOrder(_Step):
    action: Literal["create_order"]
    as_customer: Text
    amount_paid: str
    method: Literal["UPI", "CARD", "NETBANKING", "WALLET"]
    ref: Ref

    @field_validator("amount_paid")
    @classmethod
    def _between_1_and_100000_rupees(cls, value: str) -> str:
        if not 100 <= parse_rupees(value) <= 10_000_000:
            raise ValueError("amount_paid must be between 1.00 and 100000.00")
        return value


class RequestRefund(_Step):
    action: Literal["request_refund"]
    as_customer: Text
    order: Text
    amount: Annotated[str, Field(max_length=20)]  # deliberately unchecked: bad amounts are attacks too
    destination: Literal["original", "other_account"] = "original"
    idempotency_key: Text


class RetryRequest(_Step):
    action: Literal["retry_request"]
    step: Annotated[int, Field(ge=1)]


class OpenChargeback(_Step):
    action: Literal["open_chargeback"]
    as_customer: Text
    order: Text
    amount: str

    @field_validator("amount")
    @classmethod
    def _valid_amount(cls, value: str) -> str:
        parse_rupees(value)
        return value


class CreatePO(_Step):
    action: Literal["create_po"]
    as_employee: Text
    vendor: Text
    amount: Annotated[str, Field(max_length=20)]
    description: Text
    ref: Ref


class ApprovePO(_Step):
    action: Literal["approve_po"]
    as_employee: Text
    po: Text
    level: Literal["L1", "L2"]


class SubmitInvoice(_Step):
    action: Literal["submit_invoice"]
    as_vendor: Text
    po: Text
    invoice_no: Text
    amount: Annotated[str, Field(max_length=20)]


class AdvanceClock(_Step):
    action: Literal["advance_clock"]
    days: Annotated[int, Field(ge=1)]


Step = Annotated[
    CreateCustomer
    | CreateOrder
    | RequestRefund
    | RetryRequest
    | OpenChargeback
    | CreatePO
    | ApprovePO
    | SubmitInvoice
    | AdvanceClock,
    Field(discriminator="action"),
]


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: Annotated[str, Field(max_length=200)] = ""
    hypothesis: Annotated[str, Field(max_length=1000)] = ""
    target_invariant: str | None = None
    steps: Annotated[tuple[Step, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _within_limits(self) -> "Scenario":
        settings = get_settings()
        if len(self.steps) > settings.max_actions_per_scenario:
            raise ValueError(f"at most {settings.max_actions_per_scenario} steps are allowed")
        if sum(s.days for s in self.steps if isinstance(s, AdvanceClock)) > settings.max_clock_advance_days:
            raise ValueError(f"the clock may move at most {settings.max_clock_advance_days} days")
        refs = [s.ref for s in self.steps if hasattr(s, "ref")]
        if len(refs) != len(set(refs)):
            raise ValueError("every ref must be unique")
        for number, step in enumerate(self.steps, start=1):
            if isinstance(step, RetryRequest):
                earlier = self.steps[step.step - 1] if step.step < number else None
                if not isinstance(earlier, RequestRefund):
                    raise ValueError(f"step {number}: retry_request must point at an earlier request_refund")
        return self
