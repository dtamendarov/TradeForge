"""Server-owned constraints, independent of model output."""

import re
from decimal import Decimal

from packages.domain import SDKError
from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.execution import evaluate, policy

GUIDE = """Все доступные сессии по умолчанию. Не спрашивай сессию, суточную частоту, волатильность, общий лимит для повторного шага или согласие на маржу. Если число можно задать параметром, оставь его для заполнения в Студии. Шаг не уменьшай. Для явно заданного количества без единицы используй лоты. Остатки счёта не являются будущим объёмом продажи.
Для простого исполнения верни в parameters.execution объекта PLAN условия: side BUY/SELL, order_type MARKET либо LIMIT с limit_price строкой, одно из lots (целое), maximum=true, step (целые рубли за повторную покупку LIMIT), при продаже всего вместо lots scope account либо mandate. conditional=true для ожидания в Engine. own_only=true для собственных средств. Для разового действия repeats=1. Для повторений repeats только при заданном числе. Для зависимой продажи купленного по рынку опиши BUY со scope mandate либо явно подтверждённым account, выбери interval_seconds 5..3600 с учётом срочности и задержки, обоснуй в rationale. При несовместимых условиях задай вопрос. Не обещай нативные цепочки и отложенную защиту.
Для согласованного PLAN с execution объяви тот же execution литералом класса, не включай его в схему parameters. Для сигнала вызови context.sdk.place_order с согласованными side, order_type и limit_price, БЕЗ lots. Объём вычисляет движок. Зависимую продажу выполняет движок. В этом режиме замены, стопы и другие заявки запрещены. Не смешивай его с произвольным кодом защиты. Запрещены пробные заявки."""


def mandate_scope(text, *, reply=False):
    text = text.lower().replace("ё", "е")
    # "Свои" alone can also mean funding. Only resolve it as an answer to a scope question.
    if reply and re.search(r"\bтолько свои\b(?!\s+(?:деньги|средства|средств))", text):
        return True
    return bool(
        re.search(
            r"этим поручен|купит это поручен|только куплен|только поручен|только покупки поручен",
            text,
        )
    )


UNIT = r"(?:акци(?:я|и|ю|й|ях|ями|ям)|лот(?:а|ов|ы|ами|ах|ам)?)"
VOLUME_FIELDS = {"quantity", "quantity_unit"}


def quantity(text, answers, lot):
    """Check quantity per turn. Never concatenate a price and a later unit."""
    numbers = {
        "двух": "2",
        "трех": "3",
        "трёх": "3",
        "четырех": "4",
        "пяти": "5",
        "одного": "1",
        "один": "1",
        "одна": "1",
        "одну": "1",
        "два": "2",
        "две": "2",
        "три": "3",
        "четыре": "4",
        "пять": "5",
        "шесть": "6",
        "семь": "7",
        "восемь": "8",
        "девять": "9",
        "десять": "10",
    }

    count = unit = None
    for i, turn in enumerate([{"text": text}, *answers]):
        phrase = re.sub(
            r"\b[а-яё]+\b", lambda m: numbers.get(m[0], m[0]), turn["text"].lower()
        ).strip(" .!?")
        asked = set(turn.get("questions", {}).get("missing_fields", []))
        volume_reply = bool(asked & VOLUME_FIELDS) or (i and not asked)
        correction = re.match(
            r"^(?:исправь|замени|вместо этого|нет,?|точнее|поправка)\s*[: ,]*(?:(?:объем|объём|количество)\s+)?(?:на\s+)?",
            phrase,
        )
        if correction:
            phrase = phrase[correction.end() :]
        if re.search(
            rf"(?:\bминус\b|[-−–—﹣－])\s*\d+(?:[.,]\d+)?\s*{UNIT}\b|\b(?:купи|продай)\s+(?:минус\s+|[-−–—]\s*)\d",
            phrase,
        ) or (volume_reply and re.match(r"^(?:минус\b|[-−–—])", phrase)):
            raise Problem(
                "INVALID_LOT_SIZE", "Отрицательный объём недопустим. Уточните количество."
            )
        if re.search(
            rf"\d+[.,]\d+\s*{UNIT}\b|\b(?:купи|продай)\s+\d+[.,]\d+(?!\d|\s*(?:%|руб|₽))", phrase
        ):
            raise Problem("INVALID_LOT_SIZE", "Уточните целое количество.")
        if re.search(rf"\d+\s+\d+\s*{UNIT}\b", phrase):
            raise Problem("INVALID_LOT_SIZE", "Укажите количество одним целым числом.")
        matches = re.findall(rf"(?<![\w.,])(\d+)\s*({UNIT})\b", phrase)
        if not matches:
            bare = re.search(
                r"\b(?:купи(?:ть)?|продай|продать|покупк[уа]|продаж[уа])\s+(\d+)(?![\w.,]|\s*(?:%|₽|руб|раз|сек|мин|час|\d))",
                phrase,
            )
            if bare:
                matches = [(bare[1], "")]
            elif volume_reply and re.fullmatch(
                r"\d+\s+(?:по рынку|рыночн\w*|лимитн\w*|по \d+(?:[.,]\d+)?)", phrase
            ):
                matches = [(phrase.split()[0], "")]
            elif (
                volume_reply
                and (reply := re.fullmatch(r"(\d+)?\s*(?:в\s+)?(" + UNIT + r")?", phrase))
                and any(reply.groups())
            ):
                matches = [reply.groups()]
            elif volume_reply and re.fullmatch(r"\d+[.,]\d+", phrase):
                raise Problem("INVALID_LOT_SIZE", "Укажите целое количество.")
        for raw, label in matches:
            new_count = int(raw) if raw else None
            new_unit = ("shares" if label.startswith("акци") else "lots") if label else None
            if not correction and (
                (new_count is not None and count not in (None, new_count))
                or (new_unit and unit not in (None, new_unit))
            ):
                raise Problem(
                    "VOLUME_CONFLICT",
                    f"Противоречивые данные об объёме. Размер лота — {lot} шт. Явно исправьте количество и единицу.",
                )
            if new_count is not None:
                count = new_count
            if new_unit:
                unit = new_unit
            correction = None
    if count == 0:
        raise Problem("INVALID_LOT_SIZE", "Объём должен быть положительным.")
    if count is not None and unit == "shares" and (not lot or count % lot):
        raise Problem(
            "INVALID_LOT_SIZE",
            f"Указано {count} шт. Размер лота — {lot} шт. Объём не кратен лоту. Округление запрещено.",
        )
    return count, unit or "lots"


