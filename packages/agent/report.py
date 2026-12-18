"""Public task metrics. Never include prompts, tool arguments, source or broker data."""

from time import monotonic


class Report:
    def __init__(self, model, cfg):
        self.model = model
        self.limits = {
            "requests": cfg.max_requests,
            "tools": cfg.max_tools,
            "tokens": cfg.max_tokens,
            "time": cfg.task_seconds,
        }
        self.steps = []
        self.started = None
        self.limit = None

    def begin(self, stage):
        if self.started is not None and self.steps[-1]["stage"] == stage:
            return
        self.end()
        self.started = monotonic()
        self.steps.append({"stage": stage, "http": [], "tools": [], "input": None, "output": None})

    def record(self, event, fields):
        if self.started is None:
            return
        step = self.steps[-1]
        if event == "http":
            step["http"].append(fields["status"])
        elif event == "run":
            if fields["unmeasured"]:
                step["partial"] = True
            if fields["input_tokens"] or fields["output_tokens"]:
                step.update(input=fields["input_tokens"], output=fields["output_tokens"])
        elif event == "tool":
            step["tools"].append({"origin": fields["origin"], "name": fields["name"]})
        elif event == "limit":
            self.limit = fields["resource"]
        elif event == "outcome":
            step["outcome"] = fields["kind"]

    def end(self, code=None):
        if self.started is not None:
            self.steps[-1]["ms"] = round(1000 * (monotonic() - self.started))
            if code:
                self.steps[-1]["code"] = code
            self.started = None

    def view(self, budget):
        steps = self.steps.copy()
        if self.started is not None:
            steps[-1] = dict(steps[-1], ms=round(1000 * (monotonic() - self.started)))
        return {
            "model": self.model,
            "limits": self.limits,
            "limit": self.limit,
            "requests": budget.requests,
            "tools": budget.tools,
            "tokens": budget.tokens,
            "partial": any(s.get("partial") or (s["http"] and s["input"] is None) for s in steps),
            "ms": sum(s["ms"] for s in steps),
            "steps": steps,
        }
