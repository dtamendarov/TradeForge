"""Static v1 descriptor. Never include a connection, token or account in this object."""

import hashlib
import json
from datetime import date

from packages.domain.trading import SECONDS, Capabilities, Kind

CONTRACT = "3eaf23a25f598fe483c913184acdbd9132bc68d2"
API = "https://github.com/RussianInvestments/investAPI/blob/" + CONTRACT + "/src/docs/contracts/"
# SDK name -> adapter implementation, arguments, result, purpose
CATALOG = {
    "search_instruments": ("search", "query", "Instrument[]", "Поиск бумаги"),
    "get_instrument": (
        "get_instrument",
        "instrument_id",
        "TradingInstrument",
        "Условия торгов и размер лота",
    ),
    "get_last_price": ("get_last_price", "instrument_id", "Quote", "Последняя цена"),
    "get_candles": ("get_candles", "interval,start,end,closed_only", "Candle[]", "История свечей"),
    "get_accounts": ("get_accounts", "", "Account[]", "Открытые счета"),
    "get_balance": ("get_balance", "currency", "Balance", "Деньги и блокировки"),
    "get_position": ("get_position", "", "Position", "Свободный остаток бумаги"),
    "get_positions": ("get_positions", "", "Position[]", "Остатки счёта"),
    "get_portfolio": ("get_portfolio", "", "Portfolio", "Оценка портфеля"),
    "get_operations": (
        "get_operations",
        "start,end,instrument_id,types,cursor,limit",
        "Page",
        "История операций",
    ),
    "get_max_lots": ("get_max_lots", "side,price", "int", "Лимит без займа"),
    "preview_order": (
        "estimate",
        "side,limit_price,lots,budget,currency,order_type",
        "OrderPreview",
        "Расчёт без выставления",
    ),
    "place_order": (
        "place_order",
        "side,limit_price,lots,order_type",
        "Order",
        "Выставление заявки",
    ),
    "replace_order": (
        "replace_order",
        "order_id,limit_price,lots",
        "Order",
        "Замена лимитной заявки",
    ),
    "get_order": ("get_order", "identifier,by", "Order", "Состояние заявки"),
    "list_orders": ("get_order", "version_id,status", "Order[]", "Заявки поручения"),
    "cancel_order": ("cancel_order", "order_id", "Order", "Отмена заявки"),
    "list_trades": ("list_trades", "order_id,version_id", "Trade[]", "Сделки поручения"),
    "place_stop_order": (
        "place_stop_order",
        "side,stop_price,limit_price,lots,expires_at,stop_type",
        "StopOrder",
        "Защитная заявка",
    ),
    "get_stop_order": ("active_stops", "identifier,by", "StopOrder", "Состояние защиты"),
    "list_stop_orders": ("active_stops", "version_id,status", "StopOrder[]", "Защита поручения"),
    "cancel_stop_order": ("cancel_stop_order", "stop_id", "StopOrder", "Отмена защиты"),
    "subscribe": ("subscribe", "kind,handler,interval", "Subscription", "Подписка на события"),
    "unsubscribe": ("unsubscribe", "subscription_id", "None", "Остановка подписки"),
}
UNITS = {
    "lots": "лоты",
    "budget": "валюта счёта",
    "start": "UTC",
    "end": "UTC",
    "expires_at": "UTC",
    "interval": "код интервала",
    "limit": "записи",
}
OPERATIONS = {}
for name, (handler, args, result, purpose) in CATALOG.items():
    mode = (
        "EXECUTE"
        if name.startswith(("cancel", "replace", "place", "subscribe", "unsubscribe"))
        else "PREVIEW"
        if name == "preview_order"
        else "READ"
    )
    OPERATIONS[name] = {
        "handler": handler,
        "purpose": purpose,
        "result": result,
        "parameters": {
            k: UNITS.get(k, "RUB/шт." if "price" in k else "код или идентификатор")
            for k in args.split(",")
            if k
        },
        "mode": mode,
        "rights": "full" if mode == "EXECUTE" else "read",
        "effect": purpose if mode == "EXECUTE" else "none",
        "stages": ["engine"]
        if mode == "EXECUTE"
        else ["plan", "explain", "engine"]
        + (["generate", "fix"] if mode == "READ" else [])
        + (
            ["intake", "modify"]
            if name in {"get_instrument", "get_last_price", "get_candles", "search_instruments"}
            else []
        ),
        "status": "conditional",
        "conditions": ["handler", "session", "stage"]
        + (["confirmed", "risk"] if mode == "EXECUTE" else []),
        "errors": ["RATE_LIMIT", "PERMISSION_DENIED", "ADAPTER_UNAVAILABLE"],
    }