def constraints(text, answers, position, lot=1, *, include_unit=False):
    """Independent vetoes only. Never pass extracted fields back as model inputs."""
    text = text.lower().replace("ё", "е")
    if re.search(r"только (?:в |во )?(?:основн|дневн)|исключительно в основн", text):
        raise Problem(
            "UNSUPPORTED_CAPABILITY", "Нельзя гарантировать исполнение только в основную сессию."
        )
    out = {}
    combined = " ".join([text, *(x["text"].lower().replace("ё", "е") for x in answers)])
    count, unit = quantity(text, answers, lot)
    sides = set()
    if re.search(r"\b(?:покуп|купи|куплю|приобрет|приобрест|докуп|наращ)", combined):
        sides.add("BUY")
    if re.search(r"\b(?:прод|реализ|закр[оы].*позиц)", combined):
        sides.add("SELL")
    trigger_text = re.sub(r"\b(?:при|после) (?:старте|старта|запуске|запуска)\b", "", combined)
    conditional = bool(
        re.search(
            r"\b(?:если|при|когда|после|пересеч\w*|достиг\w*|выше|ниже|пробо\w*|упадет|поднимется|как только)\b|[<>]",
            trigger_text,
        )
    )
    if len(sides) == 1 and (
        count is not None or (not re.search(r"кажд|повтор|докуп|стоп|рост|затем|потом", combined))
    ):
        out["side"] = next(iter(sides))
        if count is not None:
            out["lots"] = count // lot if unit == "shares" else count
            if include_unit:
                out["shares"] = count if unit == "shares" else None
        if re.search(r"по рынку|рыночн", combined):
            out["order_type"] = "MARKET"
        elif "лимитн" in combined:
            out["order_type"] = "LIMIT"
    if conditional and len(sides) == 1:
        out["conditional"] = True
    if len(sides) > 1 and not re.search(r"затем|потом|после|защит|стоп", combined):
        raise Problem("INVALID_PARAMETERS", "Уточните сторону заявки.")
    prices = [
        value
        for part in [text, *(x["text"].lower() for x in answers)]
        for value in re.findall(
            r"(?:\bпо(?: цене)?|лимит(?:ная цена|ной цене|у|ом)?|цен[аеу])\s*[:=]?\s*"
            r"(\d+(?:[.,]\d+)?)(?!\d|[.,]\d|\s*(?:%|акци|лот))",
            part,
        )
    ]
    if prices and ("лимитн" in combined or not re.search(r"при |если |пересеч|триггер", combined)):
        if len(set(prices)) != 1 or out.get("order_type") == "MARKET":
            raise Problem("INVALID_PARAMETERS", "Неоднозначная цена заявки.")
        out.update(order_type="LIMIT", limit_price=prices[0].replace(",", "."))
    if re.fullmatch(r"(?:купи|продай)[.!]?", text.strip()):
        if not answers:
            return "quantity"
        answer = answers[-1]["text"].lower().strip()
        side = "BUY" if text.startswith("купи") else "SELL"
        if re.fullmatch(r"(?:на )?максимум|весь доступный лимит", answer):
            out.update(side=side, maximum=True)
        elif count is None:
            return "quantity"
    if "только на свои" in text or "без марж" in text:
        out["own_only"] = True
    if "на максимум" in text or "купи максимум" in text:
        out.update(side="BUY", maximum=True)
    if m := re.search(r"при каждом.*?докупай на ([\d\s]+)(?:₽|руб)", text):
        out.update(side="BUY", step=int("".join(m[1].split())), conditional=True)
    if re.search(r"продай все|закрой позици|продай (?:все )?купленн", text):
        reply = " ".join(
            x["text"]
            for x in answers
            if "position_scope" in x["questions"].get("missing_fields", [])
        )
        scope = (text + " " + reply.lower()).replace("ё", "е")
        if mandate_scope(text) or mandate_scope(reply, reply=True):
            out["scope"] = "mandate"
        elif re.search(r"на счете|весь счет|со счета|всего счета|закрой позици", scope):
            out["scope"] = "account"
        elif (position() if callable(position) else position) != 0:
            return None
        else:
            out["scope"] = "mandate"
    if m := re.search(r"(?:не более |максимум |до )(\d+) раз", text):
        out["repeats"] = int(m[1])
    # A protective exit is an event in a multi-leg script. A SELL execution
    # would forbid its entries, and a fill-triggered chain would sell too early.
    if (
        out.get("scope") == "mandate"
        and re.search(r"\b(?:докупай|докупи|покупай|купи|наращивай)\b", text)
        and re.search(r"\b(?:стоп|защит)", text)
        and not re.search(r"\b(?:затем|потом|после)\b.*?прод", text)
    ):
        out["exit_scope"] = out.pop("scope")
    elif "scope" in out:
        out["side"] = "SELL"
    if re.search(r"(?:купи|покуп|докуп).*?(?:затем|потом|после).*?прод", text):
        out.update(side="BUY")
        out.setdefault("scope", "mandate")
        if count is not None:
            out["lots"] = count // lot if unit == "shares" else count
        if re.search(r"стоп|защит", text):
            raise Problem(
                "UNSUPPORTED_CAPABILITY",
                "Объединение исполнений не гарантирует немедленную защиту.",
            )
        if t := re.search(r"(\d+)\s*(сек|мин|час|с\b)", text):
            seconds = int(t[1]) * {"мин": 60, "час": 3600}.get(t[2], 1)
            if not 5 <= seconds <= 3600:
                raise Problem("INVALID_PARAMETERS", "Уточните интервал от 5 до 3600 секунд.")
            out["interval_seconds"] = seconds
    if (
        out.get("side")
        and not out.get("step")
        and not re.search(r"кажд|повтор|докупай|регуляр", text)
    ):
        out.setdefault("repeats", 1)
    return out


