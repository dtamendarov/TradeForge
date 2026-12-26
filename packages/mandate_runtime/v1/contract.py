"""Static contract only. Never import or execute the submitted module here."""

import ast
import json
import os
from datetime import datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from packages.domain.mandates import Parameter, Problem
from packages.domain.trading import SECONDS

from .execution import policy

HANDLERS = {
    "PRICE_UPDATED": "on_price",
    "CANDLE_OPENED": "on_candle_open",
    "CANDLE_UPDATED": "on_candle_update",
    "CANDLE_CLOSED": "on_candle_close",
    "ORDER_UPDATED": "on_order_update",
    "STOP_ORDER_UPDATED": "on_stop_order_update",
    "TRADE_EXECUTED": "on_trade",
    "POSITION_UPDATED": "on_position_update",
    "BALANCE_UPDATED": "on_balance_update",
}
LIFE = {
    "on_start",
    "on_parameters_changed",
    "on_cancel",
    "on_finish",
    "on_error",
    "on_disconnect",
    "on_reconnect",
}
WORK = set(HANDLERS.values()) | {"on_timer", "on_schedule"}
FIELDS = {"execution", "state", "parameters", "subscriptions", "timers", "schedules"}
LIMIT = int(os.getenv("TF_CODE_BYTES", "262144"))
STATE = int(os.getenv("TF_STATE_BYTES", "262144"))


def require(ok, msg, field="script", node=None):
    if not ok:
        if node is None:
            raise Problem("INVALID_DEFINITION", msg, {field: msg})
        line = node.lineno
        col = getattr(node, "col_offset", 0) + 1
        raise Problem(
            "INVALID_DEFINITION",
            f"{field} · {line}:{col} · {msg}",
            {field: msg, "line": line, "column": col},
        )


def declaration_name(node, fields, source):
    def reject(at, actual, reason, field="script"):
        line = at.lineno
        prefix = source.splitlines()[line - 1].encode()[: at.col_offset]
        column = len(prefix.decode()) + 1
        expected = sorted(FIELDS)
        hint = f"{reason} Допустимые поля класса v1: {', '.join(expected)}."
        raise Problem(
            "INVALID_DEFINITION",
            f"{field} · {line}:{column} · {hint}",
            {
                "stage": "contract",
                "line": line,
                "column": column,
                "field": field,
                "expected": expected,
                "actual": actual,
                "hint": hint,
            },
        )

    if not isinstance(node, ast.Assign):
        kind = type(node).__name__
        reject(
            node,
            kind,
            f"Узел {kind} недопустим в теле класса. Для поля требуется обычное присваивание без аннотации.",
        )
    if len(node.targets) != 1:
        reject(
            node.targets[1],
            len(node.targets),
            f"У присваивания {len(node.targets)} целей. Требуется одна.",
        )
    target = node.targets[0]
    if not isinstance(target, ast.Name):
        kind = type(target).__name__
        reject(target, kind, f"Цель присваивания имеет тип {kind}. Требуется одно имя поля.")
    name = target.id
    if name not in FIELDS:
        reject(target, name, f"Неизвестное поле класса «{name}».", name)
    if name in fields:
        reject(target, name, f"Поле «{name}» объявлено повторно. Оставьте одну декларацию.", name)
    return name


def parse(source):
    require(len(source.encode()) <= LIMIT, "Уменьшите размер файла")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise Problem(
            "INVALID_DEFINITION",
            f"Исправьте синтаксис · {exc.lineno}:{exc.offset}",
            {"line": exc.lineno, "column": exc.offset},
        ) from exc
    except (ValueError, RecursionError) as exc:
        raise Problem("INVALID_DEFINITION", "Упростите текст класса") from exc
    cls = None
    for n in ast.walk(tree):
        if isinstance(n, ast.Dict):
            keys = [k.value if isinstance(k, ast.Constant) else None for k in n.keys]
            require(
                all(isinstance(k, str) for k in keys) and len(keys) == len(set(keys)),
                "Используйте уникальные строковые ключи",
                node=n,
            )
        if isinstance(n, ast.Attribute):
            require(not n.attr.startswith("_"), "Закрытый атрибут", node=n)
        if isinstance(n, ast.Name):
            require(not n.id.startswith("__"), "Закрытое имя", node=n)
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            allowed = {"math", "datetime", "decimal"}
            ok = (
                all(a.name in allowed for a in n.names)
                if isinstance(n, ast.Import)
                else not n.level
                and (
                    n.module in allowed
                    or n.module == "tradeforge"
                    and all(a.name == "Mandate" for a in n.names)
                )
                and all(not a.name.startswith("_") and a.name != "*" for a in n.names)
            )
            require(
                ok, "Разрешены decimal, datetime, math и from tradeforge import Mandate", node=n
            )
        require(
            not isinstance(
                n, (ast.AsyncFunctionDef, ast.Yield, ast.YieldFrom, ast.Global, ast.Nonlocal)
            ),
            "Нужен синхронный обработчик",
            node=n,
        )
    for n in tree.body:
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            continue
        require(
            cls is None
            and isinstance(n, ast.ClassDef)
            and not n.decorator_list
            and not n.keywords
            and len(n.bases) == 1
            and isinstance(n.bases[0], ast.Name)
            and n.bases[0].id == "Mandate",
            "Оставьте один класс-наследник Mandate без декораторов",
            node=n,
        )
        cls = n
    require(cls, "Добавьте класс Mandate")
    fields = {}
    methods = set()
    for n in cls.body:
        if isinstance(n, ast.FunctionDef):
            a = n.args
            require(
                not n.decorator_list and n.name not in methods and not n.name.startswith("__"),
                "Уберите повтор, специальный метод или декоратор",
                node=n,
            )
            if n.name.startswith("on_"):
                require(
                    n.name in LIFE | WORK
                    and len(a.args) == (2 if n.name == "on_start" else 3)
                    and not (a.vararg or a.kwarg or a.kwonlyargs or a.defaults or a.posonlyargs),
                    "Используйте on_start(self, context) или стандартный обработчик (self, context, event)",
                    node=n,
                )
            methods.add(n.name)
        else:
            name = declaration_name(n, fields, source)
            try:
                fields[name] = ast.literal_eval(n.value)
            except (TypeError, ValueError, RecursionError) as exc:
                raise Problem("INVALID_DEFINITION", f"Нужен литерал · строка {n.lineno}") from exc
            require(
                isinstance(
                    fields[name], dict if name in {"parameters", "state", "execution"} else list
                ),
                "Неверный тип декларации",
                name,
                n,
            )
    require({"parameters", "state"} <= fields.keys(), "Объявите parameters и state")
    if "execution" in fields:
        fields["execution"] = policy(fields["execution"])
    for k in FIELDS - {"execution"}:
        fields.setdefault(k, [])
    fields.update(name=cls.name, methods=sorted(methods))
    fields["hash"] = sha256(
        ("v1\0" + source + json.dumps(fields, sort_keys=True, allow_nan=False)).encode()
    ).hexdigest()
    return fields


