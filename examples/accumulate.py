# ruff: noqa: RUF012 - literal declarations required by Mandate v1
from decimal import ROUND_CEILING

from tradeforge import Mandate


class Accumulate(Mandate):
    parameters = {
        "threshold": {
            "name": "Порог",
            "type": "decimal",
            "unit": "₽",
            "minimum": "0.01",
            "default": "310",
            "dependent": True,
        },
        "budget": {
            "name": "Бюджет",
            "type": "decimal",
            "unit": "₽",
            "minimum": "0",
            "default": "10000",
        },
        "step": {
            "name": "Шаг роста",
            "type": "percent",
            "unit": "%",
            "minimum": "0",
            "default": "0.5",
            "dependent": True,
        },
        "offset": {
            "name": "Отступ стопа",
            "type": "percent",
            "unit": "%",
            "minimum": "0",
            "maximum": "100",
            "default": "1",
            "dependent": True,
        },
        "interval": {"name": "Интервал", "type": "interval", "default": "1h", "dependent": True},
    }
    state = {
        "previous": {"type": "decimal", "nullable": True, "default": None},
        "target": {"type": "decimal", "default": "0"},
        "average": {"type": "decimal", "default": "0"},
        "base": {"type": "decimal", "default": "0"},
        "stop": {"type": "decimal", "default": "0"},
        "first": {"type": "datetime", "nullable": True, "default": None},
        "units": {"type": "integer", "default": 0},
        "buy": {"type": "string", "default": ""},
        "sell": {"type": "string", "default": ""},
        "exiting": {"type": "boolean", "default": False},
    }
    subscriptions = [
        {"event": "PRICE_UPDATED"},
        {"event": "CANDLE_CLOSED", "interval": "$interval"},
        {"event": "ORDER_UPDATED"},
        {"event": "TRADE_EXECUTED"},
    ]

    def levels(self, c):
        s, p = c.state, c.parameters
        tick = c.instrument["price_step"]
        s["target"] = (
            (s["average"] * (1 + p["step"] / 100) / tick).to_integral_value(rounding=ROUND_CEILING)
            * tick
            if s["average"]
            else p["threshold"]
        )
        s["stop"] = s["base"] * (1 - p["offset"] / 100)

    def on_start(self, c):
        quote = c.market[c.instrument["instrument_id"]].get("quote")
        c.state["previous"] = quote["price"] if quote else None
        self.levels(c)

    def on_parameters_changed(self, c, event):
        if "interval" in event["changed"]:
            raise ValueError("Несовместимый интервал")
        self.levels(c)

    def on_price(self, c, q):
        s = c.state
        last = s["previous"]
        price = q["price"]
        s["previous"] = price
        if s["exiting"] or s["base"] and price <= s["stop"]:
            self.exit(c)
        elif not s["buy"] and last is not None and last < s["target"] <= price:
            lots = int(c.parameters["budget"] / (price * c.instrument["lot_size"]))
            if not lots:
                c.logger.log("Бюджет меньше стоимости лота")
                return
            result = c.sdk.place_order(side="BUY", lots=lots, limit_price=price)
            s["buy"] = result.get("order_id", "")
            if result.get("error"):
                c.logger.log(result["error"], "warning")

    def reconcile(self, c):
        s = c.state
        totals = c.sdk.execution_summary()
        if "units" not in totals:
            return False
        s["units"] = totals["units"]
        if not s["first"]:
            for trade in c.sdk.list_trades():
                s["first"] = trade["executed_at"]
                s["base"] = trade["price"]
                break
        for o in c.sdk.list_orders():
            if o["status"] not in ("CANCELLED", "REJECTED", "FILLED"):
                continue
            if o["order_id"] == s["buy"]:
                if o["filled_lots"]:
                    if not o["average_price"]:
                        return False
                    s["average"] = o["average_price"]
                s["buy"] = ""
            if o["order_id"] == s["sell"] and o["status"] == "FILLED":
                s["sell"] = ""
        self.levels(c)
        return totals["complete"]

    def exit(self, c):
        s = c.state
        s["exiting"] = True
        if s["buy"]:
            c.sdk.cancel_order(order_id=s["buy"])
        if not self.reconcile(c) or s["buy"] or s["sell"]:
            return
        if not s["units"]:
            c.mandate.finish("Позиция поручения закрыта")
            return
        lot = c.instrument["lot_size"]
        if s["units"] % lot or c.sdk.get_position()["available_units"] < s["units"]:
            c.logger.log("Недостаточно доступных бумаг", "warning")
            return
        result = c.sdk.place_order(side="SELL", order_type="MARKET", lots=s["units"] // lot)
        s["sell"] = result.get("order_id", "blocked")

    def on_order_update(self, c, event):
        self.reconcile(c)
        if c.state["exiting"]:
            self.exit(c)

    def on_trade(self, c, event):
        self.on_order_update(c, event)

    def on_candle_close(self, c, bar):
        s = c.state
        if s["first"] and bar["end"] > s["first"]:
            s["base"] = max(s["base"], bar["close"])
            self.levels(c)
            if s["previous"] is not None and s["previous"] <= s["stop"]:
                self.exit(c)
