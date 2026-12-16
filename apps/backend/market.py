"""One in-memory market cache per connection. Only tick writes market values."""

import os
from collections import deque
from datetime import UTC, datetime, timedelta
from random import uniform
from threading import RLock
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from packages.domain import SDKError
from packages.domain.trading import MARKET, SECONDS, Candle, Kind, MarketEvent, Quote, Snapshot


class Limits(BaseModel):
    default: PositiveInt = 200
    depth: PositiveInt = 5000
    total: PositiveInt = 50000
    pending: PositiveInt = 8
    queue: PositiveInt = 1000
    diagnostics: PositiveInt = 100
    series: PositiveInt = 64
    consumers: PositiveInt = 128
    ttl: PositiveInt = 60

    @classmethod
    def configured(cls):
        return cls(
            **{
                k: os.environ["TF_MD_" + k.upper()]
                for k in cls.model_fields
                if "TF_MD_" + k.upper() in os.environ
            }
        )


class Demand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    owner: str = Field(min_length=1, max_length=100)
    request_id: str = Field(min_length=1, max_length=100)
    instrument_id: str = Field(min_length=1, max_length=128)
    interval: str = "1m"
    depth: int = Field(default=200, ge=0, strict=True)
    events: frozenset[Kind] = Field(default=MARKET, min_length=1)

    def series_keys(self):
        if Kind.PRICE_UPDATED in self.events:
            yield self.instrument_id, None
        if self.events - {Kind.PRICE_UPDATED}:
            yield self.instrument_id, self.interval


class Gap(Snapshot):
    start: datetime
    end: datetime | None = None
    reason: str
    result: str = "RECOVERING"
    ticks_restored: bool = False


class MarketStatus(Snapshot):
    id: str
    state: str
    requested: int
    loaded: int
    last_message: datetime | None
    last_data: datetime | None
    reason: str | None
    pending: tuple[datetime, ...]
    corrections: int
    gap: Gap | None
    streams: dict[str, str]


class View(Snapshot):
    revision: int
    status: MarketStatus
    price: Quote | None
    current: Candle | None
    history: tuple[Candle, ...]


class Diagnostics(Snapshot):
    missed: bool
    cursor: int
    oldest: int
    events: tuple[MarketEvent, ...]


class Failure(Exception):
    def __init__(self, status, code, **details):
        self.status = status
        self.body = {"code": code, **details}


class Consumer:
    def __init__(self, demand, view, now, sequence):
        self.demand = demand
        self.view = view
        self.seen = now
        self.sequence = sequence
        self.queue = deque()
        self.gap = None
        self.paused = False
        self.dispatch_lock = RLock()

    def pause(self, now, reason):
        self.queue.clear()
        if not self.paused or self.gap.end:
            self.gap = Gap(start=now, reason=reason)
        self.paused = True


class Series:
    def __init__(self, key):
        self.key = key
        self.clients = {}
        self.history = {}
        self.current = self.price = self.previous = None
        self.pending = {}
        self.checks = {}
        self.watermark = None
        self.corrections = 0
        self.state = "LOADING"
        self.reason = self.message = self.data = self.ready = None
        self.token = self.retry = None
        self.attempts = self.loaded = 0
        self.inbox = deque()
        self.ack = False
        self.ids = deque(maxlen=128)

    @property
    def depth(self):
        return max((c.demand.depth for c in self.clients.values()), default=0) if self.key[1] else 0

    def trim(self):
        while len(self.history) > self.depth:
            self.history.pop(min(self.history))
        self.loaded = min(self.loaded, self.depth)

    def confirmed(self, bar):
        old = self.history.get(bar.start)
        self.pending.pop(bar.start, None)
        self.checks.pop(bar.start, None)
        if self.current and self.current.start == bar.start:
            self.current = None
        if old and old != bar:
            self.corrections += 1
        self.watermark = max(self.watermark or bar.start, bar.start)
        self.history[bar.start] = bar
        self.trim()


