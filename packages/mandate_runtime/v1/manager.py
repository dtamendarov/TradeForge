from threading import Thread
from time import monotonic
from uuid import uuid4

from packages.domain.mandates import Problem, Status
from packages.mandate_check import require_valid
from packages.mandate_engine import Engine

from .channel import Channel, HandlerError, connect
from .clock import Clocks
from .contract import HANDLERS, definition, resolve
from .execution import policy, preflight
from .failure import diagnostic
from .run import STOP, Run, pending


def draft_definition(body, *, previous=None):
    if body.template_id is not None:
        raise Problem("INVALID_DEFINITION", "Выберите один исполнитель")
    if body.script.strip():
        # A schema helps the editor, but a parse error must not discard the source.
        try:
            return definition(body)
        except Problem:
            # Keep editable inputs while correcting incomplete source.
            if previous is not None:
                return body.model_copy(
                    update={
                        "parameter_schema": previous.parameter_schema,
                        "state_schema": {},
                        "subscription_schema": [],
                    }
                )
    # Incomplete code must not inherit an executable schema.
    return body.model_copy(
        update={"parameter_schema": [], "state_schema": {}, "subscription_schema": []}
    )


def risk_spec(sdk, m, version, spec):
    validation = version.generation_info.get("validation", {})
    if not validation:
        return spec
    instrument = sdk.get_instrument(m.instrument_id)
    if instrument.lot_size != validation["lot_size"]:
        raise Problem("INVALID_PARAMETERS", "Размер лота изменился. Проверьте объём.")
    order = validation.get("order")
    if not order:
        return spec
    if spec.get("execution") or not getattr(
        instrument, order["order_type"].lower() + "_available", False
    ):
        raise Problem("INVALID_PARAMETERS", "Тип заявки недоступен или изменился режим исполнения.")
    fields = {"lots": version.parameters.get("lots")}
    if order["order_type"] == "LIMIT":
        fields["limit_price"] = version.parameters.get("limit_price")
    return {**spec, "execution": policy({**order, **fields, "repeats": 1})}


