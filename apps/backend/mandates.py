from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import (
    Field,
    PositiveInt,
    ValidationError,
    computed_field,
    create_model,
    model_validator,
)

from apps.backend.broker import Broker, session_header, session_id
from apps.backend.draft_api import resolve_ticker
from apps.backend.lab import inspect_draft, validate_draft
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
from packages.mandate_check import check_code


class MandateView(Mandate):
    @computed_field
    @property
    def check(self) -> dict | None:
        if self.executor == "python" and self.script.strip():
            return check_code(self.script)
        return None


class Create(Definition):
    parameters: Values = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def draft_description(cls, data):
        if (
            isinstance(data, dict)
            and data.get("executor") == "python"
            and not str(data.get("script", "")).strip()
            and not str(data.get("description", "")).strip()
        ):
            return {**data, "description": data.get("name")}
        return data


class Command(Model):
    revision: PositiveInt = Field(strict=True)


class Cancel(Command):
    confirmed: bool = Field(default=False, strict=True)


class Start(Command):
    confirmation: str | None = None


class Configure(Command):
    parameters: Values


class FromVersion(Command):
    source_version_id: UUID


class Copy(FromVersion):
    account_id: Text
    instrument_id: Text


class Replace(FromVersion):
    confirmation: str | None = None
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
    401: "STALE_SESSION",
    404: "MANDATE_NOT_FOUND VERSION_NOT_FOUND INSTRUMENT_NOT_FOUND",
    409: "MANDATE_LOCKED VERSION_IMMUTABLE INVALID_TRANSITION ACTIVE_MANDATE_CONFLICT STALE_REVISION SWITCH_IN_PROGRESS",
    422: "INVALID_PARAMETERS INVALID_DEFINITION CODE_DEFECT",
    503: "ADAPTER_UNAVAILABLE RUNTIME_UNAVAILABLE STORAGE_UNAVAILABLE",
}


