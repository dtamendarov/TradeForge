import re
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    StrictInt,
    StringConstraints,
    computed_field,
)

from packages.domain import InstrumentId

Scalar = StrictInt | StrictBool | str
Values = dict[str, Scalar]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Key = tuple[str, str, str]


def now():
    return datetime.now(UTC)


class Problem(Exception):
    def __init__(self, code: str, message: str, details=None):
        super().__init__(message)
        self.code, self.details = code, details or {}


class Status(StrEnum):
    DRAFT = "DRAFT"
    READY = "READY"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    CANCELLING = "CANCELLING"
    INTERRUPTED = "INTERRUPTED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Parameter(Model):
    key: Text
    name: Text
    type: Literal[
        "integer", "decimal", "percent", "boolean", "enum", "datetime", "string", "interval", "list"
    ]
    required: StrictBool = True
    unit: str = ""
    default: Scalar | None = None
    minimum: StrictInt | str | None = None
    maximum: StrictInt | str | None = None
    options: list[Text] = []

    def check(self, value, bounds=True):
        if self.type in ("string", "interval", "datetime", "list"):
            if not isinstance(value, str):
                return "Требуется строка"
        elif self.type == "boolean":
            if type(value) is not bool:
                return "Требуется логическое значение"
        elif self.type == "enum":
            if value not in self.options:
                return "Выберите вариант из списка"
        else:
            if self.type == "integer":
                if type(value) is not int:
                    return "Требуется целое число"
            elif not isinstance(value, str) or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
                return "Требуется десятичная строка с точкой"
            if bounds:
                if self.minimum is not None and Decimal(value) < Decimal(self.minimum):
                    return f"Минимум {self.minimum}"
                if self.maximum is not None and Decimal(value) > Decimal(self.maximum):
                    return f"Максимум {self.maximum}"

    def schema_error(self):
        if self.type == "enum" and (
            not self.options or len(set(self.options)) != len(self.options)
        ):
            return "Нужны уникальные варианты"
        if self.options and self.type != "enum":
            return "Варианты допустимы только для перечисления"
        for limit in (self.minimum, self.maximum):
            if limit is not None and (self.type in ("boolean", "enum") or self.check(limit, False)):
                return "Некорректная граница"
        if (
            self.minimum is not None
            and self.maximum is not None
            and Decimal(self.minimum) > Decimal(self.maximum)
        ):
            return "Минимум больше максимума"
        if self.default is not None and (error := self.check(self.default)):
            return f"Значение по умолчанию. {error}"


class Definition(Model):
    executor: Literal["standard", "python"] = "standard"
    template_id: Literal["limit_buy", "single_order"] | None = None
    side: Literal["BUY", "SELL"] = "BUY"
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    name: str
    description: str
    account_id: Text
    instrument_id: InstrumentId
    instruction: str = ""
    algorithm: str = ""
    script: str = ""
    parameter_schema: list[Parameter] = []
    state_schema: dict[Text, Scalar] = {}
    subscription_schema: list[Text] = []

    def check_schema(self):
        seen = set()
        errors = {}
        for p in self.parameter_schema:
            if p.key in seen:
                errors[p.key] = "Повторяющийся ключ"
            elif error := p.schema_error():
                errors[p.key] = error
            seen.add(p.key)
        if len(set(self.subscription_schema)) != len(self.subscription_schema):
            errors["subscription_schema"] = "Повторяющееся событие"
        if errors:
            raise Problem("INVALID_DEFINITION", "Проверьте схемы", errors)

    def issues(self, values: Values, complete=False):
        known = {p.key: p for p in self.parameter_schema}
        errors = {k: "Неизвестный параметр" for k in values if k not in known}
        for key, p in known.items():
            if key in values:
                if error := p.check(values[key]):
                    errors[key] = error
            elif complete and p.required and p.default is None:
                errors[key] = "Обязательное поле"
        return errors

    def checked(self, values: Values, complete=False):
        self.check_schema()
        if complete:
            missing = {
                k: "Обязательное поле"
                for k in ("name", "description", "instruction", "algorithm", "script")
                if not getattr(self, k).strip()
            }
            if missing:
                raise Problem("INVALID_DEFINITION", "Заполните определение", missing)
        if errors := self.issues(values, complete):
            raise Problem("INVALID_PARAMETERS", "Проверьте параметры", errors)
        defaults = {p.key: p.default for p in self.parameter_schema if p.default is not None}
        return defaults | values


