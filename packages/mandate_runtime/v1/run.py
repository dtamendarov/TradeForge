import os
from collections import deque
from datetime import datetime
from decimal import Decimal, InvalidOperation
from threading import Lock
from time import monotonic, sleep
from uuid import uuid4, uuid5

from packages.domain import SDKError
from packages.domain.mandates import Problem, Status
from packages.domain.trading import FINAL, MARKET, Kind

from .channel import Channel, connect
from .contract import HANDLERS, WORK, validate_state
from .execution import Window, evaluate, flush, preflight
from .failure import diagnostic
from .sdk_registry import PLACE, READ, WRITE

QUEUE = int(os.getenv("TF_RUN_QUEUE", "1000"))
TIME = float(os.getenv("TF_HANDLER_SECONDS", "15"))
STOP = float(os.getenv("TF_STOP_SECONDS", "2"))
PREP = float(os.getenv("TF_PREP_SECONDS", "60"))


def pending(engine, m):
    return [
        getattr(x, "order_id", None) or x.stop_id
        for x in engine.sdk.objects(m.id)
        if not getattr(x, "resolved", x.status in FINAL)
    ]


class Run:
    def __init__(self, manager, m, v, spec):
        self.manager = manager
        self.e = manager.engine
        self.market = manager.market
        self.m, self.v, self.spec = m, v, spec
        self.id = uuid4()
        self.generation = self.e.db.generations.get(m.key, 0) + 1
        self.lock = Lock()
        self.queue = deque()
        self.sources = {}
        self.handlers = []
        self.views = {}
        self.seen = deque(maxlen=4000)
        self.blocked = None
        self.outage = None
        self.last_good = None
        self.next_account = 0
        self.dead = False
        self.swapping = False
        self.n = 0
        self.session = None
        self.event_at = None
        self.clocks = None
        self.policy = spec.get("execution", {})
        self.window = (
            Window(self.policy["interval_seconds"]) if self.policy.get("interval_seconds") else None
        )
        self.signals = 0
        self.exhausted = None
        self.channel = Channel(
            m.script, spec["name"], self.id, self.generation, getattr(manager, "connect", connect)
        )

    def prepare(self):

        from packages.domain.trading import Context
        from packages.trading_sdk import Session

        deadline = monotonic() + PREP
        ctx = Context(
            broker_id=self.m.broker_id,
            account_id=self.m.account_id,
            instrument_id=self.m.instrument_id,
            mandate_id=str(self.m.id),
            version_id=str(self.v.id),
            generation=self.generation,
        )
        self.session = Session(self.e.sdk, ctx)
        self.session.policy = self.policy
        # The script belongs to the mandate, including subsequent parameter versions.
        # Keep SDK limits separate from the single-side RPC execution contract.
        if self.m.versions[0].generation_info.get("exit_scope") == "mandate":
            self.session.policy = {"scope": "mandate", "own_only": True}
        self.instrument = self.e.sdk.get_instrument(self.m.instrument_id)
        self.account = {
            "id": self.m.account_id,
            "sandbox": getattr(getattr(self.e, "adapter", None), "sandbox", False),
            "position": self.session.get_position(),
            "balance": self.session.get_balance(self.instrument.currency),
        }
        for i, d in enumerate(self.spec["subscriptions"]):
            kind = Kind(d["event"])
            if kind in MARKET:
                demand = self.market.demand(
                    owner=str(self.id),
                    request_id=str(i),
                    instrument_id=d.get("instrument", self.m.instrument_id),
                    events={kind},
                    interval=d.get("interval", "1m"),
                    depth=d.get("depth", 0),
                )
                sid = self.market.subscribe(demand)
                self.sources[sid] = d
            else:
                self.handlers.append(
                    self.e.sdk._hub.add(ctx, kind, self.accept, None).subscription_id
                )
        for sid, d in self.sources.items():
            while True:
                if monotonic() > deadline:
                    raise TimeoutError
                with self.market.lock:
                    status = self.market.get_subscription_status(sid)
                    if status.state != "LOADING":
                        if status.state != "READY" and (
                            d.get("complete", True) or status.state != "PARTIAL"
                        ):
                            raise Problem(
                                "RUNTIME_UNAVAILABLE",
                                f"Данные {status.state} · свечей {status.loaded}/{status.requested}",
                            )
                        break
                sleep(0.04)
        if monotonic() > deadline:
            raise TimeoutError
        with self.market.lock:
            for sid in self.sources:
                self.views[sid] = self.market.get_snapshot(sid)
                self.market.dispatch(sid, lambda x: None)

    def snapshot(self, event=None):
        data = {}
        for sid, view in self.views.items():
            d = self.sources[sid]
            iid = d.get("instrument", self.m.instrument_id)
            series = data.setdefault(iid, {})
            if d["event"] == "PRICE_UPDATED":
                series["quote"] = view.price
            else:
                interval = d.get("interval", "1m")
                rows = view.history
                current = view.current
                if event is not None and hasattr(event, "end"):
                    rows = [x for x in rows if x.end <= event.end]
                    if current and current.start >= event.end:
                        current = None
                series[interval] = {
                    "history": rows,
                    "current": current,
                    "status": view.status.state,
                    "depth": len(rows),
                }
        return data

    def accept(self, event):
        if self.dead:
            return
        key = getattr(event, "id", None) or event.source_id
        if key in self.seen:
            return
        self.seen.append(key)
        if len(self.queue) >= QUEUE:
            self.blocked = "QUEUE_OVERFLOW"
            return
        self.queue.append(
            (HANDLERS[event.kind], event.data, event.occurred_at, self.snapshot(event.data), key)
        )

    def health(self):
        for sid, d in self.sources.items():
            status = self.market.get_subscription_status(sid)
            if status.gap and not status.gap.ticks_restored or status.state == "ERROR":
                return "DATA_GAP"
            if status.state != "READY" and (status.state != "PARTIAL" or d.get("complete", True)):
                return "WAITING"

    def collect(self):
        if issue := self.health():
            self.blocked = issue
            return
        for sid in self.sources:
            self.views[sid] = self.market.get_snapshot(sid)
        self.last_good = self.e.sdk.clock()
        events = []
        for sid in self.sources:
            self.market.dispatch(sid, events.append)
        for event in sorted(events, key=lambda e: e.sequence):
            self.accept(event)

    def alive(self):
        return (
            not self.dead
            and self.v.status == Status.RUNNING
            and self.e.sdk.authority.current(str(self.m.id)) == self.session.context
        )

    def note(self, message):
        self.e._record(
            self.m,
            self.v,
            "runtime",
            reason=f"{self.id}/{self.n} {self.method} {self.event_at or ''} {message}"[:480],
            actor="system",
        )

    def rpc(self, name, args):
        result = self._dispatch(name, args)
        if name in READ | WRITE:
            status = (
                result.get("status")
                if isinstance(result, dict)
                else getattr(result, "status", None)
            )
            error = (
                result.get("error") if isinstance(result, dict) else getattr(result, "reason", None)
            )
            self.sdk_failure = (
                {"status": status, "error": error} if status in {"REJECTED", "UNKNOWN"} else None
            )
        return result

    def _dispatch(self, name, args):
        if (
            name == "log"
            and set(args) == {"level", "message"}
            and args["level"] in ("info", "warning", "error")
            and type(args["message"]) is str
        ):
            if len(self.logs) < 8 and self.n <= 10000:
                self.logs.append(args["level"] + " " + args["message"][:200])
            return True
        if self.method not in WORK or name not in READ | WRITE | {"finish"} or "client_id" in args:
            raise ValueError("DENIED")
        if name in PLACE:
            if issue := self.health():
                self.blocked = issue
                return {"error": issue, "status": "REJECTED"}
            if any(x.status == "UNKNOWN" for x in self.e.sdk.objects(self.m.id)):
                return {"error": "RESERVE_UNCERTAIN", "status": "UNKNOWN"}
        with self.e.db.lock:
            if (
                not self.alive()
                or self.blocked
                or self.finish
                or monotonic() >= self.channel.deadline
            ):
                raise ValueError("REVOKED")
            if name == "finish":
                if pending(self.e, self.m):
                    self.logs.append("OPEN_OBJECTS " + ",".join(pending(self.e, self.m)))
                    return False
                self.finish = str(args["reason"])[:160] or "COMPLETED"
                return True
            if name in WRITE:
                key = str(uuid5(self.id, f"{self.n}/{len(self.commands)}"))
                self.commands.append(key)
                if name in PLACE:
                    args["client_id"] = key
                if "expires_at" in args:
                    args["expires_at"] = datetime.fromisoformat(args["expires_at"])
                self.note(name + " " + key)
                self.e.db.commit()
            try:
                if self.policy and name in PLACE:
                    if name != "place_order" or self.exhausted or self.signal_used:
                        raise SDKError("UNSUPPORTED_CAPABILITY")
                    p = self.policy
                    if p.get("repeats") and self.signals >= p["repeats"]:
                        self.exhausted = "Выполнено заданное число повторений"
                        return {"error": "LIMIT_REACHED", "status": "REJECTED"}
                    try:
                        price = (
                            Decimal(str(args["limit_price"]))
                            if args.get("limit_price") is not None
                            else None
                        )
                    except InvalidOperation as exc:
                        raise SDKError("INVALID_ORDER") from exc
                    if (
                        args.get("side") != p["side"]
                        or args.get("order_type", "LIMIT") != p["order_type"]
                        or price != (Decimal(p["limit_price"]) if p.get("limit_price") else None)
                    ):
                        raise SDKError("INVALID_ORDER")
                    self.signal_used = True
                    if pending(self.e, self.m):
                        self.session.list_orders()
                    f = evaluate(self.session, p)
                    if f["reason"]:
                        self.note(f["reason"])
                        if f["shortfall"]:
                            self.exhausted = f["reason"]
                        return {
                            "error": "INSUFFICIENT_FUNDS" if f["shortfall"] else "UNAVAILABLE",
                            "status": "REJECTED",
                        }
                    if not f["lots"]:
                        return {"error": "EMPTY_POSITION", "status": "REJECTED"}
                    if "lots" in args and args["lots"] != f["lots"]:
                        raise SDKError("INVALID_ORDER")
                    args["lots"] = f["lots"]
                result = getattr(self.session, name)(**args)
                if self.policy and name in PLACE and result.status not in ("REJECTED", "UNKNOWN"):
                    self.signals += 1
                    if self.signals == self.policy.get("repeats"):
                        self.exhausted = "Выполнено заданное число повторений"
                if name in WRITE:
                    self.note(f"{key} {result.status}")
                return result
            except SDKError as exc:
                self.note(exc.code)
                if exc.code == "BAD_TOKEN":
                    self.blocked = "AUTH_LOST"
                return {
                    "error": exc.code,
                    "status": "UNKNOWN" if "UNKNOWN" in exc.code else "REJECTED",
                }

    def invoke(self, method, event=None, at=None, market=None, state=None):
        self.signal_used = False
        self.method = method
        self.sdk_failure = None
        self.event_at = at
        self.commands = []
        self.logs = []
        self.finish = None
        now = self.e.sdk.clock()
        req = {
            "method": method,
            "state": self.v.state if state is None else state,
            "parameters": self.v.parameters,
            "event": event,
            "mandate": {
                "id": self.m.id,
                "version": self.v.id,
                "run": self.id,
                "generation": self.generation,
            },
            "context": {
                "clock": {"now": now, "event_time": at or now},
                "instrument": self.instrument,
                "account": self.account,
                "market": self.snapshot() if market is None else market,
                "scheduler": self.clocks.snapshot() if self.clocks else {},
            },
        }
        return validate_state(
            self.spec,
            self.channel.call(
                req, self.rpc, STOP if method in {"on_cancel", "on_finish", "on_error"} else TIME
            ),
        )

    def callback(self, method, event):
        if method in self.spec["methods"]:
            try:
                self.invoke(method, event)
            except Exception:  # noqa: BLE001, S110 - continue independent cleanup
                pass

    def close(self):
        self.dead = True
        self.channel.close()
        for sid in self.sources:
            try:
                self.market.unsubscribe(sid)
            except Exception:  # noqa: BLE001, S110 - continue independent cleanup
                pass
        for token in self.handlers:
            try:
                self.session.unsubscribe(token)
            except Exception:  # noqa: BLE001, S110 - continue independent cleanup
                pass
        self.queue.clear()

    def tick(self):
        if self.swapping or self.dead or not self.lock.acquire(False):
            return
        try:
            if not self.alive():
                return
            self.collect()
            now = self.e.sdk.clock()
            if self.blocked and self.outage is None:
                self.outage = now
                self.callback(
                    "on_disconnect", {"reason": self.blocked, "time": now, "source": "market"}
                )
            if self.blocked == "WAITING":
                if self.health():
                    return
                try:
                    preflight(self.e.sdk, self.m, self.spec)
                    self.session.list_stop_orders()
                    self.session.list_orders()
                    self.session.list_trades()
                    self.account["position"] = self.session.get_position()
                    self.account["balance"] = self.session.get_balance(self.instrument.currency)
                except SDKError:
                    return
                self.blocked = None
                self.callback(
                    "on_reconnect",
                    {"start": self.outage, "end": now, "complete": True, "result": "READY"},
                )
                self.outage = None
            if self.blocked:
                self.manager.end(self, Status.INTERRUPTED, "DATA_GAP")
                return
            if self.handlers and self.manager.mono() >= self.next_account:
                self.next_account = self.manager.mono() + 5
                try:
                    self.session.poll_account()
                except SDKError:
                    self.blocked = "DATA_GAP"
                    return
            if self.window:
                flush(self)
            if self.exhausted:
                if (
                    not self.window
                    and pending(self.e, self.m)
                    and self.manager.mono() >= self.next_account
                ):
                    self.next_account = self.manager.mono() + 5
                    self.session.list_orders()
                if not pending(self.e, self.m) and not (
                    self.window and self.window.due is not None
                ):
                    self.manager.end(self, Status.COMPLETED, self.exhausted)
                return
            for name in self.clocks.skipped:
                self.method = "on_schedule"
                self.note("DST_SKIP " + name)
            self.clocks.skipped.clear()
            for method, data in self.clocks.due(now, self.manager.mono()):
                if len(self.queue) >= QUEUE:
                    self.blocked = "QUEUE_OVERFLOW"
                    return
                self.queue.append((method, data, now, self.snapshot(), None))
            while self.queue and not self.swapping and self.alive() and not self.blocked:
                method, event, at, market, _ = self.queue.popleft()
                self.n += 1
                state = self.invoke(method, event, at, market)
                with self.e.db.lock:
                    if not self.alive():
                        return
                    self.v.state = state
                    self.v.runtime_info.update(
                        last=now.isoformat(), sequence=self.n, handler=method
                    )
                    for message in self.logs:
                        self.note(message)
                    self.e.db.commit()
                if self.window:
                    flush(self)
                if self.exhausted:
                    if not pending(self.e, self.m) and not (
                        self.window and self.window.due is not None
                    ):
                        self.manager.end(self, Status.COMPLETED, self.exhausted)
                    return
                if (
                    self.finish
                    and not pending(self.e, self.m)
                    and not (self.window and self.window.due is not None)
                ):
                    self.manager.end(self, Status.COMPLETED, self.finish)
                    return
        except Exception as exc:  # noqa: BLE001 - isolate handler failures
            if self.alive():
                self.worker_lost = (
                    isinstance(exc, OSError) and not isinstance(exc, TimeoutError)
                ) or (isinstance(exc, ValueError) and str(exc) in {"WORKER_LOST", "INVALID_FRAME"})
                code = "HANDLER_TIMEOUT" if isinstance(exc, TimeoutError) else "HANDLER_FAILED"
                failed = getattr(self, "method", "prepare")
                details = diagnostic(self, exc, failed)
                self.blocked = code
                if not isinstance(exc, TimeoutError):
                    self.callback(
                        "on_error",
                        {
                            "category": code,
                            "method": failed,
                            "event": self.n,
                            "message": details["error_message"],
                        },
                    )
                self.manager.end(
                    self,
                    Status.FAILED,
                    f"{code} {failed} {TIME}s"
                    if isinstance(exc, TimeoutError)
                    else f"{code} {failed}",
                    details=details,
                )
        finally:
            self.lock.release()
