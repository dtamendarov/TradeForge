"""Static, offline diagnostics shared by the draft and execution boundaries."""

import ast
from difflib import get_close_matches
from inspect import Parameter

from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.contract import HANDLERS, LIFE, WORK, check, parameter, parse
from packages.mandate_runtime.v1.sdk_registry import MANDATE_SDK_METHODS, public_signature

GROUPS = {
    "subscriptions": {"event", "instrument", "interval", "depth", "complete"},
    "timers": {"name", "seconds", "once"},
    "schedules": {"name", "zone", "time", "days"},
}
ENUMS = {
    "side": {"BUY", "SELL"},
    "order_type": {"LIMIT", "MARKET"},
    "stop_type": {"STOP_LIMIT", "STOP_LOSS"},
    "expiration": {"GTC", "GTD"},
}
MAPPINGS = {"instrument", "account", "clock", "parameters", "state", "scheduler", "market"}


class Calls(ast.NodeVisitor):
    def __init__(self, report, spec):
        self.report = report
        self.spec = spec
        self.finish = False
        self.calls = {}
        self.edges = {}

    def method(self, node):
        self.name = node.name
        self.calls[node.name] = []
        self.edges[node.name] = set()
        args = node.args.args
        self.alias = {args[0].arg: "self"} if args else {}
        if len(args) > 1:
            self.alias[args[1].arg] = "ctx"
        self.guarded = False
        for stmt in node.body:
            self.visit(stmt)

    def path(self, n):
        if isinstance(n, ast.Name):
            return self.alias.get(n.id, "")
        if isinstance(n, ast.Attribute):
            return self.path(n.value) + "." + n.attr
        return ""

    def visit_Assign(self, n):
        self.visit(n.value)
        path = self.path(n.value)
        for t in n.targets:
            self.visit(t)
            if isinstance(t, ast.Name):
                self.alias[t.id] = path

    def visit_If(self, n):
        if any(self.path(x) == "ctx.state" for x in ast.walk(n.test)):
            self.guarded = True
        self.generic_visit(n)

    def visit_Subscript(self, n):
        if self.path(n.value) == "ctx.mandate":
            self.report(
                "C7",
                n,
                "mandate не поддерживает индексацию.",
                "Обращайтесь к атрибуту через точку.",
            )
        self.generic_visit(n)

    def visit_Attribute(self, n):
        obj = self.path(n.value)
        if (
            obj.startswith("ctx.")
            and obj[4:] in MAPPINGS
            and n.attr
            not in {
                "get",
                "items",
                "values",
                "keys",
                "copy",
                "update",
                "setdefault",
                "pop",
                "clear",
                "popitem",
            }
        ):
            self.report(
                "C7", n, "Поле контекста является отображением.", f'Используйте ключ ["{n.attr}"].'
            )
        self.generic_visit(n)

    def visit_Call(self, n):
        path = self.path(n.func)
        if path == "ctx.mandate.finish":
            self.finish = True
        if path.startswith("self."):
            self.edges[self.name].add(path[5:])
        if path.startswith("ctx.sdk."):
            self.calls[self.name].append(n)
            self.sdk(n, path[8:])
        self.generic_visit(n)

    def sdk(self, n, name):
        add = self.report
        if name not in MANDATE_SDK_METHODS:
            add("S1", n, f"Недоступный метод SDK {name}.", "См. sdk_for_mandate.")
            return
        fields = public_signature(name).parameters
        if n.args:
            add("S2", n, "Позиционные аргументы SDK запрещены.", "Укажите имена аргументов.")
        args = {}
        unknown_keyword = False
        for kw in n.keywords:
            key = kw.arg
            if key == "client_id":
                add("S3", kw, "Платформа назначает client_id.", "Удалите client_id.")
            elif key in args:
                add("S2", kw, f"Повтор аргумента {key}.", "Передайте его один раз.")
            elif key not in fields:
                unknown_keyword = True
                close = get_close_matches(key or "", fields, n=1, cutoff=0.45)
                hint = (
                    f"Используйте {close[0]}."
                    if close
                    else "Используйте именованные аргументы из справочника."
                )
                add("S2", kw, f"У {name} нет аргумента {key or '**'}.", hint)
            args[key] = kw.value
            if key in ENUMS and isinstance(kw.value, ast.Constant):
                allowed = {"SELL"} if name == "place_stop_order" and key == "side" else ENUMS[key]
                if kw.value.value not in allowed:
                    add("S5", kw, f"Недопустимый {key}.", "Выберите " + ", ".join(sorted(allowed)))
                if key == "stop_type" and kw.value.value == "STOP_LIMIT":
                    add(
                        "W4",
                        kw,
                        "STOP_LIMIT не проверен в Sandbox.",
                        "Проверьте поддержку перед запуском.",
                    )
        required = {k for k, p in fields.items() if p.default is Parameter.empty}
        if name == "place_order":
            if not self.spec.get("execution"):
                required.add("lots")
            # Avoid suggesting a limit price while the order type itself may be misspelled.
            kind = args.get("order_type", None if unknown_keyword else ast.Constant("LIMIT"))
            if isinstance(kind, ast.Constant):
                if kind.value == "LIMIT":
                    required.add("limit_price")
                if kind.value == "MARKET" and "limit_price" in args:
                    add("S4", n, "Рыночная заявка без цены.", "Удалите limit_price.")
        for key in sorted(required):
            if key not in args or isinstance(args[key], ast.Constant) and args[key].value is None:
                add("S4", n, f"Для {name} нужен {key}.", f"Передайте {key} по имени.")
        if (
            name in {"place_order", "place_stop_order"}
            and self.name
            in {"on_price", "on_timer", "on_candle_open", "on_candle_update", "on_candle_close"}
            and not self.guarded
        ):
            add("W2", n, "Возможна повторная заявка.", "Проверьте состояние до отправки.")

    def service_calls(self):
        pending = set(self.calls) & LIFE
        visited = set()
        while pending:
            key = pending.pop()
            visited.add(key)
            for n in self.calls[key]:
                self.report(
                    "S6",
                    n,
                    "SDK недоступен в служебном вызове.",
                    "Перенесите вызов в рабочий обработчик.",
                )
            pending.update((self.edges[key] & self.calls.keys()) - visited)


