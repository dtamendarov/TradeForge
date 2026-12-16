# Trading SDK 07

Движок создаёт Session через TradingSDK.for_mandate(mid). Контекст содержит брокера, счёт, инструмент, поручение, версию и поколение. Не конструируйте Session в пользовательском коде. Передавайте Decimal для цены одной акции и целые лоты для заявки. Время содержит смещение UTC. Ответы — снимки.

| Вызов Session | Результат |
|---|---|
| get_capabilities(), get_instrument(), get_last_price() | Возможности, карточка с шагом и лотом, цена |
| get_balance(currency), get_positions(), get_position(), get_portfolio() | Денежные средства, позиции счёта, позиция инструмента, оценка портфеля |
| get_max_lots(side, price=None) | Доступный объём в лотах |
| preview_order(side, limit_price=None, lots=None, *, budget=None, currency=None, order_type="LIMIT") | Объём, цена или оценка MARKET, комиссия при наличии, требуемые средства |
| place_order(client_id, side, limit_price=None, lots=None, *, order_type="LIMIT", expected_units=None) | Order для BUY или SELL. MARKET без цены |
| get_order(identifier, by="internal"), list_orders(version_id=None, status=None), cancel_order(order_id) | Сверка и отмена своей заявки |
| replace_order(order_id, client_id, limit_price, lots) | Нативная замена, новая заявка с replaces. Отказ после отмены исходной не восстанавливает её |
| place_stop_order(client_id, side, stop_type, lots, stop_price, *, limit_price=None, expiration="GTC", expires_at=None) | SELL STOP_LOSS либо STOP_LIMIT с ценой, срок GTC либо GTD с датой |
| get_stop_order(identifier, by="internal"), list_stop_orders(version_id=None, status=None), cancel_stop_order(stop_id) | Стоп и связь child_external_id с обычной заявкой |
| list_trades(order_id=None, version_id=None), execution_summary() | Сделки и накопленный итог поручения, без исходной позиции |

Аргументы фильтра и by передаются по имени. На уровне TradingSDK доступны get_accounts() и get_operations(account, start, end, instrument_id=None, types=(), cursor=None, limit=50). Используйте возвращённый курсор со всеми исходными фильтрами. HTTP описан в [OpenAPI](openapi-07.json), в приложении доступен /docs. Сводка и операции требуют выбора счёта текущей сессии.

Новый client_id — UUID для отдельного намерения. Сохраните его при потере ответа. IDEMPOTENCY_CONFLICT означает изменение параметров или владельца. UNKNOWN требует сверки. RESERVE_UNCERTAIN блокирует новые расходы. При EXECUTION_CONTEXT_REVOKED прекратите отправку.

NEW означает принятие, PARTIALLY_FILLED — частичное исполнение, CANCEL_PENDING — ожидание отмены. FILLED, CANCELLED и REJECTED окончательны. Для стопа ACTIVE означает ожидание, TRIGGERED — активацию, EXPIRED — истечение срока. При отсутствии связи с дочерней заявкой требуется сверка. Исчезновение из списка не доказывает исполнение.

Объём сделки в штуках равен числу лотов × размер лота. Сумма равна цене × штуки. Для двух лотов по 10 акций по 310 ₽ получается 6 200 ₽. balance ценных бумаг T-Invest уже свободен, 17 свободных акций дают один полный лот. Отсутствие оценки комиссии представлено null. Накопленное исполнение и детализация одних и тех же сделок не суммируются.

## Основания проверки

Контракты [investAPI](https://github.com/RussianInvestments/investAPI/tree/3eaf23a25f598fe483c913184acdbd9132bc68d2/src/docs/contracts), tests/ti_transport.py, tests/test_trading07.py и [протокол](acceptance-07.md).

| Возможность | Mock | Sandbox | Production |
|---|---|---|---|
| Остатки, позиции, портфель, операции | Сценарий | Внешний вызов | Имитация |
| LIMIT, отмена, нативная замена | Сценарий | Внешняя покупка LIMIT с заменой и отменой | Имитация |
| MARKET BUY и SELL | Сценарий | Исполнены | Имитация |
| STOP_LOSS, отмена | Сценарий | Подтверждены | Имитация |
| STOP_LIMIT, активация, частичные исполнения | Сценарий | Только локальные проверки | Внешне не проверено |

Для T-Invest применяется опрос. Доступ конкретного счёта определяется ответом брокера.
