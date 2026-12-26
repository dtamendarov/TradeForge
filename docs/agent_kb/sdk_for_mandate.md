# SDK для кода поручения (context.sdk)

Сигнатуры обновляются из Session. Звёздочка означает именованные аргументы.

## Главное

1. Вызывай SDK так: `c.sdk.<метод>(имя=значение, ...)`. Все аргументы только по имени.
2. **Никогда не передавай `client_id`.** Его назначает платформа.
3. Цена — `Decimal` за одну акцию. Объём заявки — целое число **лотов**.
4. Штуки = лоты × `lot_size`. Размер лота: `c.instrument["lot_size"]`, шаг цены: `c.instrument["price_step"]`.
5. Рыночная заявка: `order_type="MARKET"`, без `limit_price`. Лимитная: `limit_price=...`, `order_type` можно не указывать.
6. Отправляй заявку один раз: перед отправкой проверь `c.state`, после отправки сохрани `order_id` в `c.state`.
7. Объекты SDK — отображения только для чтения, списки — кортежи. get_position возвращает available_units и total_units, заявки — order_id, стопы — stop_id. Всегда проверяй `response.get("error")` и `response.get("status")`.

## Где SDK доступен

| Доступен | Недоступен |
|---|---|
| `on_price`, `on_candle_open`, `on_candle_update`, `on_candle_close`, `on_order_update`, `on_stop_order_update`, `on_trade`, `on_position_update`, `on_balance_update`, `on_timer`, `on_schedule` | `on_start`, `on_parameters_changed`, `on_disconnect`, `on_reconnect`, `on_cancel`, `on_finish`, `on_error` |

Если действие нужно сразу после старта, используй таймер: `timers = [{"name": "start", "seconds": 0, "once": True}]` и `on_timer`.

## Методы

<!-- sdk:begin -->
| Метод | Сигнатура |
|---|---|
| `cancel_order` | `(*, order_id)` |
| `cancel_stop_order` | `(*, stop_id)` |
| `execution_summary` | `()` |
| `get_balance` | `(*, currency)` |
| `get_instrument` | `()` |
| `get_max_lots` | `(*, side, price=None)` |
| `get_order` | `(*, identifier, by='internal')` |
| `get_portfolio` | `()` |
| `get_position` | `()` |
| `get_positions` | `()` |
| `get_stop_order` | `(*, identifier, by='internal')` |
| `list_orders` | `(*, version_id=None, status=None)` |
| `list_stop_orders` | `(*, version_id=None, status=None)` |
| `list_trades` | `(*, order_id=None, version_id=None)` |
| `place_order` | `(*, side, limit_price=None, lots=None, order_type='LIMIT', expected_units=None)` |
| `place_stop_order` | `(*, side, stop_type, lots, stop_price, limit_price=None, expiration='GTC', expires_at=None)` |
| `preview_order` | `(*, side, limit_price=None, lots=None, budget=None, currency=None, order_type='LIMIT')` |
| `replace_order` | `(*, order_id, limit_price, lots)` |
<!-- sdk:end -->

`get_last_price` и `get_capabilities` — недоступны. Цену получай через подписку `PRICE_UPDATED` и `on_price`.

`expected_units` в `place_order` — необязательная сверка объёма в штуках. Несовпадение даёт INVALID_ORDER. Обычно не нужен. Для обычной заявки lots обязателен.

## Допустимые значения

| Аргумент | Значения |
|---|---|
| `side` | `"BUY"`, `"SELL"` |
| `order_type` | `"LIMIT"`, `"MARKET"` |
| `stop_type` | `"STOP_LOSS"` (используй его), `"STOP_LIMIT"` (не проверен в Sandbox, не используй без просьбы пользователя) |
| `expiration` | `"GTC"` — бессрочно, `"GTD"` — до даты `expires_at` |

Стоп-заявки только на продажу: `side="SELL"`.

## Статусы

| Объект | Промежуточные | Окончательные |
|---|---|---|
| Заявка | `NEW` — принята, `UNKNOWN`, `PARTIALLY_FILLED` — частично исполнена, `CANCEL_PENDING` — отменяется | `FILLED`, `CANCELLED`, `REJECTED` |
| Стоп | `ACTIVE` — ждёт цену, `CANCEL_PENDING`, `UNKNOWN` | `TRIGGERED` — сработал, `EXPIRED` — истёк срок, `CANCELLED`, `REJECTED` |

`TRIGGERED` не значит, что позиция продана. Проверяй позицию через `on_position_update`.

## Отказы и неизвестный результат

UNKNOWN — status. Остальные коды ниже — error при status REJECTED, для RESERVE_UNCERTAIN возможен также UNKNOWN. Проверяй и reason у отклонённого объекта. При отзыве прав возможна ошибка REVOKED до ответа SDK.

| Код | Что делать |
|---|---|
| `UNKNOWN` | **Не отправляй заявку повторно.** Запиши в журнал и дождись `ORDER_UPDATED` или проверь `list_orders()` |
| `IDEMPOTENCY_CONFLICT` | Не повторяй. Запиши в журнал |
| `RESERVE_UNCERTAIN` | Не отправляй новых заявок на покупку |
| `EXECUTION_CONTEXT_REVOKED` | Прекрати отправку заявок и заверши поручение |
| `REJECTED` или `error` | Запиши причину в журнал и заверши поручение |

## Контекст

Используй атрибуты c.mandate.id, .version, .run, .generation. Обращение c.mandate["run"] вызывает TypeError ещё до запрета client_id (DENIED).

| Что нужно | Как обратиться |
|---|---|
| Параметр | `c.parameters["lots"]` (только чтение) |
| Состояние | `c.state["order_id"]` (можно менять) |
| Размер лота, шаг цены | `c.instrument["lot_size"]`, `c.instrument["price_step"]` |
| Песочница ли счёт | `c.account["sandbox"]` |
| Текущее время UTC | `c.clock["now"]` |
| Завершить поручение | `c.mandate.finish("причина")` |
| Записать в журнал | `c.logger.log("текст", "info")` — `info`, `warning`, `error`, до 200 знаков |

## Частые ошибки

| Неправильно | Правильно |
|---|---|
| `place_order(client_id=..., ...)` | Не передавай `client_id` |
| `price_type="MARKET"` | `order_type="MARKET"` |
| `order_type="MARKET", limit_price=...` | У рыночной заявки нет цены |
| `lots=` число акций | `lots` — число лотов: акции ÷ `lot_size` |
| `percent` `0.5` как 50 % | `0.5` = половина процента |
| Вызов SDK в `on_start` | Таймер `once` и `on_timer` |
| `place_order` в `on_price` без проверки `c.state` | Сначала проверь, что заявка ещё не отправлена |
| `on_order_update` без подписки `ORDER_UPDATED` | Добавь `{"event": "ORDER_UPDATED"}` |
