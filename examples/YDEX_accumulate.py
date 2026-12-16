# ruff: noqa: RUF012 - Mandate v1 uses literal declarations
from decimal import ROUND_CEILING, ROUND_FLOOR

from tradeforge import Mandate


class YandexGrowth(Mandate):
    parameters = {
        "step": {
            "name": "Рост от исполнения",
            "type": "percent",
            "unit": "%",
            "minimum": "0.001",
            "default": "0.1",
            "dependent": True,
        },
        "offset": {
            "name": "Отступ стопа",
            "type": "percent",
            "unit": "%",
            "minimum": "0.001",
            "maximum": "99",
            "default": "1",
            "dependent": True,
        },
    }
    state = {
        "started": {"type": "boolean", "default": False},
        "first": {"type": "datetime", "nullable": True, "default": None},
        "last_fill": {"type": "decimal", "default": "0"},
        "target": {"type": "decimal", "default": "0"},
        "peak": {"type": "decimal", "default": "0"},
        "stop": {"type": "decimal", "default": "0"},
        "trigger": {"type": "decimal", "default": "0"},
        "stop_id": {"type": "string", "default": ""},
        "stop_status": {"type": "string", "default": ""},
        "protected": {"type": "integer", "default": 0},
        "replacing": {"type": "boolean", "default": False},
        "child": {"type": "string", "default": ""},
        "sold_by_stop": {"type": "integer", "default": 0},
        "last": {"type": "decimal", "default": "0"},
        "units": {"type": "integer", "default": 0},
        "pending": {"type": "string", "default": ""},
        "side": {"type": "string", "default": ""},
        "counted": {"type": "integer", "default": 0},
        "cancel_sent": {"type": "boolean", "default": False},
        "exiting": {"type": "boolean", "default": False},
        "buy_blocked": {"type": "boolean", "default": False},
        "review": {"type": "boolean", "default": False},
    }
    subscriptions = [
        {"event": "PRICE_UPDATED"},
        {"event": "CANDLE_CLOSED", "interval": "1h"},
        {"event": "ORDER_UPDATED"},
        {"event": "STOP_ORDER_UPDATED"},
        {"event": "TRADE_EXECUTED"},
    ]
    timers = [
        {"name": "entry", "seconds": 0, "once": True},
        {"name": "check", "seconds": 5},
    ]

    def on_start(self, c):
        if c.instrument["ticker"] != "YDEX" or c.instrument["lot_size"] != 1:
            raise ValueError("Нужна акция YDEX с лотом в одну штуку")
        if not c.instrument.get("price_step") or c.instrument["price_step"] <= 0:
            raise ValueError("Неизвестен шаг цены")

    def levels(self, c):
        s = c.state
        tick = c.instrument["price_step"]
        raw = s["last_fill"] * (1 + c.parameters["step"] / 100)
        s["target"] = (raw / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        s["stop"] = s["peak"] * (1 - c.parameters["offset"] / 100)

        # Last valid tick satisfying the original price <= stop condition.
        s["trigger"] = (s["stop"] / tick).to_integral_value(rounding=ROUND_FLOOR) * tick

    def on_parameters_changed(self, c, event):
        self.levels(c)

    def alert(self, c, message):
        c.state["review"] = True
        c.logger.log(message, "error")

    def submit(self, c, side, lots):
        s = c.state
        if s["pending"] or s["review"] or lots <= 0:
            return
        response = c.sdk.place_order(side=side, order_type="MARKET", lots=lots)
        if not response.get("order_id"):
            if side == "BUY" and response.get("status") == "REJECTED":
                s["buy_blocked"] = True
                c.logger.log("Покупка отклонена. Докупки отключены", "warning")
            else:
                self.alert(c, "Проверьте результат заявки у брокера. Автоповтора нет")
            return
        s["pending"] = response["order_id"]
        s["side"] = side
        s["counted"] = 0
        s["cancel_sent"] = False
        self.apply(c, response)

    def apply(self, c, order):
        s = c.state
        if not s["pending"] or order.get("order_id") != s["pending"]:
            return
        filled = order["filled_lots"]
        if filled < s["counted"] or order.get("discrepancy"):
            self.alert(c, "Расхождение исполнений. Требуется сверка")
            return
        if s["side"] == "BUY" and filled:
            price = order.get("average_price")
            if not price:
                return
            if s["first"] is None:
                s["first"] = order["updated_at"]
                for trade in c.sdk.list_trades():
                    if trade["order_id"] == s["pending"]:
                        s["first"] = trade["executed_at"]
                        break
                s["peak"] = price
            s["last_fill"] = price
            self.levels(c)
        delta = filled - s["counted"]
        s["units"] += delta if s["side"] == "BUY" else -delta
        s["counted"] = filled
        if order["status"] in ("CANCELLED", "REJECTED", "FILLED"):
            s["pending"] = ""
            if s["side"] == "BUY" and not filled:
                s["buy_blocked"] = True
                c.logger.log("Покупка не исполнена, новые покупки отключены", "warning")
            if s["side"] == "SELL" and s["units"] > 0:
                self.alert(c, "Остались непроданные акции. Проверьте позицию")

    def record_stop(self, c, stop):
        s = c.state
        if not stop.get("stop_id") or stop.get("error"):
            s["stop_status"] = "UNKNOWN"
            s["protected"] = 0
            self.alert(c, "Статус защиты не подтверждён. Сверьте стоп у брокера")
            return
        s["stop_id"] = stop["stop_id"]
        status = stop["status"]
        s["stop_status"] = status
        s["protected"] = stop["lots"] if status == "ACTIVE" else 0
        if status == "TRIGGERED":
            s["exiting"] = True
            s["child"] = stop.get("child_external_id") or ""
        elif status == "CANCELLED" and s["replacing"]:
            s["stop_id"] = ""
            s["replacing"] = False
        elif status in ("REJECTED", "EXPIRED", "CANCELLED"):
            self.alert(c, "Брокерский стоп не действует. Проверьте позицию")
        elif status == "UNKNOWN" and not stop.get("external_id"):
            self.alert(c, "Нет подтверждения постановки стопа. Повтор заблокирован")

    def exit_position(self, c):
        s = c.state
        if s["pending"] and s["side"] == "BUY" and not s["cancel_sent"]:
            s["cancel_sent"] = True
            self.apply(c, c.sdk.cancel_order(order_id=s["pending"]))
        if s["pending"] or s["review"]:
            return
        if s["stop_id"]:
            # An activated stop owns the sale until its child is reconciled.
            if not s["child"]:
                return
            child = c.sdk.get_order(identifier=s["child"], by="external")
            if child.get("parent_stop") != s["stop_id"] or child.get("discrepancy"):
                self.alert(c, "Не удалось сверить исполнение стопа")
                return
            delta = child["filled_lots"] - s["sold_by_stop"]
            if delta < 0 or delta > s["units"]:
                self.alert(c, "Расхождение количества акций после стопа")
                return
            s["units"] -= delta
            s["sold_by_stop"] = child["filled_lots"]
            if child["status"] != "FILLED":
                if child["status"] in ("CANCELLED", "REJECTED"):
                    self.alert(c, "Стоп сработал, но продажа не завершена")
                return
        if not s["units"]:
            c.mandate.finish("Позиция YDEX по поручению закрыта")
            return
        # A late purchase can fill while the original stop is triggering.
        available = c.sdk.get_position().get("available_units")
        if available is None or available < s["units"]:
            c.logger.log("Ожидание доступного остатка YDEX", "warning")
            return
        self.submit(c, "SELL", s["units"])

    def protect(self, c, refresh=False):
        s = c.state
        if s["review"]:
            return
        if s["stop_id"] and s["stop_status"] != "TRIGGERED":
            if (
                not refresh
                and not s["replacing"]
                and s["protected"] == s["units"]
                and s["last"] > s["trigger"]
            ):
                return
            stop = c.sdk.get_stop_order(identifier=s["stop_id"])
            self.record_stop(c, stop)
            if s["review"]:
                return
            if s["stop_status"] == "ACTIVE":
                if s["replacing"] or (
                    stop["lots"] == s["units"] and stop["stop_price"] == s["trigger"]
                ):
                    return
                if 0 < s["last"] <= stop["stop_price"]:
                    return
                # Keep the existing protection while a new fill is still settling.
                if s["units"] > stop["lots"]:
                    available = c.sdk.get_position().get("available_units")
                    if available is None or available < s["units"]:
                        return
                s["replacing"] = True
                self.record_stop(c, c.sdk.cancel_stop_order(stop_id=s["stop_id"]))
            if s["review"] or (s["stop_id"] and not s["exiting"]):
                return
        if s["stop_status"] == "TRIGGERED" and not s["child"]:
            self.record_stop(c, c.sdk.get_stop_order(identifier=s["stop_id"]))
        if not s["stop_id"] and s["units"] and 0 < s["last"] <= s["trigger"]:
            s["exiting"] = True
        if s["exiting"]:
            self.exit_position(c)
            return
        if not s["units"] or s["review"]:
            return
        if s["trigger"] <= 0:
            self.alert(c, "Стоп ниже минимального шага цены")
            return
        stop = c.sdk.place_stop_order(
            side="SELL",
            stop_type="STOP_LOSS",
            lots=s["units"],
            stop_price=s["trigger"],
            expiration="GTC",
        )
        self.record_stop(c, stop)
        if s["stop_status"] == "ACTIVE":
            c.logger.log(
                "Стоп YDEX · " + str(s["protected"]) + " шт. по " + str(s["trigger"]) + " ₽"
            )

    def on_stop_order_update(self, c, event):
        if event["stop_id"] == c.state["stop_id"] and event["status"] != c.state["stop_status"]:
            self.protect(c, True)

    def on_timer(self, c, event):
        s = c.state
        if event["name"] == "entry" and not s["started"]:
            s["started"] = True
            self.submit(c, "BUY", 1)
        elif s["pending"] and not s["review"]:
            self.apply(c, c.sdk.get_order(identifier=s["pending"]))
        self.protect(c, True)

    def on_price(self, c, q):
        s = c.state
        s["last"] = q["price"]
        self.protect(c, s["last"] >= s["target"])
        if s["exiting"] or s["review"] or s["pending"] or s["buy_blocked"]:
            return
        if (
            s["units"]
            and s["last"] >= s["target"]
            and s["stop_status"] == "ACTIVE"
            and not s["replacing"]
            and s["protected"] == s["units"]
            and s["last"] > s["trigger"]
        ):
            self.submit(c, "BUY", 1)
            self.protect(c)

    def on_candle_close(self, c, bar):
        s = c.state
        if s["first"] and bar["end"] > s["first"] and bar["close"] > s["peak"]:
            s["peak"] = bar["close"]
            self.levels(c)
            self.protect(c, True)

    def on_order_update(self, c, event):
        self.apply(c, event)
        self.protect(c)

    def on_trade(self, c, event):
        if c.state["pending"] and event["order_id"] == c.state["pending"]:
            self.apply(c, c.sdk.get_order(identifier=event["order_id"]))
        self.protect(c)
