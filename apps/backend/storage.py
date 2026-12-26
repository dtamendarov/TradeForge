"""Single-process SQLite unit of work. No broker I/O inside a transaction."""

import hmac
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from uuid import UUID, uuid4

from packages.domain import SDKError
from packages.domain.mandates import Event, Mandate, MandateState, MandateVersion, Status, now
from packages.domain.trading import Order, StopOrder, Trade
from packages.mandate_engine.ports import MemoryStore

KEY_ERROR = "Ключ установки отсутствует или не подходит. Восстановите ключ этой базы"
DB_ERROR = (
    "Хранилище недоступно. Проверьте базу, права и свободное место. Торговые команды остановлены."
)
ACTIVE = {Status.STARTING, Status.RUNNING, Status.CANCELLING}
FINAL = {"CANCELLED", "FILLED", "REJECTED"}


class StorageError(Exception):
    pass


def canonical(obj):
    # RFC 8785 subset: fixed ASCII field names, strings, bools and format integer 1.
    return json.dumps(
        obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def fingerprint(key, adapter, credentials, parameters):
    message = canonical(
        {"version": 1, "adapter_id": adapter, "credentials": credentials, "parameters": parameters}
    )
    return hmac.digest(key, message.encode(), "sha256")


def interrupt(m, reason, events):
    for v in m.versions:
        if v.status not in ACTIVE:
            continue
        v.interrupted_from = v.status
        v.interrupted_at = now()
        v.interruption_reason = reason
        v.status = Status.INTERRUPTED
        v.observing = False
        if v.execution and v.execution.get("client_id"):
            v.execution["uncertain"] = True
        m.active_version_id = None
        m.revision += 1
        m.updated_at = v.interrupted_at
        events.append(
            Event(
                mandate_id=m.id,
                version_id=v.id,
                operation="interrupt",
                result="ok",
                actor="system",
                before=v.interrupted_from,
                after=v.status,
                reason=reason,
            )
        )


class Database:
    def __init__(self):
        self.lock = RLock()
        self.error = None
        self.path = Path(os.getenv("TRADEFORGE_DB", ".tradeforge/data/tradeforge.sqlite3"))
        key = Path(os.getenv("TRADEFORGE_KEY", ".tradeforge/secrets/installation.key"))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fresh = not self.path.exists()
            if fresh and key.exists():
                raise StorageError("База отсутствует. Восстановите её вместе с ключом установки.")
            if not fresh and (not key.is_file() or key.stat().st_mode & 0o077):
                raise StorageError(KEY_ERROR)
            self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA synchronous=FULL")
            with self.transaction() as c:
                if fresh:
                    key.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with os.fdopen(
                        os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
                    ) as file:
                        file.write(secrets.token_bytes(32))
                        file.flush()
                        os.fsync(file.fileno())
                self.key = key.read_bytes()
                if len(self.key) != 32:
                    raise StorageError(KEY_ERROR)
                if fresh:
                    self.migrate(c)
                    uid = str(uuid4())
                    c.execute("INSERT INTO installation VALUES(?,?)", (uid, self.mac(uid)))
                uid, check = c.execute("SELECT id,check_mac FROM installation").fetchone()
                if not hmac.compare_digest(check, self.mac(uid)):
                    raise StorageError(KEY_ERROR)
                if not fresh:
                    self.migrate(c)
                if (
                    c.execute("PRAGMA quick_check").fetchone() != ("ok",)
                    or c.execute("PRAGMA foreign_key_check").fetchone()
                ):
                    raise StorageError(DB_ERROR)
                for table in (
                    "profiles",
                    "mandates",
                    "versions",
                    "orders",
                    "trades",
                    "events",
                    "reservations",
                ):
                    c.execute(f"SELECT * FROM {table} LIMIT 0")
                for profile, account in c.execute(
                    "SELECT DISTINCT profile,account FROM mandates"
                ).fetchall():
                    store = SQLiteStore(self, profile)
                    store.load(account)
                    for m in store.mandates.values():
                        if any(v.status in ACTIVE for v in m.versions):
                            events = []
                            interrupt(m, "RESTART", events)
                            store.write(c, [m], events)
        except (StorageError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
            self.error = str(exc) if isinstance(exc, StorageError) else DB_ERROR
            if hasattr(self, "conn"):
                self.conn.close()

    def migrate(self, c):
        version = c.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            for statement in Path(__file__).with_name("001.sql").read_text().split(";"):
                if statement.strip():
                    c.execute(statement)
        if version in (0, 1):
            for statement in Path(__file__).with_name("002.sql").read_text().split(";"):
                if statement.strip():
                    c.execute(statement)
        elif version != 2:
            raise StorageError("Несовместимая версия базы. Восстановите резервную копию.")

        c.execute("""CREATE TABLE IF NOT EXISTS draft_history(
            mandate TEXT, revision INTEGER, version INTEGER, author TEXT, at TEXT, snapshot TEXT,
            PRIMARY KEY(mandate,revision))""")
        c.execute("""CREATE TABLE IF NOT EXISTS agent_calls(
            id INTEGER PRIMARY KEY, timestamp TEXT, conversation_id TEXT, run_id TEXT, tool TEXT,
            args TEXT, result TEXT, error TEXT, mandate_id TEXT, mandate_version INTEGER,
            revision INTEGER, author TEXT, prompt TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS margin_settings(
            profile TEXT NOT NULL REFERENCES profiles(id), account TEXT NOT NULL,
            enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), PRIMARY KEY(profile,account))""")

    def mac(self, uid):
        return hmac.digest(self.key, ("TradeForge installation v1:" + uid).encode(), "sha256")

    def check(self):
        if self.error:
            raise StorageError(self.error)

    @contextmanager
    def transaction(self):
        with self.lock:
            self.check()
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                yield self.conn
                self.conn.commit()
            except BaseException as exc:
                try:
                    if self.conn.in_transaction:
                        self.conn.rollback()
                except sqlite3.Error:
                    self.error = DB_ERROR
                if isinstance(
                    exc, (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError)
                ):
                    self.error = DB_ERROR
                    raise StorageError(DB_ERROR) from None
                raise

    def profile(self, adapter, credentials, parameters):
        self.check()
        digest = fingerprint(self.key, adapter, credentials, parameters)
        instant = now().isoformat()
        with self.transaction() as c:
            return c.execute(
                """INSERT INTO profiles VALUES(?,1,?,?,?,?,?)
            ON CONFLICT(format,fingerprint) DO UPDATE SET last_login=excluded.last_login RETURNING id""",
                (str(uuid4()), digest, adapter, canonical(parameters), instant, instant),
            ).fetchone()[0]


class SQLiteStore(MemoryStore):
    """One authorized account (or the autonomous local Mock dataset)."""

    def __init__(self, database, profile):
        super().__init__()
        self.database = database
        self.profile = profile
        self.account = None
        self.saved = {}
        self.saved_generations = {}
        self.recorded = set()

    def margin_enabled(self, account):
        if account != self.account:
            return False
        with self.database.transaction() as c:
            row = c.execute(
                "SELECT enabled FROM margin_settings WHERE profile=? AND account=?",
                (self.profile, account),
            ).fetchone()
            return bool(row and row[0] == 1)

    def set_margin(self, account, enabled):
        if account != self.account or type(enabled) is not bool:
            raise ValueError("account")
        with self.lock, self.database.transaction() as c:
            c.execute(
                """INSERT INTO margin_settings VALUES(?,?,?)
                ON CONFLICT(profile,account) DO UPDATE SET enabled=excluded.enabled""",
                (self.profile, account, int(enabled)),
            )

    def occupied(self, key):
        with self.database.transaction() as c:
            return bool(
                c.execute(
                    "SELECT 1 FROM reservations WHERE broker=? AND account=? AND instrument=?", key
                ).fetchone()
            )

    def load(self, account):
        self.account = account
        c = self.database.conn
        rows = c.execute(
            "SELECT id,definition FROM mandates WHERE profile=? AND (? IS NULL OR account=?) ORDER BY rowid",
            (self.profile, account, account),
        )
        for mid, raw in rows.fetchall():
            m = Mandate.model_validate_json(raw)
            if not m.definition_fixed:
                m.definition_fixed = bool(
                    m.locked_at
                    or c.execute(
                        "SELECT 1 FROM events WHERE mandate=? AND json_extract(data,'$.after')='READY' LIMIT 1",
                        (mid,),
                    ).fetchone()
                )
            for data, snapshot in c.execute(
                "SELECT data,snapshot FROM versions WHERE mandate=? ORDER BY number", (mid,)
            ):
                v = MandateVersion.model_validate_json(data)
                if v.snapshot_schema == 1:
                    try:
                        state = MandateState.model_validate_json(snapshot)
                        if m.executor != "python" and any(
                            k not in m.state_schema or type(val) != type(m.state_schema[k])
                            for k, val in state.state.items()
                        ):
                            raise ValueError
                        v.state = state.state
                        v.phase = state.phase
                    except ValueError:
                        v.snapshot_schema = 0
                if v.snapshot_schema != 1:
                    v.message = "Несовместимая схема состояния. Доступен только просмотр."
                row = c.execute(
                    "SELECT facts FROM orders WHERE single_use=1 AND version=?", (str(v.id),)
                ).fetchone()
                if row:
                    v.execution = json.loads(row[0])
                    v.execution["trades"] = [
                        json.loads(t[0])
                        for t in c.execute(
                            "SELECT data FROM trades WHERE version=? AND client_id=? ORDER BY rowid",
                            (str(v.id), v.execution["client_id"]),
                        )
                    ]
                m.versions.append(v)
            self.mandates[m.id] = m
            if m.active_version_id:
                self.owners[m.key] = (m.id, m.active_version_id)
            self.saved[m.id] = m.model_copy(deep=True)
        self.events = [
            Event.model_validate_json(data)
            for (data,) in c.execute(
                """SELECT e.data FROM events e JOIN mandates m ON m.id=e.mandate
            WHERE m.profile=? AND (? IS NULL OR m.account=?) ORDER BY e.sequence""",
                (self.profile, account, account),
            )
        ]
        self.recorded = {e.id for e in self.events}

    def write(self, c, items, events):
        instant = now().isoformat()
        for m in items:
            c.execute(
                "DELETE FROM reservations WHERE version IN (SELECT id FROM versions WHERE mandate=?)",
                (str(m.id),),
            )
        for m in items:
            mid = str(m.id)
            c.execute(
                """INSERT INTO mandates VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            account=excluded.account,instrument=excluded.instrument,revision=excluded.revision,definition=excluded.definition""",
                (
                    mid,
                    self.profile,
                    m.account_id,
                    m.instrument_id,
                    m.revision,
                    m.model_dump_json(exclude={"script_hash", "versions"}),
                ),
            )
            event = next(
                (
                    x
                    for x in reversed(events)
                    if x.mandate_id == m.id and x.after == Status.DRAFT and x.result == "ok"
                ),
                None,
            )
            if event:
                draft = m.find(event.version_id)
                record = {
                    "title": m.name,
                    "description": m.description,
                    "code": m.script,
                    "ticker": m.ticker,
                    "params": draft.parameters,
                }
                c.execute(
                    "INSERT OR IGNORE INTO draft_history VALUES(?,?,?,?,?,?)",
                    (mid, m.revision, draft.version, event.actor, instant, canonical(record)),
                )
            for v in m.versions:
                vid = str(v.id)
                facts = (v.execution or {}).copy()
                if "preview" in facts:
                    facts["preview"] = {
                        k: x
                        for k, x in facts["preview"].items()
                        if k not in ("available", "available_units")
                    }
                data = v.model_dump(
                    mode="json",
                    exclude={
                        "state",
                        "phase",
                        "execution",
                        "observing",
                        "can_start",
                        "blocked_reason",
                    },
                )
                if facts and "client_id" not in facts:
                    data["execution"] = facts
                snapshot = canonical({"state": v.state, "phase": v.phase})
                c.execute(
                    """INSERT INTO versions VALUES(?,?,?,1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                 revision=revision+1,status=excluded.status,data=excluded.data,
                 snapshot=CASE WHEN ?=1 THEN excluded.snapshot ELSE snapshot END,saved=excluded.saved
                 WHERE versions.data!=excluded.data OR (versions.snapshot!=excluded.snapshot AND ?=1)""",
                    (
                        vid,
                        mid,
                        v.version,
                        v.status,
                        canonical(data),
                        snapshot,
                        instant,
                        v.snapshot_schema,
                        v.snapshot_schema,
                    ),
                )
                if "client_id" in facts:
                    trades = facts.pop("trades", [])
                    c.execute(
                        """INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,1) ON CONFLICT(version,client_id) DO UPDATE SET
                    broker_number=excluded.broker_number,facts=excluded.facts""",
                        (
                            facts["client_id"],
                            vid,
                            facts.get("external_id"),
                            m.instrument_id,
                            m.side,
                            m.order_type,
                            v.parameters.get("price"),
                            v.parameters["lots"],
                            canonical(facts),
                        ),
                    )
                    c.execute(
                        """INSERT INTO commands VALUES(?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(broker,account,uuid) DO UPDATE SET state=excluded.state,checked=excluded.checked""",
                        (
                            m.broker_id,
                            m.account_id,
                            facts["client_id"],
                            vid,
                            "place",
                            facts["client_id"],
                            canonical(v.parameters),
                            facts["created_at"],
                            facts["status"],
                            instant,
                        ),
                    )
                    if facts.get("cancel_requested"):
                        c.execute(
                            """INSERT INTO commands VALUES(?,?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(broker,account,uuid) DO UPDATE SET state=excluded.state,checked=excluded.checked""",
                            (
                                m.broker_id,
                                m.account_id,
                                facts.get("cancel_id", str(v.id)),
                                vid,
                                "cancel",
                                facts["client_id"],
                                "{}",
                                instant,
                                facts["status"],
                                instant,
                            ),
                        )
                    for trade in trades:
                        c.execute(
                            "INSERT INTO trades VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                            (
                                str(v.id),
                                facts["client_id"],
                                trade["execution_id"],
                                canonical(trade),
                            ),
                        )
                if v.status == Status.STARTING and m.key in self.owners:
                    # An existing RUNNING version retains the reservation during preparation.
                    continue
                if v.status in ACTIVE or ("client_id" in facts and facts["status"] not in FINAL):
                    c.execute(
                        "INSERT INTO reservations VALUES(?,?,?,?,?)",
                        (*m.key, vid, facts.get("status", v.status)),
                    )
            if not m.template_id:
                self._reserve_chain(c, m)
        for event in events:
            c.execute(
                "INSERT INTO events(id,mandate,version,data) VALUES(?,?,?,?)",
                (
                    str(event.id),
                    str(event.mandate_id),
                    str(event.version_id),
                    event.model_dump_json(),
                ),
            )

    def commit(self):
        with self.lock:
            self.database.check()
            changed = [
                m
                for m in self.mandates.values()
                if m.key not in self.busy and self.saved.get(m.id) != m
            ]
            events = [
                e
                for e in self.events
                if e.id not in self.recorded and self.mandates[e.mandate_id].key not in self.busy
            ]
            if not changed and not events:
                return
            try:
                with self.database.transaction() as c:
                    self.write(c, changed, events)
            except StorageError:
                for m in changed:
                    self.owners.pop(m.key, None)
                    self.generations[m.key] = self.saved_generations.get(m.key, 0)
                for m in changed:
                    if m.id in self.saved:
                        original = self.saved[m.id].model_copy(deep=True)
                        self.mandates[m.id] = original
                        if original.active_version_id:
                            self.owners[original.key] = (m.id, original.active_version_id)
                    else:
                        self.mandates.pop(m.id, None)
                self.events = [e for e in self.events if e not in events]
                raise
            self.saved_generations.update({m.key: self.generations.get(m.key, 0) for m in changed})
            self.saved.update({m.id: m.model_copy(deep=True) for m in changed})
            self.recorded.update(e.id for e in events)

    def _objects(self, c, table, model):
        condition = "AND x.single_use=0" if table == "orders" else ""
        rows = c.execute(
            f"""SELECT x.facts FROM {table} x JOIN versions v ON v.id=x.version
         JOIN mandates m ON m.id=v.mandate WHERE m.profile=? AND (? IS NULL OR m.account=?) {condition} ORDER BY x.rowid""",
            (self.profile, self.account, self.account),
        )
        return [model.model_validate_json(data) for (data,) in rows]

    def load_objects(self):
        with self.database.transaction() as c:
            return self._objects(c, "orders", Order) + self._objects(c, "stops", StopOrder)

    def load_trades(self):
        with self.database.transaction() as c:
            return [
                Trade.model_validate_json(data)
                for (data,) in c.execute(
                    """SELECT t.data FROM trades t JOIN orders o ON o.client_id=t.client_id AND o.version=t.version
            JOIN versions v ON v.id=o.version JOIN mandates m ON m.id=v.mandate WHERE o.single_use=0 AND m.profile=? AND (? IS NULL OR m.account=?)""",
                    (self.profile, self.account, self.account),
                )
            ]

    def pending_cancels(self):
        with self.database.transaction() as c:
            return {
                target
                for (target,) in c.execute(
                    """SELECT target FROM commands x JOIN versions v ON v.id=x.version JOIN mandates m ON m.id=v.mandate
            WHERE m.profile=? AND x.action='cancel' AND x.state='PENDING'""",
                    (self.profile,),
                )
            }

    @staticmethod
    def _reserve_chain(c, m):
        if any(v.status in ACTIVE for v in m.versions):
            return
        c.execute(
            "DELETE FROM reservations WHERE version IN (SELECT id FROM versions WHERE mandate=?)",
            (str(m.id),),
        )
        pending = c.execute(
            """SELECT v.id FROM versions v JOIN (
           SELECT version FROM orders WHERE single_use=0 AND json_extract(facts,'$.status') NOT IN ('CANCELLED','FILLED','REJECTED')
           UNION ALL SELECT version FROM stops WHERE json_extract(facts,'$.status') NOT IN ('CANCELLED','EXPIRED','REJECTED')
           AND (json_extract(facts,'$.status')!='TRIGGERED' OR json_extract(facts,'$.child_external_id') IS NULL)
        ) x ON x.version=v.id WHERE v.mandate=? LIMIT 1""",
            (str(m.id),),
        ).fetchone()
        if pending:
            c.execute(
                "INSERT INTO reservations VALUES(?,?,?,?,?)", (*m.key, pending[0], "RECONCILE")
            )

    def save_object(self, value, action, trades):
        ctx = value.context
        m = self.mandates.get(UUID(ctx.mandate_id))
        if not m or m.account_id != ctx.account_id or m.instrument_id != ctx.instrument_id:
            raise SDKError("EXECUTION_CONTEXT_REVOKED")
        v = m.find(UUID(ctx.version_id))
        if m.template_id in ("limit_buy", "single_order"):
            # LimitEngine writes the primary intent and projection in one commit.
            if (v.execution or {}).get("client_id") != value.client_id or action in (
                "stop",
                "replace",
            ):
                raise SDKError("EXECUTION_CONTEXT_REVOKED")
            return
        self.commit()
        stop = isinstance(value, StopOrder)
        oid = value.stop_id if stop else value.order_id
        vid = ctx.version_id
        key = (ctx.broker_id, ctx.account_id, value.client_id)
        at = now().isoformat()
        with self.database.transaction() as c:
            if action in ("place", "replace", "stop", "cancel"):
                uuid = str(uuid4()) if action == "cancel" else value.client_id
                if c.execute(
                    "SELECT 1 FROM commands WHERE broker=? AND account=? AND uuid=?",
                    (*key[:2], uuid),
                ).fetchone():
                    raise SDKError("IDEMPOTENCY_CONFLICT")
                c.execute(
                    "INSERT INTO commands VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (*key[:2], uuid, vid, action, oid, value.model_dump_json(), at, "PENDING", at),
                )
            if action == "cancel_rejected" or (value.resolved if stop else value.status in FINAL):
                c.execute(
                    "UPDATE commands SET state=?,checked=? WHERE version=? AND action='cancel' AND target=? AND state='PENDING'",
                    ("REJECTED" if action == "cancel_rejected" else value.status, at, vid, oid),
                )
            if not action:
                c.execute(
                    "UPDATE commands SET state=?,checked=? WHERE broker=? AND account=? AND uuid=? AND version=?",
                    (value.status, at, *key, vid),
                )
            if stop:
                c.execute(
                    "INSERT INTO stops VALUES(?,?,?) ON CONFLICT(version,client_id) DO UPDATE SET facts=excluded.facts",
                    (value.client_id, vid, value.model_dump_json()),
                )
            else:
                c.execute(
                    """INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,0) ON CONFLICT(version,client_id) DO UPDATE SET broker_number=excluded.broker_number,facts=excluded.facts""",
                    (
                        value.client_id,
                        vid,
                        value.external_id,
                        ctx.instrument_id,
                        value.side,
                        value.order_type,
                        str(value.limit_price) if value.limit_price else None,
                        value.lots,
                        value.model_dump_json(),
                    ),
                )
                for (order_id, eid), trade in trades.items():
                    if order_id == oid:
                        c.execute(
                            "INSERT INTO trades VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                            (vid, value.client_id, eid, trade.model_dump_json()),
                        )
            self._reserve_chain(c, m)
            last = c.execute(
                "SELECT status,filled,reason FROM command_changes WHERE version=? AND object_id=? ORDER BY sequence DESC LIMIT 1",
                (vid, oid),
            ).fetchone()
            change = (value.status, getattr(value, "filled_lots", None), value.reason)
            if last != change:
                c.execute(
                    "INSERT INTO command_changes(version,object_id,status,filled,reason,at) VALUES(?,?,?,?,?,?)",
                    (vid, oid, *change, at),
                )
