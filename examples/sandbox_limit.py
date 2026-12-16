# ruff: noqa: RUF012 - literal Mandate declarations
from tradeforge import Mandate


class SandboxLimit(Mandate):
    parameters = {"price": {"type": "decimal", "unit": "₽", "name": "Лимит", "minimum": "0.01"}}
    state = {
        "order": {"type": "string", "default": ""},
        "result": {"type": "string", "default": ""},
    }
    timers = [{"name": "once", "seconds": 0, "once": True}]
    subscriptions = [{"event": "ORDER_UPDATED"}]

    def on_timer(self, c, event):
        if not c.account["sandbox"]:
            c.logger.log("Разрешена только песочница", "warning")
            return
        response = c.sdk.place_order(side="BUY", lots=1, limit_price=c.parameters["price"])
        c.state["order"] = response.get("order_id", "")
        c.state["result"] = response["status"]

    def on_order_update(self, c, order):
        if order["order_id"] == c.state["order"]:
            c.state["result"] = order["status"]