class MandateState(BaseModel):
    phase: str | None = None
    state: dict = {}


class Change(BaseModel):
    key: str
    name: str
    unit: str
    previous: Scalar | None
    new: Scalar | None


class MandateVersion(MandateState):
    generation_info: dict = {}
    runtime_info: dict = {}
    order_chain: list[dict] = Field(default_factory=list)
    execution: dict | None = Field(
        default=None,
        description="Проверка и сверка собственной лимитной заявки",
        json_schema_extra={
            "properties": {
                "client_id": {"type": "string", "format": "uuid"},
                "external_id": {"type": ["string", "null"]},
                "status": {"type": "string"},
                "uncertain": {"type": "boolean"},
                "filled_lots": {"type": "integer"},
                "remaining_lots": {"type": "integer"},
                "checked_at": {"type": "string", "format": "date-time"},
                "cancel_requested": {"type": "boolean"},
                "trades": {"type": "array", "items": {"type": "object"}},
            }
        },
    )
    interrupted_at: datetime | None = None
    interrupted_from: Status | None = None
    interruption_reason: str | None = None
    observing: bool = False
    can_start: bool = False
    blocked_reason: str | None = None
    snapshot_schema: int = 1
    id: UUID = Field(default_factory=uuid4)
    mandate_id: UUID
    version: int
    parent_version_id: UUID | None = None
    parameters: dict[str, JsonValue]
    status: Status = Status.DRAFT
    change_description: str = "Первоначальная конфигурация"
    created_at: datetime = Field(default_factory=now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    finish_reason: str | None = None
    changes: list[Change] = []
    issues: dict[str, str] = {}
    message: str | None = None


class Mandate(Definition):
    id: UUID = Field(default_factory=uuid4)
    broker_id: str
    ticker: str
    sdk_version: str = "1"
    source_mandate_id: UUID | None = None
    active_version_id: UUID | None = None
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)
    locked_at: datetime | None = None
    definition_fixed: bool = False

    @property
    def preparing(self):
        return (
            not self.definition_fixed
            and not self.locked_at
            and all(v.status == Status.DRAFT for v in self.versions)
        )

    revision: int = 1
    versions: list[MandateVersion] = []

    @computed_field
    @property
    def script_hash(self) -> str:
        return sha256(self.script.encode("utf-8")).hexdigest()

    @property
    def key(self) -> Key:
        return self.broker_id, self.account_id, self.instrument_id

    def definition(self):
        return Definition(**{k: getattr(self, k) for k in Definition.model_fields})

    def find(self, vid: UUID):
        for v in self.versions:
            if v.id == vid:
                return v
        raise Problem("VERSION_NOT_FOUND", "Версия не найдена в этом поручении")

    def compare(self, old, new):
        return [
            Change(key=p.key, name=p.name, unit=p.unit, previous=old.get(p.key), new=new.get(p.key))
            for p in self.parameter_schema
            if old.get(p.key) != new.get(p.key)
        ]


class Event(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: UUID = Field(default_factory=uuid4)
    timestamp: datetime = Field(default_factory=now)
    operation: str
    actor: Literal["user", "system", "agent"]
    mandate_id: UUID
    version_id: UUID
    before: Status | None
    after: Status
    result: str
    reason: str | None = None
    operation_id: UUID = Field(default_factory=uuid4)
    source_version_id: UUID | None = None
    candidate_version_id: UUID | None = None
    error_type: str | None = None
    error_message: str | None = None
    handler: str | None = None
    line: int | None = None
    code_excerpt: str | None = None
    sdk_response: dict | None = None