def plan(access, raw):
    with access.scope() as (e, _, _), e.db.lock:
        session = e.sdk.planning(access.account, access.iid)
        try:
            if raw is not None:
                return evaluate(session, raw)
            return session.get_position().total_units
        except SDKError as exc:
            raise Problem("INVALID_PARAMETERS", str(exc)) from exc


def matches(proposed, required):
    for key, value in required.items():
        if key == "limit_price":
            if not proposed.get(key) or Decimal(proposed[key]) != Decimal(value):
                return False
        elif proposed.get(key) != value:
            return False
    return True


def check_plan(raw, required, *, position_scope=""):
    if not isinstance(required, dict):
        raise Problem("INVALID_PARAMETERS", "Не подтверждены объём или область продажи.")
    if required.get("exit_scope") == "mandate":
        if (
            raw is not None
            or not mandate_scope(position_scope, reply=True)
            or set(required) - {"exit_scope", "own_only"}
        ):
            raise Problem(
                "INVALID_PARAMETERS", "Проверьте ограничения входа и область защитной продажи."
            )
        return None
    if not raw and not required:
        return None
    if not raw:
        raise Problem("INVALID_PARAMETERS", "Не указаны проверяемые условия исполнения.")
    p = policy(raw)
    if p["order_type"] == "LIMIT" and p.get("lots") and not required.get("limit_price"):
        raise Problem("INVALID_PARAMETERS", "Лимитная цена не подтверждена.")
    if not matches(p, required):
        raise Problem("INVALID_PARAMETERS", "План меняет условия поручения.")
    return p