CAPS = {
    "order_types": ["LIMIT", "MARKET"],
    "sides": ["BUY", "SELL"],
    "native_replace": True,
    "stop_types": ["STOP_LOSS", "STOP_LIMIT"],
    "stop_terms": ["GTC", "GTD"],
    "client_lookup": True,
    "subscriptions": sorted(k.value for k in Kind),
    "intervals": sorted(SECONDS),
    "history_intervals": sorted(SECONDS),
    "stream_intervals": sorted(SECONDS),
    "close_confirmation": "history",
    "source": "exchange",
    "max_streams": 100,
    "heartbeat_seconds": 180,
    "page_size": 1000,
    "page_budget": 16,
}
RATE = {
    "window_seconds": 1,
    "requests": 50,
    "per_minute": 1000,
    "cooldown_seconds": 60,
    "tariff": "dynamic",
}


def passport(sandbox):
    env = "sandbox" if sandbox else "production"
    data = {
        "schema": 1,
        "broker": "t_invest",
        "adapter_version": "1.0",
        "api": "v1",
        "contract": CONTRACT,
        "environment": env,
        "checked": "2026-12-21",
        "review_by": "2027-06-21",
        "operations": OPERATIONS,
        "capabilities": CAPS,
        "dependencies": {
            name: {
                "status": "unknown",
                "implementation": "not_implemented",
                "activation": None,
                "sequence": None,
                "mutual_cancel": None,
                "partial": None,
                "disconnect": None,
                "parent_cancel": None,
            }
            for name in ("OTO", "OCO", "bracket")
        },
        "margin": {
            "attributes": "unsupported" if sandbox else "conditional",
            "limits": "conditional",
            "uncovered": "not_implemented",
            "enabled": "unknown",
        },
        "execution": {
            "activation": "stop_price",
            "execution_price": "LIMIT: limit_price, MARKET: unknown",
            "terms": "DAY; stops GTC/GTD",
            "partial": "filled_lots",
            "reserve": "GetPositions + GetMaxLots",
            "prices": ["last", "candles"],
            "main_only": "not_implemented",
        },
        "rate": RATE,
        "evidence": {
            "environment": env,
            "transport": "simulated",
            "status": "contract_only",
            "checks": ["test_passport", "test_limits", "test_permissions"],
            "sources": [
                API + x + ".proto"
                for x in ("orders", "users", "marketdata", "sandbox", "stoporders")
            ],
            "recheck": "adapter, API, environment or tariff change",
            "live": "unknown",
        },
    }
    return json.loads(json.dumps(data, ensure_ascii=False)) | {
        "hash": hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    }


def capabilities(adapter):
    p = adapter.passport()
    if p != passport(adapter.sandbox) or not date.fromisoformat(
        p["checked"]
    ) <= date.today() <= date.fromisoformat(p["review_by"]):
        return Capabilities(operations=frozenset())
    available = {
        k
        for k, v in p["operations"].items()
        if v["status"] in ("conditional", "supported")
        and "engine" in v["stages"]
        and v["mode"]
        == (
            "EXECUTE"
            if k.startswith(("cancel", "replace", "place", "subscribe", "unsubscribe"))
            else "PREVIEW"
            if k == "preview_order"
            else "READ"
        )
        and callable(getattr(adapter, v["handler"], None))
    }
    return Capabilities.model_validate(dict(p["capabilities"], operations=available), strict=False)
