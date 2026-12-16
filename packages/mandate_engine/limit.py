"""Specialization of Engine for a single confirmed limit buy."""

from datetime import datetime
from decimal import Decimal
from time import monotonic
from uuid import UUID, uuid4

from packages.domain import SDKError
from packages.domain.mandates import Problem, Status, now
from packages.domain.trading import FINAL, Context, Order
from packages.domain.trading import Status as OrderStatus
from packages.mandate_engine import Engine
from packages.mandate_runtime.limit import TEMPLATE, LimitRuntime, definition
from packages.trading_sdk import Session


class LimitEngine(Engine):
    def __init__(self, sdk, adapter, store):
        super().__init__(sdk, adapter.name, LimitRuntime(), store)
        self.adapter = adapter
        self.pending = {}
        self.next_poll = {}
        self.delay = {}
        self.snapshots = {}
        self.views = {}
        self.next_chain_poll = 0

    def create(self, body, parameters, source=None):
        if (
            body.template_id not in (TEMPLATE, "single_order")
            or body.template_id == TEMPLATE
            and (body.side != "BUY" or body.order_type != "LIMIT")
        ):
            raise SDKError("UNSUPPORTED_CAPABILITY")
        self.adapter.check_account(body.account_id)
        if body.account_id != self.db.account:
            raise SDKError("ACCOUNT_UNAVAILABLE")
        return super().create(
            definition(
                body.account_id, body.instrument_id, body.template_id, body.side, body.order_type
            ),
            parameters,
        )

    def edit(self, *args):
        raise SDKError("UNSUPPORTED_CAPABILITY")

    copy = edit

    def preview(self, m, v):
        self.adapter.check_account(m.account_id)
        args = m.checked(v.parameters, True)
        ctx = Context(
            broker_id=self.broker,
            account_id=m.account_id,
            instrument_id=m.instrument_id,
            mandate_id=str(m.id),
            version_id=str(v.id),
            generation=1,
        )
        session = Session(self.sdk, ctx)
        quote = session.preview_order(
            m.side, args.get("price"), args["lots"], order_type=m.order_type
        )
        return {
            **quote.model_dump(mode="json"),
            "available": str(session.get_balance("RUB").available),
            "available_units": session.get_position().available_units if m.side == "SELL" else None,
        }

    def configure(self, mid, vid, revision, parameters=None):
        m = self._get(mid)
        self._guard(m, revision)
        v = m.find(vid)
        details = None
        if parameters is None:
            details = {"preview": self.preview(m, v), "confirmation": str(uuid4())}
        super().configure(mid, vid, revision, parameters)
        v.execution = details
        return self.read(mid)

    def start(self, mid, vid, revision, expected=None, *, confirmation=None):
        m = self._get(mid)
        v = m.find(vid)
        if expected or self.db.occupied(m.key):
            raise Problem(
                "INVALID_TRANSITION",
                "Дождитесь исполнения или подтверждения отмены предыдущей заявки.",
            )
        self._guard(m, revision)
        if (
            v.status != Status.READY
            or not confirmation
            or v.execution["confirmation"] != confirmation
        ):
            raise SDKError("CONFIRM_REQUIRED")
        current = self.preview(m, v)
        if current["units"] != v.execution["preview"]["units"]:
            raise Problem(
                "INVALID_PARAMETERS", "Размер лота изменился. Проверьте параметры заново."
            )
        super().start(mid, vid, revision)
        session = self.sdk.for_mandate(mid)
        key = str(uuid4())
        v.execution = {
            "preview": current,
            "client_id": key,
            "status": "UNKNOWN",
            "filled_lots": 0,
            "remaining_lots": current["lots"],
            "created_at": now().isoformat(),
            "uncertain": True,
            "trades": [],
        }
        self._record(m, v, "intent", actor="system")
        self.db.commit()
        try:
            order = self.runtime.submit(
                session, key, v.parameters, current["units"], m.side, m.order_type
            )
        except SDKError as exc:
            if exc.code != "ORDER_STATE_UNKNOWN":
                v.execution.update(status="REJECTED", uncertain=False)
                self._finish(m, v, Status.FAILED, "EXECUTION_ERROR", now())
                v.message = str(exc)
                return self.read(mid)
            order = self.sdk.submitted(session.context, key)
        self.pending[mid] = (session, order)
        self.update(m, v, order)
        return self.read(mid)

    def update(self, m, v, order):
        detail = v.execution
        previous = detail.get("status")
        self.sdk.track_primary(order)
        changed = previous != order.status or detail["filled_lots"] != order.filled_lots
        detail.update(
            status=order.status,
            order_id=order.order_id,
            command_status="UNKNOWN"
            if order.status == OrderStatus.UNKNOWN
            else "REJECTED"
            if order.status == OrderStatus.REJECTED
            else "ACCEPTED",
            average_price=str(order.average_price) if order.average_price is not None else None,
            commission=str(order.commission) if order.commission is not None else None,
            external_id=order.external_id,
            filled_lots=order.filled_lots,
            remaining_lots=order.lots - order.filled_lots,
            created_at=order.created_at.isoformat(),
        )
        detail["uncertain"] = order.status == OrderStatus.UNKNOWN
        trades = {t["execution_id"]: t for t in detail.get("trades", [])}
        trades.update(self.adapter.executions.get(order.client_id, {}))
        detail["trades"] = list(trades.values())
        v.observing = order.status not in FINAL
        if order.status not in (OrderStatus.UNKNOWN, OrderStatus.CANCEL_PENDING):
            detail["checked_at"] = now().isoformat()
        v.message = detail.get("cancel_error")
        if changed:
            self._record(m, v, "broker_" + order.status.value.lower(), actor="system")
            self._touch(m)
        if order.status in FINAL:
            self.pending.pop(m.id, None)
            self.next_poll.pop(m.id, None)
            self.delay.pop(m.id, None)
            status, reason = {
                OrderStatus.FILLED: (Status.COMPLETED, "ALGORITHM_COMPLETED"),
                OrderStatus.CANCELLED: (Status.CANCELLED, "USER_CANCELLED"),
                OrderStatus.REJECTED: (Status.FAILED, "EXECUTION_ERROR"),
            }[order.status]
            self.db.owners.setdefault(m.key, (m.id, v.id))
            self._finish(m, v, status, reason, now())
            v.message = order.reason
        else:
            session, _ = self.pending[m.id]
            self.pending[m.id] = session, order
            self.delay[m.id] = 5
            self.next_poll[m.id] = monotonic() + 5
        self.db.commit()
        if changed and order.status != OrderStatus.UNKNOWN:
            try:
                self.snapshots[m.account_id] = self.snapshots.get(
                    m.account_id, {}
                ) | self.adapter.snapshot(m.account_id)
            except SDKError as exc:
                v.message = str(exc)

    def read(self, mid):
        m = super().read(mid)
        if not m.template_id and m.executor != "python":
            for obj in self.sdk.objects(mid):
                row = obj.model_dump(mode="json", exclude={"context"})
                row["trades"] = [t.model_dump(mode="json") for t in self.sdk.executions(obj)]
                m.find(UUID(obj.context.version_id)).order_chain.append(row)
        for v in m.versions:
            if v.status == Status.READY and m.template_id:
                if self.db.occupied(m.key):
                    v.blocked_reason = (
                        "Инструмент занят. Дождитесь исполнения или подтверждения отмены."
                    )
                elif not (v.execution or {}).get("confirmation"):
                    v.blocked_reason = "Проверьте версию заново."
                else:
                    v.can_start = True
        return m

    def restore(self):
        for m in self.db.mandates.values():
            for v in m.versions:
                d = v.execution or {}
                if v.status != Status.INTERRUPTED or not d.get("client_id") or d["status"] in FINAL:
                    continue
                ctx = Context(
                    broker_id=self.broker,
                    account_id=m.account_id,
                    instrument_id=m.instrument_id,
                    mandate_id=str(m.id),
                    version_id=str(v.id),
                    generation=1,
                )
                order = Order(
                    order_id=d.get("order_id") or str(uuid4()),
                    context=ctx,
                    client_id=d["client_id"],
                    external_id=d.get("external_id"),
                    side=m.side,
                    order_type=m.order_type,
                    reserved_cash=Decimal(d["preview"].get("required_funds") or "0"),
                    lot_size=d["preview"]["lot_size"],
                    limit_price=Decimal(v.parameters["price"]) if m.order_type == "LIMIT" else None,
                    lots=v.parameters["lots"],
                    filled_lots=d["filled_lots"],
                    status=OrderStatus(d["status"]),
                    created_at=datetime.fromisoformat(d["created_at"]),
                    updated_at=now(),
                )
                self.sdk.track_primary(order)
                self.pending[m.id] = (None, order)
                self.delay[m.id] = 5
                self.next_poll[m.id] = 0
                d["uncertain"] = True
                v.observing = True

    def reconcile(self, mid, vid):
        m = self._get(mid)
        v = m.find(vid)
        if mid not in self.pending or self.pending[mid][1].context.version_id != str(vid):
            raise Problem("INVALID_TRANSITION", "Нет незавершённой заявки.")
        session, order = self.pending[mid]
        try:
            actual = session.get_order(order.order_id) if session else self.adapter.reconcile(order)
        except SDKError as exc:
            v.message = "Результат уточняется. " + str(exc)
            v.execution["uncertain"] = True
            v.execution["last_error"] = exc.code
            self.delay[mid] = min(self.delay[mid] * 2, 60)
            self.next_poll[mid] = monotonic() + self.delay[mid]
            self.db.commit()
            if exc.code == "BAD_TOKEN":
                raise
        else:
            v.execution.pop("last_error", None)
            self.update(m, v, actual)
        return self.read(mid)

    def unsettled(self):
        return [
            obj
            for m in self.db.mandates.values()
            if not m.template_id
            for obj in self.sdk.objects(m.id)
            if not getattr(obj, "resolved", obj.status in FINAL)
        ]

    def poll(self, at):
        if at >= self.next_chain_poll:
            self.next_chain_poll = at + 5
            if self.pending and self.db.account:
                try:
                    self.adapter.active_orders(self.db.account)
                except SDKError as exc:
                    if exc.code == "BAD_TOKEN":
                        raise
            objects = self.unsettled()
            if objects:
                sessions = {x.context.mandate_id: Session(self.sdk, x.context) for x in objects}
                for session in sessions.values():
                    try:
                        session.list_stop_orders()
                        session.list_orders()
                        session.poll_account()
                    except SDKError:
                        continue
        for mid, (_, order) in tuple(self.pending.items()):
            if at >= self.next_poll[mid] and self.adapter.is_ready():
                self.reconcile(mid, UUID(order.context.version_id))

    def cancel(self, mid, vid, revision, confirmed=False):
        m = self._get(mid)
        v = m.find(vid)
        if v.status in (Status.CANCELLING, Status.COMPLETED, Status.CANCELLED):
            return self.read(mid)
        self._guard(m, revision)
        interrupted = v.status == Status.INTERRUPTED
        if mid not in self.pending or self.pending[mid][1].context.version_id != str(vid):
            raise Problem("INVALID_TRANSITION", "У версии нет активной заявки.")
        if interrupted and not confirmed:
            raise SDKError("CONFIRM_REQUIRED")
        self.reconcile(mid, vid)
        if mid not in self.pending:
            return self.read(mid)
        session, order = self.pending[mid]
        if v.execution["uncertain"] or order.status not in (
            OrderStatus.NEW,
            OrderStatus.PARTIALLY_FILLED,
        ):
            raise SDKError("ORDER_STATE_UNKNOWN")
        if v.execution.get("cancel_requested"):
            return self.read(mid)
        v.execution["cancel_id"] = str(uuid4())
        v.execution["cancel_requested"] = True
        self._record(m, v, "cancel_intent")
        self.db.commit()
        try:
            result = (
                session.cancel_order(order.order_id)
                if session
                else self.adapter.cancel_order(order.order_id)
            )
        except SDKError as exc:
            v.message = str(exc)
            v.execution["cancel_error"] = v.message
            if exc.code in ("PERMISSION_DENIED", "INVALID_ORDER"):
                v.execution["cancel_requested"] = False
            else:
                v.execution["uncertain"] = True
            self._record(m, v, "cancel", result="rejected", reason=exc.code)
            self.db.commit()
            raise
        v.execution.pop("cancel_error", None)
        if result.status == OrderStatus.CANCEL_PENDING:
            self._record(m, v, "cancel", status=None if interrupted else Status.CANCELLING)
        self.update(m, v, result)
        return self.read(mid)
