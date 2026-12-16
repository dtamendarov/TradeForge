"""Read-only account views and explicit reconciliation, scoped to the current account."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from apps.backend.broker import session_header, session_id
from packages.domain import SDKError
from packages.domain.mandates import Model, Text, now
from packages.domain.trading import Balance, Page, Portfolio, Position
from packages.trading_sdk import Session


class Scope(Model):
    account_id: Text


class History(Scope):
    start: datetime
    end: datetime
    instrument_id: str | None = None
    types: list[str] = Field(default_factory=list)
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=100)


class Overview(BaseModel):
    account_id: str
    balance: Balance | None = None
    portfolio: Portfolio | None = None
    positions: tuple[Position, ...] | None = None
    orders: list[dict] | None = None
    stops: list[dict] | None = None
    checked: dict[str, datetime] = Field(default_factory=dict)
    errors: dict[str, str] = Field(default_factory=dict)


def check(e, account):
    if not account or account != e.db.account:
        raise SDKError("ACCOUNT_UNAVAILABLE")


def records(e, mid):
    m = e.read(mid)
    check(e, m.account_id)
    rows = [
        dict(v.execution, version_id=str(v.id), side=m.side, order_type=m.order_type)
        for v in m.versions
        if (v.execution or {}).get("client_id")
    ]
    if m.template_id in ("single_order", "limit_buy"):
        return rows
    for obj in e.sdk.objects(mid):
        row = obj.model_dump(mode="json")
        row["version_id"] = row.pop("context")["version_id"]
        row["trades"] = [t.model_dump(mode="json") for t in e.sdk.executions(obj)]
        rows.append(row)
    return rows


def overview(e, account):
    check(e, account)
    data = e.views.setdefault(account, Overview(account_id=account))
    known = {
        r["external_id"]: str(m.id)
        for m in e.db.mandates.values()
        for r in records(e, m.id)
        if r.get("external_id") and "stop_id" not in r
    }
    stops = {x.external_id: x.context.mandate_id for x in e.sdk.stops() if x.external_id}
    for key, load in (
        ("balance", lambda: e.adapter.get_balance(account, "RUB")),
        ("positions", lambda: e.adapter.get_positions(account)),
        ("portfolio", lambda: e.adapter.get_portfolio(account)),
        (
            "orders",
            lambda: [
                {**x, "mandate_id": known.get(x["external_id"])}
                for x in e.adapter.active_orders(account)
            ],
        ),
        (
            "stops",
            lambda: [
                {**x, "mandate_id": stops.get(x["external_id"])}
                for x in e.adapter.active_stops(account)
            ],
        ),
    ):
        try:
            setattr(data, key, load())
            data.checked[key] = now()
            data.errors.pop(key, None)
        except SDKError as exc:
            if exc.code == "BAD_TOKEN":
                raise
            data.errors[key] = str(exc)
    return data.model_copy(deep=True)


def register_account(app, broker):
    router = APIRouter(
        prefix="/api/v1/account", tags=["Account"], dependencies=[Depends(session_header)]
    )

    @router.post("/summary")
    def summary(request: Request, body: Scope) -> Overview:
        with broker.scope(session_id(request)) as e:
            return overview(e, body.account_id)

    @router.post("/positions")
    def positions(request: Request, body: Scope) -> tuple[Position, ...]:
        with broker.scope(session_id(request)) as e:
            check(e, body.account_id)
            return e.adapter.get_positions(body.account_id)

    @router.post("/operations")
    def operations(request: Request, body: History) -> Page:
        with broker.scope(session_id(request)) as e:
            check(e, body.account_id)
            return e.sdk.get_operations(
                body.account_id,
                body.start,
                body.end,
                body.instrument_id,
                body.types,
                body.cursor,
                body.limit,
            )

    @router.get("/mandates/{mid}/orders")
    def objects(request: Request, mid: UUID) -> list[dict]:
        """Ordinary orders, replacement links, stops, child IDs and executions."""
        with broker.scope(session_id(request)) as e:
            return records(e, mid)

    @router.post("/mandates/{mid}/orders/{identifier}/reconcile")
    def reconcile(request: Request, mid: UUID, identifier: UUID) -> list[dict]:
        with broker.scope(session_id(request)) as e:
            check(e, e.read(mid).account_id)
            for x in e.sdk.objects(mid):
                session = Session(e.sdk, x.context)
                if getattr(x, "stop_id", None) == str(identifier):
                    session.get_stop_order(str(identifier))
                    return records(e, mid)
                if getattr(x, "order_id", None) == str(identifier):
                    session.get_order(str(identifier))
                    return records(e, mid)
            for v in e.read(mid).versions:
                d = v.execution or {}
                if str(identifier) in (d.get("client_id"), d.get("order_id")):
                    if mid in e.pending and e.pending[mid][1].client_id == d["client_id"]:
                        e.reconcile(mid, v.id)
                    return records(e, mid)
            raise SDKError("ORDER_NOT_FOUND")

    app.include_router(router)
