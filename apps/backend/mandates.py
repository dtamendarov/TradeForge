from uuid import UUID

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, PositiveInt, ValidationError, create_model

from packages.domain.mandates import (
    Definition,
    Event,
    Mandate,
    MandateVersion,
    Model,
    Problem,
    Status,
    Text,
    Values,
)
from packages.mandate_engine import Engine


class Create(Definition):
    parameters: Values = Field(default_factory=dict)


class Command(Model):
    revision: PositiveInt = Field(strict=True)


class Configure(Command):
    parameters: Values


class FromVersion(Command):
    source_version_id: UUID


class Copy(FromVersion):
    account_id: Text
    instrument_id: Text


class Replace(FromVersion):
    source_mandate_id: UUID
    source_revision: PositiveInt = Field(strict=True)


# Optional fields keep the definition's constraints. Only supplied fields are applied.
Edit = create_model(
    "Edit",
    __base__=Command,
    **{key: (field.rebuild_annotation(), None) for key, field in Definition.model_fields.items()},
)


class Error(Model):
    code: str
    message: str
    details: dict | None = None


CODES = {
    404: "MANDATE_NOT_FOUND VERSION_NOT_FOUND INSTRUMENT_NOT_FOUND",
    409: "MANDATE_LOCKED VERSION_IMMUTABLE INVALID_TRANSITION ACTIVE_MANDATE_CONFLICT STALE_REVISION SWITCH_IN_PROGRESS",
    422: "INVALID_PARAMETERS INVALID_DEFINITION",
    503: "ADAPTER_UNAVAILABLE RUNTIME_UNAVAILABLE",
}


def register_mandates(app: FastAPI, engine: Engine):
    router = APIRouter(
        prefix="/api/v1/mandates",
        tags=["Поручения"],
        responses={code: {"model": Error, "description": names} for code, names in CODES.items()},
    )

    @app.exception_handler(Problem)
    async def problem(request: Request, exc: Problem):
        status = next(number for number, names in CODES.items() if exc.code in names.split())
        return JSONResponse(
            jsonable_encoder(Error(code=exc.code, message=str(exc), details=exc.details)),
            status_code=status,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        details = {}
        code = "INVALID_DEFINITION"
        for error in exc.errors():
            loc = error["loc"][1:]
            if loc and loc[0] == "parameters":
                code = "INVALID_PARAMETERS"
                details[str(loc[1] if len(loc) > 1 else loc[0])] = "Неверный тип параметра"
            else:
                details[".".join(map(str, loc))] = "Проверьте поле"
        return await problem(request, Problem(code, "Ошибка в полях запроса", details))

    @router.post("", status_code=201)
    def create(body: Create) -> Mandate:
        return engine.create(Definition(**body.model_dump(exclude={"parameters"})), body.parameters)

    @router.get("")
    def listing(
        account_id: str | None = None,
        instrument_id: str | None = None,
        status: Status | None = None,
    ) -> list[Mandate]:
        return engine.listing(account_id, instrument_id, status)

    @router.get("/{mid}")
    def read(mid: UUID) -> Mandate:
        return engine.read(mid)

    @router.patch("/{mid}")
    def edit(mid: UUID, body: Edit) -> Mandate:
        try:
            return engine.edit(
                mid, body.revision, body.model_dump(exclude_unset=True, exclude={"revision"})
            )
        except ValidationError as exc:
            raise Problem("INVALID_DEFINITION", "Проверьте определение") from exc

    @router.post("/{mid}/copy", status_code=201)
    def copy(mid: UUID, body: Copy) -> Mandate:
        return engine.copy(
            mid, body.source_version_id, body.revision, body.account_id, body.instrument_id
        )

    @router.get("/{mid}/events")
    def events(mid: UUID, version_id: UUID | None = None) -> list[Event]:
        return engine.events(mid, version_id)

    @router.get("/{mid}/versions")
    def versions(mid: UUID) -> list[MandateVersion]:
        return engine.read(mid).versions

    @router.post("/{mid}/versions", status_code=201)
    def new_version(mid: UUID, body: FromVersion) -> Mandate:
        return engine.new_version(mid, body.source_version_id, body.revision)

    path = "/{mid}/versions/{vid}"

    @router.get(path)
    def version(mid: UUID, vid: UUID) -> MandateVersion:
        return engine.read(mid).find(vid)

    @router.patch(path)
    def configure(mid: UUID, vid: UUID, body: Configure) -> Mandate:
        return engine.configure(mid, vid, body.revision, body.parameters)

    @router.post(path + "/validate")
    def validate(mid: UUID, vid: UUID, body: Command) -> Mandate:
        return engine.configure(mid, vid, body.revision)

    @router.post(path + "/start")
    def start(mid: UUID, vid: UUID, body: Command) -> Mandate:
        return engine.start(mid, vid, body.revision)

    @router.post(path + "/replace")
    def replace(mid: UUID, vid: UUID, body: Replace) -> Mandate:
        return engine.start(
            mid,
            vid,
            body.revision,
            (body.source_mandate_id, body.source_version_id, body.source_revision),
        )

    @router.post(
        path + "/cancel",
        responses={202: {"model": Mandate, "description": "Остановка не подтверждена"}},
    )
    def cancel(mid: UUID, vid: UUID, body: Command, response: Response) -> Mandate:
        card = engine.cancel(mid, vid, body.revision)
        if card.find(vid).status == Status.CANCELLING:
            response.status_code = 202
        return card

    app.include_router(router)