def parameter(key, d):
    require(key.isidentifier() and isinstance(d, dict), "Задайте схему поля", key)
    row = {k: v for k, v in d.items() if k not in {"items", "nullable", "dependent", "max_length"}}
    if row.get("type") == "list" and isinstance(row.get("default"), list):
        row["default"] = json.dumps(row["default"])
    p = Parameter(key=key, **({"name": key} | row))
    require(not p.schema_error(), p.schema_error(), key)
    return p


def check(k, d, value):
    if value is None and d.get("nullable"):
        return
    p = parameter(k, d)
    if p.type == "list":
        if isinstance(value, str):
            value = json.loads(value)
        require(
            type(value) is list
            and len(value) <= d["max_length"] <= 1024
            and d["items"]["type"] != "list",
            "Проверьте размер и тип коллекции",
            k,
        )
        for item in value:
            check(k, d["items"], item)
        return
    require(not p.check(value), p.check(value), k)
    if p.type == "datetime":
        require(datetime.fromisoformat(value).utcoffset() == timedelta(), "Укажите время UTC", k)
    if p.type == "interval":
        require(value in SECONDS, "Выберите доступный интервал", k)


def validate_state(spec, state):
    require(
        type(state) is dict
        and state.keys() == spec["state"].keys()
        and len(json.dumps(state, ensure_ascii=False).encode()) <= STATE,
        "Проверьте состав и размер состояния",
    )
    for k, d in spec["state"].items():
        check(k, d, state[k])
    return state


def definition(body):
    try:
        spec = parse(body.script)
        params = [parameter(k, d) for k, d in spec["parameters"].items()]
        require(body.template_id is None, "Выберите один исполнитель")
        validate_state(spec, {k: d["default"] for k, d in spec["state"].items()})
        return body.model_copy(
            update={
                "parameter_schema": params,
                "state_schema": {},
                "subscription_schema": list(
                    dict.fromkeys(x["event"] for x in spec["subscriptions"])
                ),
            }
        )
    except Problem:
        raise
    except Exception as exc:
        raise Problem(
            "INVALID_DEFINITION", "Проверьте типы, имена и начальные значения схемы"
        ) from exc


def resolve(m, params, caps):
    spec = parse(m.script)
    for k, v in params.items():
        check(k, spec["parameters"][k], v)
    methods = set(spec["methods"])
    names = set()
    events = set()
    for group in ("subscriptions", "timers", "schedules"):
        for d in spec[group]:
            for k, v in d.items():
                if isinstance(v, str) and v.startswith("$"):
                    d[k] = params[v[1:]]
            if group == "subscriptions":
                event = d["event"]
                require(
                    event in HANDLERS
                    and event in caps.subscriptions
                    and HANDLERS[event] in methods,
                    "Проверьте событие и обработчик",
                    event,
                )
                require(
                    d.get("interval", "1m") in caps.stream_intervals, "Интервал недоступен", event
                )
                require(
                    d.get("instrument", m.instrument_id) == m.instrument_id
                    or event.startswith(("PRICE_", "CANDLE_")),
                    "Внешний инструмент доступен только для чтения",
                )
                key = (event, d.get("instrument", m.instrument_id), d.get("interval", "1m"))
                require(key not in events, "Повтор подписки")
                events.add(key)
            else:
                name = d["name"]
                require(
                    type(name) is str
                    and name
                    and name not in names
                    and "on_" + group[:-1] in methods,
                    "Проверьте имя и обработчик",
                    group,
                )
                names.add(name)
                if group == "timers":
                    require(
                        type(d["seconds"]) is int
                        and (
                            d["seconds"] >= int(os.getenv("TF_MIN_TIMER", "1"))
                            or d.get("once") is True
                            and d["seconds"] == 0
                        ),
                        "Проверьте период",
                        name,
                    )
                else:
                    ZoneInfo(d["zone"])
                    require(
                        time.fromisoformat(d["time"]).tzinfo is None
                        and all(x in range(7) for x in d.get("days", [])),
                        "Проверьте время и дни",
                        name,
                    )
    require(names or events, "Добавьте источник событий")
    return spec
