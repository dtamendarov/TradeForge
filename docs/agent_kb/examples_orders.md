# Примеры поручений Mandate v1


Общие правила во всех примерах:
- заявка отправляется один раз, защита — через `c.state`;
- `client_id` не передаётся;
- поручение завершается, когда заявка дошла до окончательного статуса.

## 1. Рыночная покупка N лотов

Запрос: «Купи 5 лотов YDEX по рынку».

```python
from tradeforge import Mandate


class MarketBuy(Mandate):
    parameters = {
        "lots": {"type": "integer", "name": "Лоты", "required": True, "default": 5, "minimum": 1},
    }
    state = {
        "order_id": {"type": "string", "default": ""},
        "status": {"type": "string", "default": ""},
    }
    subscriptions = [{"event": "ORDER_UPDATED"}]
    timers = [{"name": "send", "seconds": 0, "once": True}]

    def on_timer(self, c, event):
        if c.state["status"]:
            return
        response = c.sdk.place_order(side="BUY", lots=c.parameters["lots"], order_type="MARKET")
        c.state["order_id"] = response.get("order_id") or ""
        c.state["status"] = response.get("status") or "SENT"
        if response.get("error") or response.get("status") == "REJECTED":
            c.logger.log(
                "Отказ: "
                + str(response.get("error") or response.get("reason") or response.get("status")),
                "error",
            )
            if c.state["status"] != "UNKNOWN":
                c.mandate.finish("Заявка отклонена")

    def on_order_update(self, c, order):
        if order["order_id"] != c.state["order_id"]:
            return
        c.state["status"] = order["status"]
        if order["status"] in ("FILLED", "CANCELLED", "REJECTED"):
            current = c.sdk.get_order(identifier=order["order_id"])
            if current.get("status") in ("FILLED", "CANCELLED", "REJECTED") and not current.get(
                "error"
            ):
                c.mandate.finish("Заявка " + current["status"])
```

## 2. Рыночная продажа всей доступной позиции

Запрос: «Продай всё SBER по рынку».

```python
from tradeforge import Mandate


class MarketSellAll(Mandate):
    parameters = {}
    state = {
        "order_id": {"type": "string", "default": ""},
        "status": {"type": "string", "default": ""},
    }
    subscriptions = [{"event": "ORDER_UPDATED"}]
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
            c.logger.log("Нет полного лота для продажи", "warning")
            c.mandate.finish("Нет позиции")
            return
        response = c.sdk.place_order(side="SELL", lots=lots, order_type="MARKET")
        c.state["order_id"] = response.get("order_id") or ""
        c.state["status"] = response.get("status") or "SENT"
        if response.get("error") or response.get("status") == "REJECTED":
            c.logger.log(
                "Отказ: "
                + str(response.get("error") or response.get("reason") or response.get("status")),
                "error",
            )
            if c.state["status"] != "UNKNOWN":
                c.mandate.finish("Заявка отклонена")

    def on_order_update(self, c, order):
        if order["order_id"] != c.state["order_id"]:
            return
        c.state["status"] = order["status"]
        if order["status"] in ("FILLED", "CANCELLED", "REJECTED"):
            current = c.sdk.get_order(identifier=order["order_id"])
            if current.get("status") in ("FILLED", "CANCELLED", "REJECTED") and not current.get(
                "error"
            ):
                c.mandate.finish("Заявка " + current["status"])
```

## 3. Лимитная покупка с отменой по времени

Запрос: «Купи 2 лота SBER по 250, если за 10 минут не исполнится — отмени».

Период таймера задаётся литералом, поэтому время ожидания считается в минутах через таймер с периодом 60 секунд.

