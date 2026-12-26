"""Model output is data. Authority and lifecycle fields live outside these schemas."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt, model_validator

Text = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"\S")]
Missing = Literal[
    "instrument",
    "side",
    "order_type",
    "budget",
    "quantity",
    "quantity_unit",
    "trigger",
    "reference_price",
    "repetition",
    "candle_interval",
    "position_scope",
    "initial_stop",
    "exit_rule",
    "schedule",
    "timezone",
    "target_mandate",
]


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Text


class Clarify(Result):
    kind: Literal["CLARIFY"]
    intent: Text
    target: Text | None
    missing_fields: list[Missing] = Field(min_length=1)
    questions: dict[Missing, Text]

    @model_validator(mode="after")
    def match_fields(self) -> Self:
        if sorted(self.missing_fields) != sorted(self.questions):
            raise ValueError("Question IDs must match missing fields")
        return self


class Route(Result):
    kind: Literal["ROUTE"]
    intent: Literal["generate", "modify", "explain", "action", "copy"]
    complex: bool
    instrument_id: Text | None = None


class Plan(Result):
    kind: Literal["PLAN"]
    instrument: Text
    entry: Text
    actions: Text
    repetition: Text
    exit_rule: Text
    position_scope: Text
    parameters: dict[str, JsonValue]
    subscriptions: list[str]
    timers: list[str]
    examples: list[Text] = Field(min_length=1)


class Candidate(Result):
    kind: Literal["CANDIDATE"]
    title: Text
    description: Text
    source: str = Field(min_length=1, max_length=262144)
    parameters: dict[str, JsonValue]


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    side: Literal["BUY", "SELL"]
    lots: PositiveInt | None = None
    order_type: Literal["MARKET", "LIMIT"]
    limit_price: str | None = None


class Generated(Candidate):
    facts: list[Text] = Field(default_factory=list)
    instrument_id: Text | None = None
    lot_size: PositiveInt | None = Field(default=None, strict=True)
    order: Order | None = None
    shares: PositiveInt | None = Field(default=None, strict=True)


class Change(Result):
    kind: Literal["PARAMETER_CHANGE"]
    version_id: UUID
    old: dict[str, JsonValue]
    new: dict[str, JsonValue] = Field(min_length=1)


class Answer(Result):
    kind: Literal["ANSWER"]
    facts: list[str]


class Action(Result):
    kind: Literal["ACTION_PROPOSAL"]
    action: Literal["start", "replace", "cancel"]
    mandate_id: UUID
    version_id: UUID


class Unsupported(Result):
    kind: Literal["UNSUPPORTED"]
    reason_code: Text
    minimum_amount: PositiveInt | float | None = None

    @model_validator(mode="after")
    def check_amount(self) -> Self:
        if self.reason_code == "BUDGET_BELOW_LOT" and not (
            self.minimum_amount and self.minimum_amount > 0
        ):
            raise ValueError("Missing minimum_amount")
        return self


class Blocked(Result):
    kind: Literal["BLOCKED"]
    reason: Text
    next_action: Text


ROUTES = {
    "baseline": Candidate | Clarify,
    "intake": Route | Clarify,
    "plan": Plan | Clarify,
    "generate": Generated | Clarify,
    "modify": Change | Clarify,
    "fix": Generated | Clarify,
    "action": Action | Clarify,
    "explain": Answer | Clarify,
}


def output(stage):
    return Annotated[ROUTES[stage] | Unsupported | Blocked, Field(discriminator="kind")]
