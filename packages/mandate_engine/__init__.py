from uuid import UUID, uuid4

from packages.domain.mandates import (
    Definition,
    Event,
    Mandate,
    MandateState,
    MandateVersion,
    Problem,
    Status,
    now,
)
from packages.mandate_engine.ports import MemoryStore, Runtime, Store
from packages.trading_sdk import TradingSDK


class Engine:
    def __init__(self, sdk: TradingSDK, broker: str, runtime: Runtime, store: Store | None = None):
        self.sdk = sdk
        self.broker = broker
        self.runtime = runtime
        self.db = store or MemoryStore()

    def _get(self, mid):
        if mid not in self.db.mandates:
            raise Problem("MANDATE_NOT_FOUND", "Поручение не найдено")
        return self.db.mandates[mid]

    def _guard(self, m, revision):
        if any(v.snapshot_schema != 1 for v in m.versions):
            raise Problem(
                "INVALID_TRANSITION", "Несовместимая схема состояния. Доступен только просмотр."
            )
        if m.key in self.db.busy:
            raise Problem(
                "SWITCH_IN_PROGRESS", "Операция на этом счёте и инструменте ещё не завершена"
            )
        if m.revision != revision:
            raise Problem("STALE_REVISION", "Карточка устарела. Проверьте обновлённые данные.")

    def _record(
        self, m, v, operation, *, status=None, actor="user", reason=None, result="ok", **links
    ):
        before = None if operation in ("create", "copy", "new_version") else v.status
        if status:
            v.status = status
            if status != Status.DRAFT:
                m.definition_fixed = True
        self.db.events.append(
            Event(
                operation=operation,
                actor=actor,
                mandate_id=m.id,
                version_id=v.id,
                before=before,
                after=v.status,
                result=result,
                reason=reason,
                **links,
            )
        )

    @staticmethod
    def _touch(m):
        m.updated_at = now()
        m.revision += 1

    def read(self, mid):
        with self.db.lock:
            m = self._get(mid).model_copy(deep=True)
            if m.executor == "python":
                for obj in self.sdk.objects(mid):
                    row = obj.model_dump(mode="json", exclude={"context"})
                    row["trades"] = [t.model_dump(mode="json") for t in self.sdk.executions(obj)]
                    m.find(UUID(obj.context.version_id)).order_chain.append(row)
                for v in m.versions:
                    run = self.python.runs.get(v.id)
                    if run:
                        v.runtime_info.update(
                            queue=len(run.queue),
                            last_good=run.last_good.isoformat() if run.last_good else None,
                            timers=run.clocks.snapshot(),
                            sources=run.blocked or "READY",
                        )
            for v in m.versions:
                if v.status == Status.READY and not m.template_id:
                    v.can_start = m.key not in self.db.owners
                    if not v.can_start:
                        v.blocked_reason = "Инструмент занят. Требуется подтверждение замены."
            return m

    def listing(self, account_id=None, instrument_id=None, status=None):
        with self.db.lock:
            return [
                self.read(m.id)
                for m in self.db.mandates.values()
                if (account_id is None or m.account_id == account_id)
                and (instrument_id is None or m.instrument_id == instrument_id)
                and (status is None or any(v.status == status for v in m.versions))
            ]

    def events(self, mid, vid=None):
        with self.db.lock:
            m = self._get(mid)
            if vid:
                m.find(vid)
            return [
                e
                for e in self.db.events
                if e.mandate_id == mid and (not vid or e.version_id == vid)
            ]

    def create(self, definition: Definition, parameters, source=None):
        values = definition.checked(parameters)
        instrument = self.sdk.get_instrument(definition.instrument_id)
        m = Mandate(
            **definition.model_dump(),
            broker_id=self.broker,
            ticker=instrument.ticker,
            source_mandate_id=source,
        )
        v = MandateVersion(mandate_id=m.id, version=1, parameters=values)
        m.versions.append(v)
        with self.db.lock:
            self.db.mandates[m.id] = m
            self._record(m, v, "copy" if source else "create")
            return self.read(m.id)

    def copy(self, mid, vid, revision, account_id, instrument_id):
        with self.db.lock:
            m = self._get(mid)
            self._guard(m, revision)
            v = m.find(vid)
            definition = m.definition()
            definition.account_id = account_id
            definition.instrument_id = instrument_id
            return self.create(definition, v.parameters, mid)

    def edit(self, mid, revision, patch):
        with self.db.lock:
            m = self._get(mid)
            self._guard(m, revision)
            if not m.preparing:
                raise Problem("MANDATE_LOCKED", "Определение зафиксировано. Создайте копию.")
            definition = Definition(**(m.definition().model_dump() | patch))
            definition.check_schema()
            if definition.instrument_id or m.instrument_id or m.executor != "python":
                m.ticker = self.sdk.get_instrument(definition.instrument_id).ticker
            self._touch(m)
            for key in Definition.model_fields:
                setattr(m, key, getattr(definition, key))
            for v in m.versions:
                v.issues = m.issues(v.parameters, True)
                self._record(m, v, "edit", status=Status.DRAFT)
            return self.read(mid)

    def new_version(self, mid, vid, revision, *, actor="user"):
        with self.db.lock:
            m = self._get(mid)
            self._guard(m, revision)
            m.find(vid)
            if any(v.status == Status.DRAFT for v in m.versions):
                return self.read(mid)
            parent = m.versions[-1]
            v = MandateVersion(
                mandate_id=mid,
                version=len(m.versions) + 1,
                parent_version_id=parent.id,
                parameters=parent.parameters.copy(),
                change_description=f"Копия v{parent.version}",
                issues=parent.issues.copy(),
                generation_info={"validation": parent.generation_info["validation"]}
                if "validation" in parent.generation_info
                else {},
            )
            m.versions.append(v)
            self._touch(m)
            self._record(m, v, "new_version", actor=actor)
            return self.read(mid)

    def configure(self, mid, vid, revision, parameters=None):
        with self.db.lock:
            m = self._get(mid)
            self._guard(m, revision)
            v = m.find(vid)
            validate = parameters is None
            if validate and v.status != Status.DRAFT:
                raise Problem("INVALID_TRANSITION", "Проверить можно только черновик")
            if v.status != Status.DRAFT:
                raise Problem("VERSION_IMMUTABLE", "Конфигурация уже использована")
            try:
                if validate:
                    self.sdk.get_instrument(m.instrument_id)
                values = m.checked(v.parameters if validate else parameters, validate)
            except Problem as exc:
                self._record(
                    m,
                    v,
                    "validate" if validate else "configure",
                    result="rejected",
                    reason=exc.code,
                )
                raise
            v.parameters = values
            v.issues = {}
            if v.parent_version_id:
                parent = m.find(v.parent_version_id)
                v.changes = m.compare(parent.parameters, values)
                v.change_description = (
                    ", ".join(c.name for c in v.changes) or f"Копия v{parent.version}"
                )
            self._record(
                m,
                v,
                "validate" if validate else "configure",
                status=Status.READY if validate else Status.DRAFT,
            )
            self._touch(m)
            return self.read(mid)

    def _source(self, m, expected):
        owner = self.db.owners.get(m.key)
        if expected is None:
            if owner:
                current = self._get(owner[0])
                raise Problem(
                    "ACTIVE_MANDATE_CONFLICT",
                    "На этом ключе уже работает версия",
                    {
                        "mandate_id": current.id,
                        "version_id": owner[1],
                        "revision": current.revision,
                        "name": current.name,
                        "version": current.find(owner[1]).version,
                    },
                )
            return None
        mid, vid, revision = expected
        source = self._get(mid)
        previous = source.find(vid)
        if source.key != m.key:
            raise Problem("INVALID_DEFINITION", "Счёт, брокер и инструмент должны совпадать")
        self._guard(source, revision)
        if owner != (mid, vid) or previous.status != Status.RUNNING:
            raise Problem("STALE_REVISION", "Источник замены больше не работает")
        return source, previous

    def start(self, mid, vid, revision, expected=None):
        links = {
            "operation_id": uuid4(),
            "candidate_version_id": vid,
            "source_version_id": expected[1] if expected else None,
        }
        with self.db.lock:
            m = self._get(mid)
            v = m.find(vid)
            try:
                self._guard(m, revision)
                if v.status != Status.READY:
                    raise Problem("INVALID_TRANSITION", "Для запуска нужна версия READY")
                source = self._source(m, expected)
            except Problem as exc:
                self._record(
                    m,
                    v,
                    "replace" if expected else "start",
                    result="rejected",
                    reason=exc.code,
                    **links,
                )
                raise
            self.db.busy.add(m.key)
            self._record(m, v, "replace" if source else "start", status=Status.STARTING, **links)
            self._touch(m)
            # Executor events commit under the same lock. Reservation freezes the snapshot.
            snapshot = None
            if source and source[0] is m:
                old = source[1]
                snapshot = MandateState(phase=old.phase, state=old.state.copy())

        # Runtime operations are side-effect free until ownership is committed.
        stage = "prepare"
        try:
            prepared = self.runtime.prepare(vid, v.parameters.copy(), m.state_schema.copy())
            if snapshot is not None:
                stage = "transfer"
                prepared = self.runtime.transfer(prepared, snapshot)
            stage = "activate"
            active = self.runtime.activate(vid, v.parameters.copy(), prepared)
            state = MandateState(phase=active.phase, state=active.state)
        except Exception as exc:
            with self.db.lock:
                for target, version in [(m, v)] + ([source] if source else []):
                    self._record(
                        target,
                        version,
                        stage,
                        status=Status.READY if version is v else None,
                        result="failed",
                        reason=f"{stage.upper()}_FAILED",
                        actor="system",
                        **links,
                    )
                self._touch(m)
                self.db.busy.remove(m.key)
            raise Problem(
                "RUNTIME_UNAVAILABLE", "Исполнитель не смог запустить версию", {"stage": stage}
            ) from exc

        with self.db.lock:
            instant = now()
            if source:
                previous, old = source
                reason = "VERSION_REPLACED" if previous is m else "MANDATE_REPLACED"
                v.changes = m.compare(old.parameters, v.parameters)
                self._finish(previous, old, Status.CANCELLED, reason, instant, **links)
            m.locked_at = m.locked_at or instant
            m.active_version_id = vid
            v.started_at = instant
            v.phase, v.state = state.phase, state.state
            self.db.generations[m.key] = self.db.generations.get(m.key, 0) + 1
            self.db.owners[m.key] = (mid, vid)
            self._record(m, v, "activate", status=Status.RUNNING, actor="system", **links)
            self._touch(m)
            self.db.busy.remove(m.key)
            self.db.commit()
            return self.read(mid)

    def _finish(self, m, v, status, reason, instant, **links):
        v.finished_at = instant
        v.finish_reason = reason
        v.message = None
        m.active_version_id = None
        del self.db.owners[m.key]
        self._record(m, v, "finish", status=status, reason=reason, actor="system", **links)
        self._touch(m)

    def cancel(self, mid, vid, revision):
        with self.db.lock:
            m = self._get(mid)
            v = m.find(vid)
            if v.status == Status.CANCELLED:
                return self.read(mid)
            self._guard(m, revision)
            if v.status not in (Status.RUNNING, Status.CANCELLING):
                raise Problem("INVALID_TRANSITION", "Версия не исполняется")
            self.db.busy.add(m.key)
            self._record(m, v, "cancel", status=Status.CANCELLING)
            self._touch(m)
        try:
            stopped = self.runtime.stop(vid)
            if stopped is True and self.sdk.authority is not None:
                stopped = not self.sdk.cancel_mandate(mid).unsettled
        except Exception:  # noqa: BLE001 - any executor failure leaves ownership pending
            stopped = False
        with self.db.lock:
            self.db.busy.remove(m.key)
            if stopped is True:
                self._finish(m, v, Status.CANCELLED, "USER_CANCELLED", now())
            else:
                v.message = "Остановка не подтверждена. Повторите запрос."
                self._record(
                    m, v, "stop", actor="system", result="pending", reason="STOP_UNCONFIRMED"
                )
                self._touch(m)
            return self.read(mid)

    def report(
        self, mid, vid, snapshot: MandateState, *, completed=False, failed=False, stopped=False
    ):
        """Internal executor callback. Never exposed as an HTTP command."""
        with self.db.lock:
            m = self._get(mid)
            v = m.find(vid)
            if m.key in self.db.busy or m.active_version_id != vid or v.status != Status.RUNNING:
                return False
            if failed and not stopped:
                return False
            if any(
                k not in m.state_schema or type(val) is not type(m.state_schema[k])
                for k, val in snapshot.state.items()
            ):
                return False
            v.phase, v.state = snapshot.phase, snapshot.state.copy()
            if failed or completed:
                self._finish(
                    m,
                    v,
                    Status.FAILED if failed else Status.COMPLETED,
                    "EXECUTION_ERROR" if failed else "ALGORITHM_COMPLETED",
                    now(),
                )
            else:
                self._record(m, v, "state", actor="system")
            self.db.commit()
            return True