class MarketService:
    demand = Demand

    def __init__(self, sdk, clock=lambda: datetime.now(UTC), limits=None):
        self.sdk = sdk
        self.clock = clock
        self.limits = limits or Limits.configured()
        self.lock = RLock()
        self.rows = {}
        self.consumers = {}
        self.recent = deque(maxlen=self.limits.diagnostics)
        self.sequence = self.revision = 0
        self.closed = False

    def subscribe(self, demand, *, view=False):
        with self.lock:
            if self.closed:
                raise Failure(401, "STALE_SESSION")
            for sid, c in self.consumers.items():
                d = c.demand
                if (d.owner, d.request_id, c.view) == (demand.owner, demand.request_id, view):
                    if d != demand:
                        raise Failure(409, "IDEMPOTENCY_CONFLICT")
                    c.seen = self.clock()
                    return sid
            caps = self.sdk.get_capabilities()
            keys = list(demand.series_keys())
            if (
                not demand.events <= MARKET & caps.subscriptions
                or demand.interval not in caps.history_intervals & caps.stream_intervals
            ):
                raise Failure(422, "UNSUPPORTED_CAPABILITY")
            if len(self.consumers) >= self.limits.consumers or len(
                set(keys).union(self.rows)
            ) > min(self.limits.series, caps.max_streams):
                raise Failure(409, "SUBSCRIPTION_LIMIT")
            remaining = self.limits.total - sum(
                r.depth for k, r in self.rows.items() if k not in keys
            )
            if any(k[1] for k in keys) and demand.depth > min(remaining, self.limits.depth):
                raise Failure(409, "HISTORY_LIMIT", available=min(remaining, self.limits.depth))
            sid = str(uuid4())
            c = self.consumers[sid] = Consumer(demand, view, self.clock(), self.sequence)
            for key in keys:
                self.rows.setdefault(key, Series(key)).clients[sid] = c
            return sid

    def _drop(self, r):
        if r.token:
            self.sdk.unsubscribe_market(r.token)
        r.token = None
        r.inbox.clear()
        r.buffer = []

    def unsubscribe(self, sid):
        with self.lock:
            c = self.consumers.pop(sid, None)
            if c:
                c.queue.clear()
                for key in c.demand.series_keys():
                    r = self.rows[key]
                    del r.clients[sid]
                    if not r.clients:
                        del self.rows[key]
                        self._drop(r)
                    else:
                        r.trim()
            return "CLOSED"

    def close(self):
        with self.lock:
            self.closed = True
            for sid in list(self.consumers):
                self.unsubscribe(sid)
            self.recent.clear()

    def _client(self, sid):
        if self.closed:
            raise Failure(401, "STALE_SESSION")
        if sid not in self.consumers:
            raise Failure(404, "UNKNOWN_SUBSCRIPTION")
        return self.consumers[sid]

    def get_subscription_status(self, sid):
        with self.lock:
            c = self._client(sid)
            rows = [self.rows[k] for k in c.demand.series_keys()]
            bar = next((r for r in rows if r.key[1]), None)
            depth = c.demand.depth if bar else 0
            loaded = min(depth, len(bar.history)) if bar else 0
            streams = {r.key[1] or "price": r.state for r in rows}
            state = next(
                (s for s in ("STALE", "RECOVERING", "LOADING", "ERROR") if s in streams.values()),
                "READY",
            )
            reason = next((r.reason for r in rows if r.reason), None)
            if state == "ERROR" and "READY" in streams.values():
                state = "PARTIAL"
            if state == "READY" and loaded < depth:
                state = "LOADING" if bar.loaded < depth else "PARTIAL"
                reason = "HISTORY_INCOMPLETE"
            gap = c.gap
            if c.paused and state in ("READY", "PARTIAL"):
                if not gap.end:
                    c.gap = gap = gap.model_copy(update={"end": self.clock(), "result": state})
                state = "STALE"
                reason = "SNAPSHOT_REQUIRED"
            return MarketStatus(
                id=sid,
                state=state,
                requested=depth,
                loaded=loaded,
                last_message=max((r.message for r in rows if r.message), default=None),
                last_data=max((r.data for r in rows if r.data), default=None),
                reason=reason,
                pending=tuple(sorted(bar.pending)) if bar else (),
                corrections=bar.corrections if bar else 0,
                gap=gap,
                streams=streams,
            )

    def get_snapshot(self, sid):
        with self.lock:
            c = self._client(sid)
            c.seen = self.clock()
            status = self.get_subscription_status(sid)
            if c.paused and c.gap.end and status.reason == "SNAPSHOT_REQUIRED":
                c.paused = False
                status = self.get_subscription_status(sid)
            rows = [self.rows[k] for k in c.demand.series_keys()]
            if status.state in ("STALE", "RECOVERING", "ERROR") and not any(r.ready for r in rows):
                raise Failure(503, status.reason or "ADAPTER_UNAVAILABLE")
            history = ()
            for r in rows:
                if r.key[1] and status.loaded:
                    history = tuple(r.history[k] for k in sorted(r.history)[-status.loaded :])
            return View(
                status=status,
                revision=self.revision,
                price=rows[0].price,
                current=rows[-1].current,
                history=history,
            )

    def get_last_price(self, sid):
        v = self.get_snapshot(sid)
        return v.price, v.status

    def get_current_candle(self, sid):
        return self.get_snapshot(sid).current

    def get_last_closed_candle(self, sid):
        bars = self.get_snapshot(sid).history
        return bars[-1] if bars else None

    def get_candles(self, sid, *, include_current=False):
        v = self.get_snapshot(sid)
        return v.history, v.current if include_current else None, v.status

    def diagnostics(self, sid, after=0):
        with self.lock:
            c = self._client(sid)
            after = max(after, c.sequence)
            oldest = self.recent[0].sequence if self.recent else self.sequence + 1
            return Diagnostics(
                cursor=self.sequence,
                oldest=oldest,
                missed=after < oldest - 1,
                events=tuple(
                    e
                    for e in self.recent
                    if e.sequence > after
                    and e.kind in c.demand.events
                    and (e.instrument_id, e.interval) in c.demand.series_keys()
                ),
            )

    def dispatch(self, sid, handler):
        with self.lock:
            c = self._client(sid)
        with c.dispatch_lock:
            while True:
                with self.lock:
                    if sid not in self.consumers or c.paused or not c.queue:
                        return c.gap
                    event = c.queue.popleft()
                try:
                    handler(event)
                except Exception:  # noqa: BLE001 - isolate consumer failures
                    with self.lock:
                        c.pause(self.clock(), "CONSUMER_ERROR")
                    return c.gap

    def _publish(self, r, kind, value, at, received):
        self.sequence += 1
        event = MarketEvent(
            id=str(uuid4()),
            kind=kind,
            instrument_id=r.key[0],
            interval=r.key[1],
            occurred_at=at,
            received_at=received,
            sequence=self.sequence,
            revision=self.revision,
            data=value,
        )
        self.recent.append(event)
        for c in r.clients.values():
            if c.view or c.paused or kind not in c.demand.events:
                continue
            if len(c.queue) >= self.limits.queue:
                c.pause(received, "QUEUE_OVERFLOW")
            else:
                c.queue.append(event)

    def _fail(self, r, reason, now, delay=0):
        self._drop(r)
        r.reason = reason
        if reason in (
            "INVALID_ORDER",
            "MARKET_REQUEST_REJECTED",
            "SUBSCRIPTION_REJECTED",
            "PERMISSION_DENIED",
            "BAD_TOKEN",
            "INSTRUMENT_NOT_FOUND",
            "UNSUPPORTED_CAPABILITY",
        ):
            r.state = "ERROR"
            return
        r.state = "STALE"
        for c in r.clients.values():
            c.pause(r.message or now, reason)
        if reason == "RATE_LIMIT":
            delay = max(delay, 60)
        r.retry = now + timedelta(seconds=max(delay, min(30, 2**r.attempts + uniform(0, 0.2))))
        r.attempts = min(r.attempts + 1, 5)

    def _open(self, r, now):
        if r.state == "ERROR" or r.token or (r.retry and now < r.retry):
            return
        r.state = "RECOVERING" if r.retry else "LOADING"
        r.ack = False
        r.started = now
        r.buffer = []
        r.inbox = deque(maxlen=self.limits.queue + 1)
        if not any(other.token and other.key[0] == r.key[0] for other in self.rows.values()):
            self.lock.release()
            try:
                instrument = self.sdk.get_instrument(r.key[0])
            finally:
                self.lock.acquire()
            if self.rows.get(r.key) is not r:
                return
            if not instrument.lot_size:
                raise SDKError("INVALID_MARKET_DATA")
        r.token = self.sdk.subscribe_market(*r.key, r.inbox.append)

    def _pages(self, r, now, depth, caps):
        iid, interval = r.key
        step = timedelta(seconds=SECONDS[interval])
        end = now + timedelta(microseconds=1)
        found = {}
        for _ in range(caps.page_budget):
            start = end - step * caps.page_size
            with self.lock:
                if self.rows.get(r.key) is not r:
                    break
            rows = self.sdk.get_candles(iid, interval, start, end)
            for bar in rows:
                if (bar.instrument_id, bar.interval) != r.key:
                    raise SDKError("INVALID_MARKET_DATA")
                if start <= bar.start < end and (bar.closed or bar.start not in found):
                    found[bar.start] = bar
            if sum(b.closed for b in found.values()) >= depth and (
                not r.retry or not r.watermark or start <= r.watermark
            ):
                break
            end = start + step
        return [found[k] for k in sorted(found)]

    def _load(self, r, now, caps):
        depth = r.depth
        initial = r.state != "READY"
        superseded = set()
        # Release only around external reads. The stream callback only appends.
        self.lock.release()
        try:
            if r.key[1]:
                bars = self._pages(r, now, depth, caps)
                if initial and bars and not bars[-1].closed:
                    # History has no last-trade timestamp. Resolve disagreements
                    # with pre-snapshot packets by reading that exact bucket again.
                    current = bars[-1]
                    with self.sdk.lock:
                        buffered = tuple(r.buffer) + tuple(r.inbox)
                    if any(
                        isinstance(p.data, Candle)
                        and p.data.start == current.start
                        and p.data != current
                        for p in buffered
                    ):
                        fresh = self.sdk.get_candles(*r.key, current.start, current.end)
                        verified = next((x for x in fresh if x.start == current.start), None)
                        if verified is None:
                            raise SDKError("INVALID_MARKET_DATA")
                        bars[-1] = verified
                        superseded = {
                            id(p)
                            for p in buffered
                            if isinstance(p.data, Candle) and p.data.start == current.start
                        }
            else:
                try:
                    price = self.sdk.get_last_price(r.key[0])
                except SDKError as exc:
                    if exc.code != "MARKET_DATA_UNAVAILABLE":
                        raise
                    price = None
        finally:
            self.lock.acquire()
        if self.rows.get(r.key) is not r:
            return
        if r.key[1]:
            if initial:
                r.current = None
                r.pending.clear()
                r.checks.clear()
            for bar in bars:
                if not initial and (
                    bar.start in r.pending or (r.current and bar.start >= r.current.start)
                ):
                    continue
                if bar.closed:
                    r.confirmed(bar)
                elif initial and (not r.watermark or bar.start > r.watermark):
                    if bar.end <= now:
                        self._wait(r, bar, now)
                    else:
                        r.current = bar
            if bars:
                r.data = now
        elif price and (not r.price or price.occurred_at >= r.price.occurred_at):
            r.price = price
            r.data = price.received_at
        self.revision += 1
        r.loaded = min(depth, r.depth)
        if initial:
            self._receive(r, now, merge=True, skip=superseded)
            r.ready = self.clock()
            r.attempts = 0
            r.reason = r.retry = None
            r.state = "READY"
            for sid, c in r.clients.items():
                if c.paused:
                    self.get_subscription_status(sid)

    def _wait(self, r, bar, now):
        if bar.start not in r.checks and len(r.checks) >= self.limits.pending:
            raise SDKError("INVALID_MARKET_DATA")
        r.pending[bar.start] = bar
        r.checks[bar.start] = (now, 0)
        if r.current and r.current.start == bar.start:
            r.current = None
        self.revision += 1

    def _apply(self, r, p, now):
        v = p.data
        if not v or (v.instrument_id, getattr(v, "interval", None)) != r.key:
            raise SDKError("INVALID_MARKET_DATA")
        if p.source_id:
            if p.source_id in r.ids:
                return
            r.ids.append(p.source_id)
        r.data = p.received_at
        live = r.state == "READY"
        at = p.occurred_at or p.received_at
        if isinstance(v, Quote):
            at = v.occurred_at
            if r.price and (
                at < r.price.occurred_at or (at == r.price.occurred_at and v.price == r.price.price)
            ):
                return
            r.previous, r.price = r.price, v
            kind = Kind.PRICE_UPDATED
        else:
            v.check_range()
            k = v.start
            if k in r.pending:
                r.checks[k] = (now, 0)
                return
            if r.watermark and k <= r.watermark:
                if k in r.history and v.model_copy(update={"closed": True}) != r.history[k]:
                    if k not in r.checks and len(r.checks) >= self.limits.pending:
                        raise SDKError("INVALID_MARKET_DATA")
                    r.checks.setdefault(k, (now, 0))
                return
            old = r.current
            if old and k < old.start:
                return
            if old and k > old.start:
                self._wait(r, old, now)
                old = None
            if v.closed:
                self._wait(r, v, now)
                return
            if old == v:
                return
            if not old:
                for key in r.pending:
                    r.checks[key] = (now, 0)
                live = live and k >= r.ready
            r.current = v
            kind = Kind.CANDLE_UPDATED if old else Kind.CANDLE_OPENED
        self.revision += 1
        if live:
            self._publish(r, kind, v, at, p.received_at)

    def _receive(self, r, now, merge=False, skip=()):
        size = len(r.inbox)
        if size + len(r.buffer) > self.limits.queue:
            raise Failure(503, "INPUT_OVERFLOW")
        for _ in range(size):
            p = r.inbox.popleft()
            r.message = p.received_at
            if p.signal == "ack":
                r.ack = True
            elif p.signal in ("error", "lost"):
                raise Failure(503, p.reason or "ADAPTER_UNAVAILABLE", delay=p.retry_after)
            elif p.signal == "data":
                r.buffer.append(p)
        if r.ack and (r.state == "READY" or merge):
            for p in r.buffer:
                if id(p) not in skip:
                    self._apply(r, p, now)
            r.buffer.clear()

    def _check(self, r, now):
        for k, (due, n) in list(r.checks.items()):
            if due > now:
                continue
            end = k + timedelta(seconds=SECONDS[r.key[1]])
            self.lock.release()
            try:
                rows = self.sdk.get_candles(*r.key, k, end)
            finally:
                self.lock.acquire()
            if self.rows.get(r.key) is not r:
                return
            final = next((x for x in rows if x.start == k and x.closed), None)
            if final is None:
                r.checks[k] = (now + timedelta(seconds=min(30, 2 ** min(n, 5))), n + 1)
                continue
            observed = k in r.pending
            r.confirmed(final)
            self.revision += 1
            r.data = self.clock()
            if observed:
                self._publish(r, Kind.CANDLE_CLOSED, final, end, r.data)

    def tick(self):
        with self.lock:
            now = self.clock()
            for sid, c in list(self.consumers.items()):
                if c.view and (now - c.seen).total_seconds() >= self.limits.ttl:
                    self.unsubscribe(sid)
            if not self.rows:
                return
            caps = self.sdk.get_capabilities()
            for r in list(self.rows.values()):
                if self.rows.get(r.key) is not r:
                    continue
                try:
                    self._open(r, now)
                except SDKError as exc:
                    self._fail(r, exc.code, now)
            try:
                self.sdk.pump_market(now)
            except SDKError as exc:
                for r in list(self.rows.values()):
                    if r.token:
                        self._fail(r, exc.code, now)
                return
            for r in list(self.rows.values()):
                if not r.token or self.rows.get(r.key) is not r:
                    continue
                try:
                    self._receive(r, now)
                    since = max(r.started, r.message or r.started) if r.ack else r.started
                    if (caps.heartbeat_seconds or not r.ack) and (now - since).total_seconds() > (
                        caps.heartbeat_seconds or 30
                    ):
                        raise SDKError("ADAPTER_UNAVAILABLE")
                    if not r.ack:
                        continue
                    if r.state != "READY" or r.loaded < r.depth:
                        self._load(r, now, caps)
                    if self.rows.get(r.key) is not r:
                        continue
                    if r.current and r.current.end <= now:
                        self._wait(r, r.current, now)
                    self._check(r, now)
                except Failure as exc:
                    self._fail(r, exc.body["code"], now, exc.body.get("delay", 0))
                except (ValueError, SDKError) as exc:
                    self._fail(r, getattr(exc, "code", "INVALID_MARKET_DATA"), now)
