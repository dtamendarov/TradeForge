"""Source coordinates refer to the submitted program, never to generated stubs."""

import ast

from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.contract import HANDLERS, WORK


def location(source, node):
    line = source.splitlines()[node.lineno - 1]
    return {"line": node.lineno, "column": len(line.encode()[: node.col_offset].decode()) + 1}


def symbols(source, tree, spec, *, single=False, caps=None, reads=None):
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef))
    fields = {n.targets[0].id: n.value for n in cls.body if isinstance(n, ast.Assign)}
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}

    def reject(node, field, expected, actual, hint, handler=None):
        raise Problem(
            "INVALID_DEFINITION",
            hint,
            dict(
                location(source, node),
                stage="contract",
                handler=handler,
                field=field,
                expected=expected,
                actual=actual,
                hint=hint,
            ),
        )

    for name, fn in methods.items():
        aliases = {}
        # Bind only after evaluating the RHS, including assignments on the same line.
        nodes = (
            n
            for n in ast.walk(fn)
            if isinstance(n, (ast.Assign, ast.AnnAssign, ast.Subscript, ast.Call))
        )
        for node in sorted(
            nodes,
            key=lambda n: (
                n.end_lineno,
                n.end_col_offset,
                isinstance(n, (ast.Assign, ast.AnnAssign)),
            ),
        ):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                group = (
                    value.attr
                    if isinstance(value, ast.Attribute)
                    else aliases.get(value.id)
                    if isinstance(value, ast.Name)
                    else None
                )
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name):
                        aliases[target.id] = group
                continue
            if isinstance(node, ast.Subscript):
                obj, key = node.value, node.slice
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"get", "pop", "setdefault"}
                and node.args
            ):
                obj, key = node.func.value, node.args[0]
            else:
                continue
            group = (
                obj.attr
                if isinstance(obj, ast.Attribute)
                else aliases.get(obj.id)
                if isinstance(obj, ast.Name)
                else None
            )
            if group not in ("parameters", "state"):
                continue
            if (
                not isinstance(key, ast.Constant)
                or not isinstance(key.value, str)
                or key.value not in spec[group]
            ):
                actual = (
                    key.value
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                    else "dynamic"
                )
                reject(
                    key,
                    group,
                    list(spec[group]),
                    actual,
                    f"Используйте объявленный ключ {group}. Для состояния задайте тип и default.",
                    name,
                )
            if group == "parameters" and reads is not None:
                reads.add(key.value)
            if group == "parameters" and (
                (isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load))
                or (isinstance(node, ast.Call) and node.func.attr != "get")
            ):
                reject(node, group, "read-only", "write", "Изменять можно только state.", name)

    active = set()
    sources = set()
    for group in ("subscriptions", "timers", "schedules"):
        for i, row in enumerate(spec[group]):
            node = fields[group].elts[i]
            event = row.get("event") if isinstance(row, dict) else None
            handler = (
                HANDLERS.get(event)
                if group == "subscriptions" and isinstance(event, str)
                else {"timers": "on_timer", "schedules": "on_schedule"}.get(group)
            )
            if not isinstance(row, dict) or not handler or handler not in methods:
                reject(
                    node,
                    group,
                    handler or list(HANDLERS),
                    "missing",
                    "Проверьте источник и добавьте соответствующий обработчик.",
                    handler,
                )
            if (
                group == "subscriptions"
                and caps
                and (
                    event not in caps.subscriptions
                    or (
                        not str(row.get("interval", "")).startswith("$")
                        and row.get("interval", "1m") not in caps.stream_intervals
                    )
                )
            ):
                reject(
                    node,
                    group,
                    "supported",
                    event,
                    "Используйте доступные события и интервалы адаптера.",
                    handler,
                )
            if group == "subscriptions":
                identity = (event, row.get("instrument"), row.get("interval", "1m"))
            else:
                required = {"name", "seconds"} if group == "timers" else {"name", "zone", "time"}
                if not required <= row.keys() or not row["name"]:
                    reject(
                        node,
                        group,
                        sorted(required),
                        list(row),
                        "Заполните обязательные поля источника.",
                        handler,
                    )
                identity = (row["name"],)
            if not all(x is None or isinstance(x, str) for x in identity) or identity in sources:
                reject(
                    node, group, "unique", group, "Проверьте тип и уникальность источника.", handler
                )
            sources.add(identity)
            for value in row.values():
                if (
                    isinstance(value, str)
                    and value.startswith("$")
                    and value[1:] not in spec["parameters"]
                ):
                    reject(
                        node,
                        group,
                        list(spec["parameters"]),
                        value,
                        "Объявите параметр источника.",
                        handler,
                    )
            active.add(handler)
    if not active:
        reject(
            cls,
            "subscriptions",
            "subscriptions / timers / schedules",
            [],
            "Добавьте источник событий и обработчик.",
        )
    for name in sorted((methods.keys() & WORK) - active):
        reject(
            methods[name],
            "subscriptions",
            name,
            "missing",
            "Добавьте источник для обработчика.",
            name,
        )
    if single:
        if not any(t.get("seconds") == 0 and t.get("once") is True for t in spec["timers"]):
            reject(
                fields.get("timers", cls),
                "timers",
                "seconds=0, once=True",
                "missing",
                "Добавьте однократный таймер запуска и on_timer.",
            )
        for name, event in (("on_trade", "TRADE_EXECUTED"), ("on_order_update", "ORDER_UPDATED")):
            if name not in active:
                reject(
                    fields.get("subscriptions", cls),
                    "subscriptions",
                    event,
                    "missing",
                    "Подпишитесь на исполнение и статус заявки.",
                    name,
                )


def diagnostic(exc, source, stage):
    data = exc.details
    line = data.get("line")
    handler = data.get("handler")
    if line and not handler:
        try:
            handler = next(
                (
                    n.name
                    for n in ast.walk(ast.parse(source))
                    if isinstance(n, ast.FunctionDef) and n.lineno <= line <= n.end_lineno
                ),
                None,
            )
        except (SyntaxError, ValueError, RecursionError):
            pass
    hint = str(exc)[:400]
    if exc.code == "RUNTIME_ERROR":
        hint = "Проверьте выполнение обработчиков и типы значений state."
    return {
        "stage": data.get("stage", stage),
        "code": exc.code,
        "handler": handler,
        "line": line,
        "column": data.get("column"),
        "field": data.get("field", data.get("rule", "script")),
        "expected": data.get("expected"),
        "actual": data.get("actual"),
        "hint": data.get("hint", hint),
        "detail": hint,
    }