def declarations(cls, spec, add):
    fields = {n.targets[0].id: n for n in cls.body if isinstance(n, ast.Assign)}
    for group in ("state", "parameters"):
        for (k, d), node in zip(spec[group].items(), fields[group].value.values, strict=True):
            try:
                parameter(k, d)
                if "nullable" in d and type(d["nullable"]) is not bool:
                    raise ValueError
                if group == "state":
                    check(k, d, d["default"])
            except (Problem, KeyError, ValueError, TypeError, AttributeError):
                add(
                    "C5",
                    node,
                    f"Неверная схема {group}.{k}.",
                    "Проверьте type, default и nullable для None.",
                )
    methods = set(spec["methods"])
    expected = set()
    for group, keys in GROUPS.items():
        for i, d in enumerate(spec[group]):
            node = fields[group].value.elts[i]
            valid = isinstance(d, dict) and set(d) <= keys
            if valid and group == "subscriptions":
                event = d.get("event")
                handler = HANDLERS.get(event) if isinstance(event, str) else None
                valid = bool(handler)
            elif valid:
                handler = "on_" + group[:-1]
                valid = isinstance(d.get("name"), str) and bool(d["name"])
                if group == "timers":
                    sec = d.get("seconds")
                    valid = (
                        valid
                        and type(d.get("once", False)) is bool
                        and (
                            type(sec) is int
                            and (sec > 0 or sec == 0 and d.get("once") is True)
                            or isinstance(sec, str)
                            and sec.startswith("$")
                            and sec[1:] in spec["parameters"]
                        )
                    )
                else:
                    valid = valid and {"zone", "time"} <= d.keys()
            if not valid:
                add(
                    "C6",
                    node,
                    f"Некорректная запись {group}.",
                    "Проверьте ключи, событие и период. Нулевой таймер требует once=True.",
                )
            else:
                expected.add(handler)
                if handler not in methods:
                    add(
                        "W1",
                        node,
                        f"Отсутствует {handler}.",
                        "Добавьте обработчик или уберите источник.",
                        level="error",
                    )
    for n in cls.body:
        if isinstance(n, ast.FunctionDef) and n.name in WORK - expected:
            add(
                "W1", n, f"Нет источника для {n.name}.", "Добавьте подписку, таймер или расписание."
            )
    if not any(spec[k] for k in GROUPS):
        add("C6", cls, "Нет источника событий.", "Добавьте подписку, таймер или расписание.")


def inspect_source(source, add):
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        add("C1", exc, "Синтаксическая ошибка.", "Исправьте синтаксис Python.")
        return
    cls = next((x for x in tree.body if isinstance(x, ast.ClassDef)), None)
    for n in ast.walk(tree):
        if (
            isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
            and n.decorator_list
        ):
            add("C3", n.decorator_list[0], "Декораторы запрещены.", "Уберите декоратор.")
            return
    if cls:
        for field in cls.body:
            if isinstance(field, ast.Assign) and len(field.targets) == 1:
                key = getattr(field.targets[0], "id", "")
                if key in GROUPS and not isinstance(field.value, ast.List):
                    add("C6", field, f"Для {key} требуется список.", "Используйте список словарей.")
                    return
    try:
        spec = parse(source)
    except Problem as exc:
        line = exc.details.get("line")
        node = next((x for x in ast.walk(tree) if getattr(x, "lineno", 0) == line), cls)
        rule = "C2"
        if (
            isinstance(node, ast.AsyncFunctionDef)
            or getattr(node, "decorator_list", [])
            or any(not isinstance(x, (ast.ClassDef, ast.Import, ast.ImportFrom)) for x in tree.body)
        ):
            rule = "C3"
        elif isinstance(node, ast.FunctionDef):
            rule = "C4"
        elif "parameters и state" in str(exc) or isinstance(node, ast.Assign):
            rule = (
                "C6"
                if any(k in str(exc) for k in GROUPS)
                or isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") in GROUPS
                else "C5"
            )
        add(rule, node, str(exc), "Сверьте объявление с контрактом Mandate v1.")
        return
    declarations(cls, spec, add)
    visitor = Calls(add, spec)
    for n in cls.body:
        if isinstance(n, ast.FunctionDef):
            visitor.method(n)
    visitor.service_calls()
    if not visitor.finish:
        add("W3", cls, "Нет вызова завершения.", "Проверьте условие вызова c.mandate.finish().")


def check_code(source):
    items = []

    def add(rule, node, message, hint, level=None):
        items.append(
            {
                "level": level or ("warning" if rule.startswith("W") else "error"),
                "rule": rule,
                "line": getattr(node, "lineno", None) or 1,
                "message": message,
                "hint": hint,
            }
        )

    try:
        inspect_source(source, add)
    except (ValueError, TypeError, RecursionError, OverflowError, UnicodeError):
        add("C1", None, "Не удалось разобрать код.", "Упростите структуру класса.")
    errors = sum(i["level"] == "error" for i in items)
    return {"ok": not errors, "errors": errors, "warnings": len(items) - errors, "items": items}


def require_valid(source):
    result = check_code(source)
    if not result["ok"]:
        first = next(i for i in result["items"] if i["level"] == "error")
        raise Problem("INVALID_DEFINITION", first["message"], {"check": result})
