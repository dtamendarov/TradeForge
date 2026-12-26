# Контракт класса Mandate v1

## Определение

Класс наследует Mandate. Разрешены from tradeforge import Mandate, открытые имена модулей decimal, math и datetime из Python 3.12. Предоставлены abs, all, any, bool, dict, enumerate, int, isinstance, len, list, max, min, range, round, str, sum, tuple, zip, Exception, RuntimeError, ValueError. Импорт сторонних библиотек, побочные действия модуля, декораторы и асинхронные методы не поддерживаются.

Объявите словари parameters и state, в том числе пустые. Используйте ключи-идентификаторы. В схеме поля укажите type, при необходимости name, unit, required, default, minimum, maximum, options. Для изменяемых полей состояния нужен default, для начального None укажите nullable=True в словаре. Диапазон проверяется включительно. Для параметров, от которых зависит накопленное состояние, укажите dependent=True и задайте перенос через on_parameters_changed.

| type | Значение |
|---|---|
| integer, boolean, string | Целое, логическое значение, строка |
| decimal, percent | В форме вводится десятичное значение. В исходнике и HTTP передавайте строку с точкой. В обработчике используется Decimal. 0.5 означает половину процента |
| enum | Строка из options |
| datetime | ISO 8601 с нулевым смещением, в классе datetime |
| interval | 1m, 5m, 15m, 1h при поддержке источником |
| list | Ограниченный массив. Задайте items со схемой одного элемента и max_length до 1024. Для параметра укажите JSON-массив строкой в форме. В параметрах класса доступен tuple |

subscriptions — список словарей с event и при необходимости instrument, interval, depth и complete. Значение "$interval" ссылается на параметр interval. Внешний инструмент доступен для рыночного чтения. Динамические подписки запрещены. timers содержат name, seconds и необязательный once. Нулевой период допустим только с once=True. schedules содержат name, time в формате HH:MM, zone из IANA, при необходимости days от 0 для понедельника до 6. Пропущенное местное время пропускается, повторное используется по первому вхождению.

## Методы

Сигнатуры синхронные, без декораторов. У on_start только self и context. Остальные получают третьим аргументом event. Вложенные снимки доступны по строковым ключам. Время — datetime в UTC, цены в рублях за акцию, денежные суммы в валюте инструмента, объём сделки в штуках, заявки в лотах. Дополнительные поля см. в [моделях](../packages/domain/trading.py).

| Рабочий метод | Источник и event |
|---|---|
| on_price | PRICE_UPDATED, Quote с price, occurred_at и received_at |
| on_candle_open | CANDLE_OPENED, первый снимок нового интервала |
| on_candle_update | CANDLE_UPDATED, обновление незакрытой свечи |
| on_candle_close | CANDLE_CLOSED, подтверждённая свеча. У всех свечей есть instrument_id, interval, start, end, open, high, low, close, volume_units, closed |
| on_order_update | ORDER_UPDATED, своя Order с order_id, status и накопленным filled_lots |
| on_stop_order_update | STOP_ORDER_UPDATED, StopOrder со stop_id, status и child_external_id |
| on_trade | TRADE_EXECUTED, Trade с execution_id, order_id, price, units, executed_at |
| on_position_update | POSITION_UPDATED, Position с total_units и available_units |
| on_balance_update | BALANCE_UPDATED, Balance с total, available и currency |
| on_timer | timers, имя name, planned, actual, missed |
| on_schedule | schedules, имя name, zone, planned, actual |

Только рабочие методы запущенной версии могут использовать context.sdk. Методы передаются именованными аргументами по [справочнику SDK](sdk_for_mandate.md). Исключите client_id, идентификатор назначает Backend. Доступны get_instrument, get_balance, get_positions, get_position, get_portfolio, get_max_lots, preview_order, place_order, get_order, list_orders, cancel_order, replace_order, list_trades, execution_summary, place_stop_order, get_stop_order, list_stop_orders, cancel_stop_order. Ответ — неизменяемая проекция результата. При отказе проверьте error и status. Не повторяйте автоматически команду с неизвестным результатом. Активация стопа не означает исполнения. Для собственной позиции используйте execution_summary без повторного прибавления сделок к итогу.

| Служебный метод | Условие и данные |
|---|---|
| on_start | Начальный снимок перед активацией, без event |
| on_parameters_changed | Кандидат той же логики получает old, new, changed на копии состояния |
| on_disconnect | Недоступность источника, source, time, reason |
| on_reconnect | Подтверждённое восстановление, start, end, complete, result |
| on_cancel | Явная отмена после отзыва прав, reason |
| on_finish | Штатное окончание, reason и при наличии status |
| on_error | Одна попытка диагностики, category, method, event с номером обработки, message с безопасным типом ошибки |

Параметры context.parameters неизменяемы. Изменяйте только context.state. Снимок сохраняется при успешном завершении рабочего обработчика, инициализации или переноса. При аварии процесса служебные вызовы не гарантируются. Факты о принятых брокером командах сохраняются независимо от отката состояния. Остальные поля контекста приведены ниже.

- context.instrument содержит instrument_id, lot_size, price_step и валюту, context.account содержит id, sandbox, начальные position и balance. Актуальные сведения запрашивайте через SDK.
- context.market[instrument_id] содержит quote для подписки цены, по ключу интервала доступны history, current, depth и status. Формирующаяся свеча хранится отдельно.
- context.clock содержит now и event_time. context.scheduler сопоставляет имя таймера с ближайшим временем ISO 8601.
- context.mandate предоставляет id, version, run, generation и finish(reason). При незакрытых обязательствах возвращает False.
- context.logger.log(message, level="info") принимает info, warning и error. Передавайте короткое описание решения без конфиденциальных данных. Лимит восемь записей на вызов, 200 знаков на сообщение.