class Manager:
    def __init__(self, engine, market):
        self.engine = engine
        self.market = market
        self.runs = {}
        self.preparing = set()
        self.connect = connect
        self.mono = monotonic
        engine.python = self

    def create(self, body, params, source=None):
        e = self.engine
        if hasattr(e, "adapter") and body.account_id != e.db.account:
            raise Problem("INVALID_DEFINITION", "Выберите текущий счёт")
        return Engine.create(e, draft_definition(body), params, source)

    def edit(self, mid, revision, patch):
        e = self.engine
        m = e._get(mid)
        if m.key in self.preparing:
            raise Problem("SWITCH_IN_PROGRESS", "Идёт подготовка")
        body = draft_definition(m.definition().model_copy(update=patch), previous=m)
        if body.executor != "python" or body.account_id != m.account_id and hasattr(e, "adapter"):
            raise Problem("INVALID_DEFINITION", "Создайте копию")
        Engine.edit(e, mid, revision, body.model_dump())
        for v in m.versions:
            v.runtime_info = {}
            v.issues = {}
            v.parameters = {
                p.key: v.parameters.get(p.key, p.default)
                for p in body.parameter_schema
                if p.key in v.parameters or p.default is not None
            }
        return e.read(mid)

    def configure(self, mid, vid, rev, params=None, *, inspect_source=None, simulate=None):
        e = self.engine
        m = e._get(mid)
        e._guard(m, rev)
        v = m.find(vid)
        info = {}
        if params is None:
            if not m.script.strip():
                raise Problem(
                    "INVALID_DEFINITION",
                    "Добавьте код Python-поручения через «Редактировать определение».",
                    {"script": "Добавьте класс Mandate"},
                )
            require_valid(m.script)
            definition(m.definition())
            values = m.checked(v.parameters, True)
            if inspect_source and "validation" in v.generation_info:
                inspect_source(m, v, e.sdk.get_capabilities())
            try:
                spec = resolve(m, values, e.sdk.get_capabilities())
            except Problem:
                raise
            except Exception as exc:
                raise Problem(
                    "INVALID_PARAMETERS", "Проверьте параметры, подписки и расписания"
                ) from exc
            try:
                Channel(m.script, spec["name"], uuid4(), 0, self.connect).close()
            except Exception as exc:
                if (
                    inspect_source
                    and "validation" in v.generation_info
                    and isinstance(exc, ValueError)
                    and str(exc) == "HANDLER_ERROR"
                ):
                    hint = "Worker отклонил загрузку класса. Проверьте импорты и объявления."
                    raise Problem(
                        "CODE_DEFECT",
                        hint,
                        {
                            "stage": "load",
                            "code": "LOAD_FAILED",
                            "handler": None,
                            "line": None,
                            "column": None,
                            "field": "script",
                            "expected": "ready",
                            "actual": "rejected",
                            "hint": hint,
                        },
                    ) from exc
                raise Problem(
                    "RUNTIME_UNAVAILABLE", "Изоляция недоступна или загрузка класса отклонена"
                ) from exc
            risk = preflight(e.sdk, m, risk_spec(e.sdk, m, v, spec))
            if simulate and "validation" in v.generation_info:
                simulate(m, v, values)
            info = {
                "risk": risk,
                "spec": spec,
                "confirmation": str(uuid4()),
                "revision": rev + 1,
            }
        Engine.configure(e, mid, vid, rev, params)
        v.runtime_info = info
        return e.read(mid)

    def start(self, mid, vid, rev, confirmation, expected=None):
        e = self.engine
        db = e.db
        with db.lock:
            m = e._get(mid)
            v = m.find(vid)
            e._guard(m, rev)
            if (
                v.status != Status.READY
                or not confirmation
                or v.runtime_info.get("confirmation") != confirmation
            ):
                raise Problem("STALE_REVISION", "Повторите подтверждение запуска")
            require_valid(m.script)
            if m.key in self.preparing:
                raise Problem("SWITCH_IN_PROGRESS", "Идёт подготовка")
            src = e._source(m, expected)
            if not src and db.occupied(m.key):
                raise Problem("ACTIVE_MANDATE_CONFLICT", "Дождитесь сверки заявок")
            old = self.runs.get(src[1].id) if src else None
            if src and (not old or src[0] != m and hasattr(e, "adapter")):
                raise Problem("ACTIVE_MANDATE_CONFLICT", "Сначала отмените прежнее поручение")
            spec = resolve(m, v.parameters, e.sdk.get_capabilities())
            if spec != v.runtime_info["spec"]:
                raise Problem("STALE_REVISION", "Повторите проверку")
            execution_spec = risk_spec(e.sdk, m, v, spec)
            current = preflight(e.sdk, m, execution_spec)
            if (
                current
                and current["margin_enabled"]
                and not v.runtime_info.get("risk", {}).get("margin_enabled")
            ):
                raise Problem(
                    "STALE_REVISION", "Изменились условия займа. Повторите проверку версии."
                )
            if old and pending(e, old.m):
                raise Problem(
                    "ACTIVE_MANDATE_CONFLICT", "Открытые заявки", {"objects": pending(e, old.m)}
                )
            links = {
                "operation_id": uuid4(),
                "source_version_id": old.v.id if old else None,
                "candidate_version_id": vid,
            }
            e._record(m, v, "start", status=Status.STARTING, **links)
            e._touch(m)
            db.commit()
            revision = m.revision
            self.preparing.add(m.key)
        run = None
        locked = False
        try:
            run = Run(self, m, v, execution_spec)
            run.prepare()
            same = old and old.m.id == mid
            if old:
                old.swapping = True
                old.lock.acquire()
                locked = True
                old.collect()
                # Events already consumed by the running instance are part of its snapshot.
                run.collect()
                run.queue = type(run.queue)(x for x in run.queue if x[-1] not in old.seen)
                if not old.alive() or old.blocked or pending(e, old.m):
                    raise Problem("ACTIVE_MANDATE_CONFLICT", "Изменились обязательства или данные")
            if same:
                changed = [x.key for x in m.compare(old.v.parameters, v.parameters)]
                if (
                    any(spec["parameters"][k].get("dependent") for k in changed)
                    and "on_parameters_changed" not in spec["methods"]
                ):
                    raise Problem("INVALID_PARAMETERS", "Нужен обработчик переноса состояния")
                state = run.invoke(
                    "on_parameters_changed",
                    {"old": old.v.parameters, "new": v.parameters, "changed": changed},
                    state=old.v.state,
                )
            else:
                state = run.invoke(
                    "on_start", state={k: d["default"] for k, d in spec["state"].items()}
                )
            run.collect()
            with db.lock:
                e._guard(m, revision)
                if (
                    v.status != Status.STARTING
                    or run.blocked
                    or db.owners.get(m.key) != (expected[:2] if expected else None)
                    or old
                    and (not old.alive() or pending(e, old.m))
                ):
                    raise Problem("STALE_REVISION", "Изменился владелец, подписки или заявки")
                at = e.sdk.clock()
                run.clocks = Clocks(spec, at, self.mono(), old.clocks if same else None)
                if same:
                    permitted = {
                        (d["event"], d.get("instrument", mid), d.get("interval"))
                        for d in spec["subscriptions"]
                    }

                    def common(item):
                        method, data, *_ = item
                        return any(
                            HANDLERS[k] == method
                            and getattr(data, "instrument_id", m.instrument_id)
                            == (m.instrument_id if iid == mid else iid)
                            and getattr(data, "interval", None) == interval
                            for k, iid, interval in permitted
                        )

                    buffered = [x for x in old.queue if common(x)]
                    copied = {x[-1] for x in buffered}
                    run.queue = type(run.queue)(
                        buffered + [x for x in run.queue if x[-1] not in copied]
                    )
                if old:
                    e._finish(
                        old.m,
                        old.v,
                        Status.CANCELLED,
                        "VERSION_REPLACED" if same else "MANDATE_REPLACED",
                        at,
                        **links,
                    )
                m.locked_at = m.locked_at or at
                m.active_version_id = v.id
                v.started_at = at
                v.state = state
                v.runtime_info.pop("failure", None)
                v.runtime_info.update(run=str(run.id), generation=run.generation, sequence=0)
                v.runtime_info.pop("confirmation", None)
                db.owners[m.key] = (mid, vid)
                db.generations[m.key] = run.generation
                e._record(m, v, "activate", status=Status.RUNNING, actor="system", **links)
                e._touch(m)
                db.commit()
                self.runs[vid] = run
                if old:
                    self.runs.pop(old.v.id, None)
                    old.dead = True
        except Exception as exc:
            if run:
                run.close()
            with db.lock:
                m = e._get(mid)
                v = m.find(vid)
                if old:
                    old.m = e._get(old.m.id)
                    old.v = old.m.find(old.v.id)
                if v.status == Status.STARTING:
                    if run and isinstance(exc, (HandlerError, TimeoutError)):
                        failure = diagnostic(run, exc, getattr(run, "method", "prepare"))
                        v.runtime_info["failure"] = failure
                        links.update(failure)
                    e._record(m, v, "prepare", status=Status.READY, result="failed", **links)
                    e._touch(m)
                    db.commit()
            if isinstance(exc, Problem):
                raise
            raise Problem(
                "RUNTIME_UNAVAILABLE", "Не удалось подготовить исполнителя или данные"
            ) from exc
        finally:
            self.preparing.discard(m.key)
            if locked:
                old.swapping = False
                old.lock.release()
        if old:
            old.callback("on_finish", {"reason": old.v.finish_reason})
            old.close()
        return e.read(mid)

    def end(self, run, status, reason, *, details=None):
        e = self.engine
        with e.db.lock:
            if self.runs.pop(run.v.id, None) is None:
                return
            run.dead = True
            if status == Status.INTERRUPTED:
                run.v.interrupted_at = e.sdk.clock()
                run.v.interruption_reason = reason
            if details:
                run.v.runtime_info["failure"] = details
            e._finish(run.m, run.v, status, reason, e.sdk.clock(), **(details or {}))
            if status == Status.INTERRUPTED:
                run.v.message = "Данные недоступны. Во время разрыва локальный стоп не проверялся."
            e.db.commit()
        try:
            if status == Status.COMPLETED:
                run.callback("on_finish", {"reason": reason, "status": status})
        finally:
            run.close()

    def cancel(self, mid, vid, revision):
        e = self.engine
        with e.db.lock:
            m = e._get(mid)
            v = m.find(vid)
            e._guard(m, revision)
            if v.status not in (
                Status.RUNNING,
                Status.CANCELLING,
                Status.INTERRUPTED,
                Status.FAILED,
            ):
                raise Problem("INVALID_TRANSITION", "Версия остановлена")
            run = self.runs.pop(vid, None)
            if run:
                run.dead = True
            if v.status == Status.RUNNING:
                e._record(m, v, "cancel", status=Status.CANCELLING)
            e._touch(m)
            e.db.commit()
        try:
            result = e.sdk.cancel_mandate(mid)
            with e.db.lock:
                if not result.unsettled and v.status == Status.CANCELLING:
                    e._finish(m, v, Status.CANCELLED, "USER_CANCELLED", e.sdk.clock())
                    e.db.commit()
        finally:
            if run:
                if run.lock.acquire(timeout=STOP):
                    run.callback("on_cancel", {"reason": "USER_CANCELLED"})
                    run.callback("on_finish", {"reason": "USER_CANCELLED", "status": v.status})
                    run.lock.release()
                run.close()
        return e.read(mid)

    def poll(self):
        for m in tuple(self.engine.db.mandates.values()):
            if m.executor == "python" and m.active_version_id:
                v = m.find(m.active_version_id)
                if v.status == Status.CANCELLING and not pending(self.engine, m):
                    with self.engine.db.lock:
                        if v.status == Status.CANCELLING:
                            self.engine._finish(
                                m, v, Status.CANCELLED, "USER_CANCELLED", self.engine.sdk.clock()
                            )
                            self.engine.db.commit()
        for run in tuple(self.runs.values()):
            if not run.lock.locked() and not run.swapping:
                Thread(target=run.tick, daemon=True).start()

    def shutdown(self):
        for run in tuple(self.runs.values()):
            run.close()
        self.runs.clear()
