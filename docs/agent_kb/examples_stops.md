# Стоп-заявки Mandate v1

## 5. Стоп-лосс на текущую позицию

Запрос: «Поставь стоп-лосс по SBER на 240».

Стоп ставится на всю доступную позицию в полных лотах. Срабатывание стопа (`TRIGGERED`) ещё не означает продажу, поэтому поручение завершается, когда не осталось полного лота, или когда стоп истёк либо отменён.

```python
from tradeforge import Mandate


class StopLoss(Mandate):
    parameters = {
        "stop_price": {
            "type": "decimal",
            "unit": "₽",
            "name": "Цена стопа",
            "required": True,
            "minimum": "0.01",
        },
    }
    state = {
        "stop_id": {"type": "string", "default": ""},
        "status": {"type": "string", "default": ""},
    }
    subscriptions = [{"event": "STOP_ORDER_UPDATED"}, {"event": "POSITION_UPDATED"}]
    timers = [{"name": "send", "seconds": 0, "once": True}]

    def on_timer(self, c, event):
        if c.state["status"]:
            return
        position = c.sdk.get_position()
        if position.get("error"):
            c.logger.log(str(position["error"]), "error")
            c.mandate.finish("Позиция недоступна")
            return
        lots = int(position["available_units"]) // c.instrument["lot_size"]
        if lots < 1:
            c.state["status"] = "NO_POSITION"
            c.logger.log("Нет полного лота для защиты", "warning")
            c.mandate.finish("Нет позиции")
            return
        response = c.sdk.place_stop_order(
            side="SELL",
            stop_type="STOP_LOSS",
            lots=lots,
            stop_price=c.parameters["stop_price"],
        )
        c.state["stop_id"] = response.get("stop_id") or ""
        c.state["status"] = response.get("status") or "SENT"
        if response.get("error") or response.get("status") == "REJECTED":
            c.logger.log(
                "Отказ: "
                + str(response.get("error") or response.get("reason") or response.get("status")),
                "error",
            )
            if c.state["status"] != "UNKNOWN":
                c.mandate.finish("Стоп отклонён")

    def on_stop_order_update(self, c, stop):
        if stop["stop_id"] != c.state["stop_id"]:
            return
        c.state["status"] = stop["status"]
        if stop["status"] == "TRIGGERED":
            c.logger.log("Стоп сработал, жду продажу", "info")
        elif stop["status"] in ("EXPIRED", "CANCELLED", "REJECTED"):
            c.mandate.finish("Стоп " + stop["status"])

    def on_position_update(self, c, position):
        if c.state["stop_id"] and int(position["total_units"]) < c.instrument["lot_size"]:
            c.mandate.finish("Нет полных лотов")
```
