"""Server-owned constraints, independent of model output."""

import re

from packages.domain import SDKError
from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.execution import evaluate, policy

SCOPE_PROMPT = "Продать все акции этой бумаги на счёте или только те, которые купит это поручение?"

GUIDE = """Все доступные сессии по умолчанию. Не спрашивай сессию, суточную частоту, волатильность, общий лимит для повторного шага или согласие на маржу. Без объёма уточни количество. Шаг не уменьшай. Для явно заданного количества без единицы используй лоты. Остатки счёта не являются будущим объёмом продажи.
Для простого исполнения верни в parameters.execution объекта PLAN условия: side BUY/SELL, order_type MARKET либо LIMIT с limit_price строкой, одно из lots (целое), maximum=true, step (целые рубли за повторную покупку LIMIT), при продаже всего вместо lots scope account либо mandate. conditional=true для ожидания в Engine. own_only=true для собственных средств. repeats только при заданном числе. Для зависимой продажи купленного по рынку опиши BUY со scope mandate либо явно подтверждённым account, выбери interval_seconds 5..3600 с учётом срочности и задержки, обоснуй в rationale. При несовместимых условиях задай вопрос. Не обещай нативные цепочки и отложенную защиту.
При direct_execution используй его дословно. В коде объяви согласованный execution литералом класса, не включай его в схему parameters. Для сигнала вызови context.sdk.place_order с согласованными side, order_type и limit_price, БЕЗ lots. Объём вычисляет движок. Зависимую продажу выполняет движок. В этом режиме замены, стопы и другие заявки запрещены. Не смешивай его с произвольным кодом защиты. Запрещены пробные заявки."""


def constraints(text, answers, position, lot=1):
    text = text.lower().replace("ё", "е")
    if re.search(r"только (?:в |во )?(?:основн|дневн)|исключительно в основн", text):
        raise Problem(
            "UNSUPPORTED_CAPABILITY", "Нельзя гарантировать исполнение только в основную сессию."
        )
    out = {}
    if re.fullmatch(r"купи[.!]?", text.strip()) and not any(
        "quantity" in x["questions"].get("missing_fields", []) for x in answers
    ):
        return "quantity"
    if re.fullmatch(r"купи[.!]?", text.strip()) and answers:
        answer = answers[-1]["text"].lower().strip()
        if re.fullmatch(r"(?:на )?максимум|весь доступный лимит", answer):
            out.update(side="BUY", maximum=True)
        elif m := re.fullmatch(r"(\d+)(?: лот\w*)?", answer):
            out.update(side="BUY", lots=int(m[1]))
    if "только на свои" in text or "без марж" in text:
        out["own_only"] = True
    if m := re.fullmatch(
        r"(купи|продай) (\d+)(?: (акци\w*|лот\w*))?(?: по (?:рыночной цене|рынку))?[.!]?",
        text.strip(),
    ):
        amount = int(m[2])
        size = lot if (m[3] or "").startswith("акци") else 1
        if not amount or amount % size:
            raise Problem("INVALID_PARAMETERS", "Укажите положительный объём, кратный лоту.")
        out.update(side="BUY" if m[1] == "купи" else "SELL", lots=amount // size)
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
        if re.search(r"этим поручен|купит это поручен|только куплен|только поручен", scope):
            out["scope"] = "mandate"
        elif re.search(r"на счете|весь счет|со счета|всего счета|закрой позици", scope):
            out["scope"] = "account"
        elif position != 0:
            return None
        else:
            out["scope"] = "mandate"
    if m := re.search(r"(?:не более |максимум |до )(\d+) раз", text):
        out["repeats"] = int(m[1])
    if "scope" in out:
        out["side"] = "SELL"
    if re.search(r"(?:купи|покуп|докуп).*?(?:затем|потом|после).*?прод", text):
        out.update(side="BUY")
        out.setdefault("scope", "mandate")
        if m := re.search(r"купи\s+(\d+)\s*(акци\w*|лот\w*)?", text):
            divisor = lot if (m[2] or "").startswith("акци") else 1
            if int(m[1]) % divisor:
                raise Problem("INVALID_PARAMETERS", "Объём должен быть кратным лоту.")
            out["lots"] = int(m[1]) // divisor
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
            p = session.get_position()
            b = session.get_balance("RUB")
            return {
                "account_id": access.account,
                "profile": getattr(e.db, "profile", None),
                "environment": e.broker,
                "instrument_id": access.iid,
                "at": e.sdk.clock().isoformat(),
                "complete": b.complete,
                "source": "TradingSDK",
                "position": p.total_units,
                "free_units": p.available_units,
                "own_cash": str(b.available),
                "reserved_cash": str(b.reserved),
            }
        except SDKError as exc:
            raise Problem("INVALID_PARAMETERS", str(exc)) from exc


def check_plan(raw, required):
    if not raw and not required:
        return None
    if not raw:
        raise Problem("INVALID_PARAMETERS", "Не указаны проверяемые условия исполнения.")
    p = policy(
        {**({"repeats": 1} if required.get("repeats") == 1 else {}), **raw}
        if isinstance(raw, dict)
        else raw
    )
    if any(p.get(k) != v for k, v in required.items()):
        raise Problem("INVALID_PARAMETERS", "План меняет условия поручения.")
    return p