def register_mandates(app: FastAPI, broker: Broker):
    router = APIRouter(
        prefix="/api/v1/mandates",
        tags=["Поручения"],
        dependencies=[Depends(session_header)],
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
    def create(request: Request, body: Create) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            if body.executor == "python":
                return engine.python.create(
                    Definition(**body.model_dump(exclude={"parameters"})), body.parameters
                )
            if body.template_id and engine is broker.mock:
                raise Problem("INVALID_DEFINITION", "Подключите брокера")
            return engine.create(
                Definition(**body.model_dump(exclude={"parameters"})), body.parameters
            )

    @router.get("")
    def listing(
        request: Request,
        account_id: str | None = None,
        instrument_id: str | None = None,
        status: Status | None = None,
    ) -> list[MandateView]:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            return engine.listing(account_id, instrument_id, status)

    @router.get("/{mid}")
    def read(request: Request, mid: UUID) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            return engine.read(mid)

    @router.patch("/{mid}")
    def edit(request: Request, mid: UUID, body: Edit) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            try:
                if engine._get(mid).executor == "python":
                    return engine.python.edit(
                        mid,
                        body.revision,
                        body.model_dump(exclude_unset=True, exclude={"revision"}),
                    )
                if body.executor == "python":
                    raise Problem("INVALID_DEFINITION", "Создайте Python-поручение")
                return engine.edit(
                    mid, body.revision, body.model_dump(exclude_unset=True, exclude={"revision"})
                )
            except ValidationError as exc:
                raise Problem("INVALID_DEFINITION", "Проверьте определение") from exc

    @router.post("/{mid}/copy", status_code=201)
    def copy(request: Request, mid: UUID, body: Copy) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            m = engine._get(mid)
            if m.executor == "python":
                engine._guard(m, body.revision)
                copied = engine.python.create(
                    m.definition().model_copy(
                        update={"account_id": body.account_id, "instrument_id": body.instrument_id}
                    ),
                    m.find(body.source_version_id).parameters,
                    mid,
                )
                if validation := m.find(body.source_version_id).generation_info.get("validation"):
                    engine._get(copied.id).versions[0].generation_info = {
                        "validation": validation.copy()
                    }
                return engine.read(copied.id)
            return engine.copy(
                mid, body.source_version_id, body.revision, body.account_id, body.instrument_id
            )

    @router.get("/{mid}/history")
    def history(request: Request, mid: UUID):
        with broker.scope(session_id(request), allow_mock=True) as e:
            e._get(mid)
            with broker.database.transaction() as c:
                rows = c.execute(
                    "SELECT revision,version,author,at FROM draft_history WHERE mandate=? ORDER BY revision DESC",
                    (str(mid),),
                ).fetchall()
                return [{"revision": r, "version": v, "author": a, "at": t} for r, v, a, t in rows]

    @router.get("/{mid}/events")
    def events(request: Request, mid: UUID, version_id: UUID | None = None) -> list[Event]:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            return engine.events(mid, version_id)

    @router.get("/{mid}/versions")
    def versions(request: Request, mid: UUID) -> list[MandateVersion]:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            return engine.read(mid).versions

    @router.post("/{mid}/versions", status_code=201)
    def new_version(request: Request, mid: UUID, body: FromVersion) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            return engine.new_version(mid, body.source_version_id, body.revision)

    path = "/{mid}/versions/{vid}"

    @router.get(path)
    def version(request: Request, mid: UUID, vid: UUID) -> MandateVersion:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            return engine.read(mid).find(vid)

    @router.patch(path)
    def configure(request: Request, mid: UUID, vid: UUID, body: Configure) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            return (engine.python if engine._get(mid).executor == "python" else engine).configure(
                mid, vid, body.revision, body.parameters
            )

    @router.post(path + "/validate")
    def validate(request: Request, mid: UUID, vid: UUID, body: Command) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            if engine._get(mid).executor == "python":
                m = engine._get(mid)
                engine._guard(m, body.revision)
                if m.find(vid).status != Status.DRAFT:
                    raise Problem("INVALID_TRANSITION", "Проверить можно только черновик")
                resolve_ticker(engine, m, bool(broker.live))
                return engine.python.configure(
                    mid,
                    vid,
                    body.revision,
                    inspect_source=inspect_draft,
                    simulate=lambda m, v, values: validate_draft(app.state.simulate, m, v, values),
                )
            return engine.configure(mid, vid, body.revision)

    @router.post(path + "/start")
    def start(request: Request, mid: UUID, vid: UUID, body: Start) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            if engine._get(mid).executor == "python":
                return engine.python.start(mid, vid, body.revision, body.confirmation)
            if engine is not broker.mock:
                return engine.start(mid, vid, body.revision, confirmation=body.confirmation)
            return engine.start(mid, vid, body.revision)

    @router.post(path + "/replace")
    def replace(request: Request, mid: UUID, vid: UUID, body: Replace) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            if engine._get(mid).executor == "python":
                return engine.python.start(
                    mid,
                    vid,
                    body.revision,
                    body.confirmation,
                    (body.source_mandate_id, body.source_version_id, body.source_revision),
                )
            if engine._get(body.source_mandate_id).executor == "python":
                raise Problem("INVALID_TRANSITION", "Сначала остановите Python-поручение")
            return engine.start(
                mid,
                vid,
                body.revision,
                (body.source_mandate_id, body.source_version_id, body.source_revision),
            )

    @router.post(
        path + "/reconcile", summary="Повторить сверку связанной заявки без размещения и отмены"
    )
    def reconcile(request: Request, mid: UUID, vid: UUID) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            if engine is broker.mock:
                engine.read(mid).find(vid)
                raise Problem("INVALID_TRANSITION", "Нет заявки брокера.")
            return engine.reconcile(mid, vid)

    @router.post(
        path + "/cancel",
        responses={202: {"model": Mandate, "description": "Остановка не подтверждена"}},
    )
    def cancel(
        request: Request, mid: UUID, vid: UUID, body: Cancel, response: Response
    ) -> MandateView:
        with broker.scope(session_id(request), allow_mock=True) as engine:
            if engine._get(mid).executor == "python":
                card = engine.python.cancel(mid, vid, body.revision)
                if card.find(vid).status == Status.CANCELLING:
                    response.status_code = 202
                return card
            card = (
                engine.cancel(mid, vid, body.revision)
                if engine is broker.mock
                else engine.cancel(mid, vid, body.revision, body.confirmed)
            )
            if card.find(vid).status == Status.CANCELLING:
                response.status_code = 202
            return card

    @router.get(path + "/diagnostics")
    def diagnostics(request: Request, mid: UUID, vid: UUID, after: int = 0):
        with broker.scope(session_id(request), allow_mock=True) as engine:
            v = engine.read(mid).find(vid)
            rows = engine.events(mid, vid)[max(0, after) : max(0, after) + 100]
            return {
                "runtime": v.runtime_info,
                "state": v.state,
                "events": rows,
                "cursor": max(0, after) + len(rows),
            }

    app.include_router(router)