def verify_order(order, required, instrument, capabilities):
    """Compare model output against user constraints and the adapter, never synthesize an order."""
    if not isinstance(required, dict):
        raise Problem("INVALID_PARAMETERS", "Не подтверждены объём или область продажи.")
    if order is None:
        if required:
            raise Problem("INVALID_PARAMETERS", "Нет согласованного плана или условий заявки.")
        return
    proposed = {**order.model_dump(), "repeats": 1}
    if order.lots is not None and (type(order.lots) is not int or not 0 < order.lots < 2**63):
        raise Problem("INVALID_PARAMETERS", "Нужно положительное целое количество лотов.")
    if order.limit_price is not None:
        step = Decimal(str(instrument.get("price_step") or "0"))
        if order.order_type != "LIMIT" or not required.get("limit_price"):
            raise Problem("INVALID_PARAMETERS", "Лимитная цена не подтверждена.")
        if not isinstance(order.limit_price, str) or not re.fullmatch(
            r"[0-9]{1,14}(?:[.][0-9]{1,9})?", order.limit_price
        ):
            raise Problem("INVALID_PARAMETERS", "Цена должна быть десятичной строкой.")
        if step <= 0 or Decimal(order.limit_price) <= 0 or Decimal(order.limit_price) % step:
            raise Problem("INVALID_PARAMETERS", "Проверьте шаг лимитной цены.")
    if (
        not required.get("side")
        or bool(required.get("lots")) != (order.lots is not None)
        or not matches(proposed, required)
    ):
        raise Problem("INVALID_PARAMETERS", "Заявка не соответствует инструкции.")
    if (
        order.side not in capabilities.get("sides", [])
        or order.order_type not in capabilities.get("order_types", [])
        or not instrument.get("can_" + order.side.lower())
        or not instrument.get(order.order_type.lower() + "_available")
    ):
        raise Problem("MARKET_UNAVAILABLE", "Инструмент или тип заявки недоступен.")


def bind_order(candidate, required, instrument, capabilities):
    """Validate the model's declaration and convert explicitly supplied shares exactly once."""
    order = candidate.order
    if not order:
        if candidate.shares is not None:
            raise Problem("INVALID_PARAMETERS", "Укажите направление и тип заявки.")
        verify_order(None, required, instrument, capabilities)
        return
    if not isinstance(required, dict):
        raise Problem("INVALID_PARAMETERS", "Не подтверждена область продажи.")
    if "shares" in required:
        required = required.copy()
        expected = required.pop("shares")
        if candidate.shares != expected:
            raise Problem(
                "INVALID_PARAMETERS",
                "Сохраните исходное количество и единицу. Для акций укажите result.shares, для лотов — result.parameters.lots.",
            )
    values = candidate.parameters
    if candidate.shares is not None:
        lots, remainder = divmod(candidate.shares, instrument["lot_size"])
        if remainder:
            raise Problem("INVALID_LOT_SIZE", "Количество акций не кратно лоту.")
        if "lots" in values and values["lots"] != lots:
            raise Problem("INVALID_PARAMETERS", "Количество акций и лотов не совпадает.")
        values["lots"] = lots
    if any(key in values and values[key] is None for key in ("lots", "limit_price")):
        raise Problem("INVALID_PARAMETERS", "Пропустите отсутствующие значения вместо null.")
    for key in ("lots", "limit_price"):
        if getattr(order, key) is not None and getattr(order, key) != values.get(key):
            raise Problem("INVALID_PARAMETERS", "Укажите значения только в result.parameters.")
    order = order.model_copy(update={k: values.get(k) for k in ("lots", "limit_price")})
    candidate.order = order
    verify_order(order, required, instrument, capabilities)


def check_fields(body, order, reads):
    """Match required inputs against the compiler's symbol reads."""
    fields = {p.key: p for p in body.parameter_schema}
    required = {p.key: p.type for p in fields.values() if p.required}
    if order:
        if any(p.default is not None for p in fields.values()):
            raise Problem("INVALID_DEFINITION", "Не задавайте default в схеме разовой заявки.")
        required["lots"] = "integer"
        if order.order_type == "LIMIT":
            required["limit_price"] = "decimal"
        elif "limit_price" in fields:
            raise Problem("INVALID_DEFINITION", "Рыночной заявке не нужна лимитная цена.")
    for key, kind in required.items():
        field = fields.get(key)
        if (
            not field
            or not field.required
            or field.default is not None
            or field.type != kind
            or key not in reads
        ):
            raise Problem(
                "INVALID_DEFINITION",
                f"Объявите обязательное поле {key} ({kind}) без default и прочтите context.parameters['{key}'].",
            )
