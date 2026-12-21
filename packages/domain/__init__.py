from typing import NewType
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, PositiveInt

InstrumentId = NewType("InstrumentId", str)


class Instrument(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    instrument_id: InstrumentId
    ticker: str
    name: str
    currency: str
    lot_size: PositiveInt | None


MESSAGES = {
    "MARGIN_DISABLED": "Брокер отключил маржинальную торговлю.",
    "COMMISSION_UNKNOWN": "Невозможно подтвердить комиссию для заданного бюджета.",
    "MARGIN_UNKNOWN": "Не удалось подтвердить доступность займа или шорта.",
    "MARGIN_LIMIT": "Недостаточен лимит брокера.",
    "REPLACE_NOT_ALLOWED": "Заменить можно только активную лимитную заявку без исполнений.",
    "STOP_NOT_FOUND": "Стоп-заявка не найдена.",
    "RESERVE_UNCERTAIN": "Сначала сверьте незавершённые заявки.",
    "INVALID_STOP": "Проверьте параметры и срок стоп-заявки.",
    "MARKET_REQUEST_REJECTED": "Брокер отклонил параметры запроса рыночных данных.",
    "INVALID_MARKET_DATA": "Некорректные рыночные данные. Выполняется сверка.",
    "SUBSCRIPTION_REJECTED": "Источник отклонил подписку.",
    "BAD_TOKEN": "Проверьте токен и контур. Подключитесь заново.",
    "PERMISSION_DENIED": "Т‑Банк не разрешил операцию. Проверьте права токена и доступ к счёту",
    "RATE_LIMIT": "Лимит запросов. Сверка отложена.",
    "TRADING_CLOSED": "Лимитная покупка сейчас недоступна.",
    "ACTIVE_ACCOUNT": "Сначала завершите исполнение или явно отключитесь от брокера.",
    "STALE_SESSION": "Сессия изменилась. Обновите данные.",
    "SESSION_ACTIVE": "Сначала отключите действующее соединение.",
    "CONFIRM_REQUIRED": "Подтвердите проверенные параметры и среду запуска.",
    "ACCOUNT_UNAVAILABLE": "Счёт недоступен.",
    "DISCONNECT_WARNING": "Отключение не отменит заявки у брокера.",
    "ENV_MISMATCH": "Среда подключения не совпадает с выбранной.",
    "INSTRUMENT_NOT_FOUND": "Инструмент не найден.",
    "ADAPTER_UNAVAILABLE": "Источник данных недоступен.",
    "UNSUPPORTED_CAPABILITY": "Операция недоступна у адаптера.",
    "INVALID_ORDER": "Проверьте направление, цену, валюту и объём.",
    "INVALID_PRICE_STEP": "Цена не соответствует шагу инструмента.",
    "BUDGET_BELOW_ONE_LOT": "Бюджета недостаточно для одного лота.",
    "INSUFFICIENT_FUNDS": "Недостаточно свободных средств.",
    "INSUFFICIENT_POSITION": "Недостаточно свободных бумаг.",
    "MARKET_DATA_UNAVAILABLE": "Нет подтверждённых рыночных данных.",
    "INVALID_TIME_RANGE": "Проверьте порядок дат и часовой пояс.",
    "EXECUTION_CONTEXT_REVOKED": "Нет действующего права на операцию.",
    "ORDER_NOT_FOUND": "Заявка не найдена.",
    "IDEMPOTENCY_CONFLICT": "Клиентский код уже принадлежит другой команде.",
    "ORDER_STATE_UNKNOWN": "Результат не подтверждён. Требуется сверка.",
}


class SDKError(Exception):
    def __init__(self, code: str):
        self.code = code
        self.operation_id = str(uuid4())
        super().__init__(MESSAGES[code])


class InstrumentNotFound(SDKError):
    def __init__(self, *args):
        super().__init__("INSTRUMENT_NOT_FOUND")


class AdapterUnavailable(SDKError):
    def __init__(self, *args):
        super().__init__("ADAPTER_UNAVAILABLE")
