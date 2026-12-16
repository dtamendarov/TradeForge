# ruff: noqa: RUF012 - literal declarations required by Mandate v1
from tradeforge import Mandate


class Observer(Mandate):
    parameters = {}
    state = {
        "opened": {"type": "integer", "default": 0},
        "updated": {"type": "integer", "default": 0},
        "closed": {"type": "integer", "default": 0},
        "fast": {"type": "integer", "default": 0},
        "slow": {"type": "integer", "default": 0},
        "daily": {"type": "integer", "default": 0},
    }
    subscriptions = [
        {"event": "CANDLE_OPENED", "interval": "5m"},
        {"event": "CANDLE_UPDATED", "interval": "5m"},
        {"event": "CANDLE_CLOSED", "interval": "5m"},
        {"event": "CANDLE_OPENED", "interval": "1h"},
        {"event": "CANDLE_UPDATED", "interval": "1h"},
        {"event": "CANDLE_CLOSED", "interval": "1h"},
    ]
    timers = [{"name": "fast", "seconds": 2}, {"name": "slow", "seconds": 5}]
    schedules = [{"name": "daily", "zone": "Europe/Moscow", "time": "10:00"}]

    def on_candle_open(self, c, bar):
        c.state["opened"] += 1

    def on_candle_update(self, c, bar):
        c.state["updated"] += 1

    def on_candle_close(self, c, bar):
        c.state["closed"] += 1

    def on_timer(self, c, event):
        c.state[event["name"]] += 1

    def on_schedule(self, c, event):
        c.state[event["name"]] += 1
