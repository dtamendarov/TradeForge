from decimal import Decimal

from packages.domain.mandates import MandateState


class DemoRuntime:
    """Pure simulation. No source text, network or background workers."""

    def prepare(self, version_id, parameters, initial):
        return MandateState(phase="Учебный запуск", state=initial)

    def transfer(self, prepared, previous):
        prepared.phase = previous.phase
        prepared.state.update({k: v for k, v in previous.state.items() if k in prepared.state})
        return prepared

    def activate(self, version_id, parameters, snapshot):
        state = snapshot.state
        if {"step", "stop"} <= parameters.keys() and {
            "last_buy",
            "max_close",
            "next_buy",
            "stop_level",
        } <= state.keys():
            step = Decimal(parameters["step"]) / 100
            stop = Decimal(parameters["stop"]) / 100
            state["next_buy"] = format(Decimal(state["last_buy"]) * (1 + step), ".2f")
            state["stop_level"] = format(Decimal(state["max_close"]) * (1 - stop), ".2f")
        return snapshot

    def stop(self, version_id):
        return True
