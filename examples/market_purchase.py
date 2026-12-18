# ruff: noqa: RUF012 - literal declarations required by Mandate v1
from tradeforge import Mandate


class MarketPurchase(Mandate):
    parameters = {
        "lots": {"name": "Количество лотов", "type": "integer", "minimum": 1, "unit": "лот"},
    }
    state = {"order": {"type": "string", "default": ""}}
    timers = [{"name": "purchase", "seconds": 0, "once": True}]
    subscriptions = [{"event": "ORDER_UPDATED"}, {"event": "TRADE_EXECUTED"}]

    def on_timer(self, c, event):
        order = c.sdk.place_order(side="BUY", order_type="MARKET", lots=c.parameters["lots"])
        c.state["order"] = order.get("order_id", "")
        self.check(c, order)

    def on_order_update(self, c, event):
        if event["order_id"] == c.state["order"]:
            self.check(c, event)

    def on_trade(self, c, event):
        for order in c.sdk.list_orders():
            if order["order_id"] == c.state["order"]:
                self.check(c, order)

    def check(self, c, order):
        if order["status"] == "FILLED":
            c.mandate.finish("Покупка исполнена")
        elif order["status"] in ("CANCELLED", "REJECTED"):
            c.mandate.finish("Статус заявки " + order["status"])