```python
from tradeforge import Mandate


class LimitBuyTimeout(Mandate):
    parameters = {
        "lots": {"type": "integer", "name": "Лоты", "required": True, "default": 2, "minimum": 1},
        "price": {
            "type": "decimal",
            "unit": "₽",
            "name": "Цена",
            "required": True,
            "minimum": "0.01",
        },
        "wait_minutes": {"type": "integer", "name": "Ждать, мин", "default": 10, "minimum": 1},
    }
    state = {
        "order_id": {"type": "string", "default": ""},
        "status": {"type": "string", "default": ""},
        "minutes": {"type": "integer", "default": 0},
        "cancel_sent": {"type": "boolean", "default": False},
    }
    subscriptions = [{"event": "ORDER_UPDATED"}]
    timers = [{"name": "send", "seconds": 0, "once": True}, {"name": "minute", "seconds": 60}]

    def on_timer(self, c, event):
        if event["name"] == "send":
            self.send(c)
        elif event["name"] == "minute":
            self.check_timeout(c)

    def send(self, c):
        if c.state["status"]:
            return
        response = c.sdk.place_order(
            side="BUY", lots=c.parameters["lots"], limit_price=c.parameters["price"]
        )
        c.state["order_id"] = response.get("order_id") or ""
        c.state["status"] = response.get("status") or "SENT"
        if response.get("error") or response.get("status") == "REJECTED":
            c.logger.log(
                "Отказ: "
                + str(response.get("error") or response.get("reason") or response.get("status")),
                "error",
            )
            if c.state["status"] != "UNKNOWN":
                c.mandate.finish("Заявка отклонена")

    def check_timeout(self, c):
        if not c.state["order_id"] or c.state["cancel_sent"]:
            return
        c.state["minutes"] += 1
        if c.state["minutes"] >= c.parameters["wait_minutes"]:
            c.state["cancel_sent"] = True
            result = c.sdk.cancel_order(order_id=c.state["order_id"])
            if result.get("error") or result.get("status") in ("UNKNOWN", "REJECTED"):
                c.logger.log("Проверьте результат отмены", "warning")
                return
            c.logger.log("Время ожидания истекло, отменяю заявку", "info")

    def on_order_update(self, c, order):
        if order["order_id"] != c.state["order_id"]:
            return
        c.state["status"] = order["status"]
        if order["status"] in ("FILLED", "CANCELLED", "REJECTED"):
            current = c.sdk.get_order(identifier=order["order_id"])
            if current.get("status") in ("FILLED", "CANCELLED", "REJECTED") and not current.get(
                "error"
            ):
                c.mandate.finish("Заявка " + current["status"])
```

## 4. Покупка по рынку при снижении цены до уровня

Запрос: «Купи 1 лот LKOH по рынку, когда цена опустится до 6500».

`on_price` вызывается на каждое изменение цены, поэтому проверка `c.state` перед отправкой обязательна.

```python
from tradeforge import Mandate


class BuyOnDrop(Mandate):
    parameters = {
        "lots": {"type": "integer", "name": "Лоты", "required": True, "default": 1, "minimum": 1},
        "level": {
            "type": "decimal",
            "unit": "₽",
            "name": "Уровень",
            "required": True,
            "minimum": "0.01",
        },
    }
    state = {
        "order_id": {"type": "string", "default": ""},
        "status": {"type": "string", "default": ""},
    }
    subscriptions = [{"event": "PRICE_UPDATED"}, {"event": "ORDER_UPDATED"}]

    def on_price(self, c, quote):
        if c.state["status"]:
            return
        if quote["price"] > c.parameters["level"]:
            return
        response = c.sdk.place_order(side="BUY", lots=c.parameters["lots"], order_type="MARKET")
        c.state["order_id"] = response.get("order_id") or ""
        c.state["status"] = response.get("status") or "SENT"
        c.logger.log("Цена " + str(quote["price"]) + " достигла уровня", "info")
        if response.get("error") or response.get("status") == "REJECTED":
            c.logger.log(
                "Отказ: "
                + str(response.get("error") or response.get("reason") or response.get("status")),
                "error",
            )
            if c.state["status"] != "UNKNOWN":
                c.mandate.finish("Заявка отклонена")

    def on_order_update(self, c, order):
        if order["order_id"] != c.state["order_id"]:
            return
        c.state["status"] = order["status"]
        if order["status"] in ("FILLED", "CANCELLED", "REJECTED"):
            current = c.sdk.get_order(identifier=order["order_id"])
            if current.get("status") in ("FILLED", "CANCELLED", "REJECTED") and not current.get(
                "error"
            ):
                c.mandate.finish("Заявка " + current["status"])
```
