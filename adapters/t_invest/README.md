# T‑Invest

Канал T‑Invest использует отдельный публичный сертификат Russian Trusted Root CA
из `russian_trusted_root_ca.pem`. Промежуточный сертификат передаёт сервер.
Хранилище ОС не меняется. При ротации сверяйте новый корневой сертификат
с [инструкцией Т‑Банка](https://developer.tbank.ru/docs/tls-settings).
Текущий корень действует до 27 февраля 2032 года.

Один клиент grpcio с TLS на сессию. При создании адаптера `wire.routes` выбирает
пути RPC для заданного контура. Перебора адресов, альтернативных методов и
автоматических повторов gRPC нет. Версии grpcio и protobuf закреплены в
`pyproject.toml` и `uv.lock`. Источник номеров полей и кодов перечислений —
[контракты v1](https://github.com/RussianInvestments/investAPI/tree/3eaf23a25f598fe483c913184acdbd9132bc68d2/src/docs/contracts)
из `tool.tradeforge.t-invest-contract`. Локальная схема в `wire.py` описывает
только используемые поля. Сгенерированный код поставщика не включён.

| Вызов адаптера | Sandbox | Production |
|---|---|---|
| load_accounts | GetSandboxAccounts | GetAccounts |
| open_account, deposit | OpenSandboxAccount, SandboxPayIn | Недоступно |
| search, get_instrument | FindInstrument, GetInstrumentBy, GetTradingStatus | те же |
| get_last_price | GetLastPrices | тот же |
| snapshot | GetSandboxPositions, GetSandboxPortfolio | GetPositions, GetPortfolio |
| estimate | GetSandboxOrderPrice | GetOrderPrice |
| place_order | PostSandboxOrder | PostOrder |
| reconcile, active_orders | GetSandboxOrderState, GetSandboxOrders | GetOrderState, GetOrders |
| cancel_order | CancelSandboxOrder | CancelOrder |

Идентификатор инструмента — UID. Клиентский UUID передаётся как `order_id`
при размещении. Для сверки до получения биржевого номера используется
`ORDER_ID_TYPE_REQUEST`, после получения — `ORDER_ID_TYPE_EXCHANGE`.
Цены конвертируются из целой и миллиардной частей в Decimal. Времена приводятся к UTC.
Ошибки передаются в SDK по коду без исходных сообщений транспорта.

[Адреса](https://developer.tbank.ru/invest/intro/developer/protocols/grpc/) ·
[Ошибки](https://developer.tbank.ru/invest/intro/developer/error-codes/errors) ·
[Протокол испытаний](../../docs/acceptance-04.md)

## Паспорт и ограничения исполнения

[Паспорт](passport.py) версии 1.0, схема 1, API v1. Для каждого контура
вычисляется SHA-256 по отсортированному JSON до добавления поля `hash`.
Вывести актуальный каталог, единицы, условия и ссылки на доказательства
можно из корня без токена и подключения к брокеру.

```sh
.venv/bin/python -c 'import json; from adapters.t_invest.passport import passport; print(json.dumps([passport(True), passport(False)], ensure_ascii=False, indent=2))'
.venv/bin/python -m pytest -q tests/test_execution16.py tests/test_trading07.py tests/test_tinvest.py
```

| Сведение | Sandbox | Рабочий контур |
|---|---|---|
| Открытый счёт | GetSandboxAccounts | GetAccounts |
| Лимиты на бумагу | GetSandboxMaxLots | GetMaxLots |
| Показатели маржи | Отдельный метод отсутствует в контракте Sandbox v1 | GetMarginAttributes, только чтение |
| Подключение услуги | unknown | 30051 означает disabled, иначе без явного подтверждения unknown |
| Увеличение займа или шорта | Заблокировано | Заблокировано |
| Нативные OTO, OCO, bracket | Гарантии неизвестны | Гарантии неизвестны |
| Доказательства | Тестовый транспорт | Тестовый транспорт |

[Счета](https://github.com/RussianInvestments/investAPI/blob/main/src/docs/contracts/users.proto)
со статусом OPEN требуют FULL_ACCESS для записи. READ_ONLY даёт доступ к чтению.
В GetMarginAttributes денежные поля liquid_portfolio, starting_margin, minimal_margin,
amount_of_missing_funds и corrected_margin означают стоимость ликвидного портфеля,
начальную и минимальную маржу, недостающие средства и скорректированную маржу.
Значения MoneyValue учитывают валюту, units и nano. funds_sufficiency_level —
безразмерный показатель достаточности. Успешный ответ не подтверждает право
на конкретный заём. Ошибки прав, транспорта и отсутствие метода оставляют
статус неизвестным. 30042 означает нехватку средств, без вывода о подключении услуги.
См. [коды ошибок](https://developer.tbank.ru/invest/intro/developer/error-codes/errors).

В [GetMaxLots](https://developer.tbank.ru/invest/services/orders/methods)
buy_limits и sell_limits описывают собственное покрытие. buy_margin_limits
и sell_margin_limits уже включают собственный объём. Суммировать их нельзя.
buy_max_lots относится к лимитной покупке с ценой за бумагу, buy_max_market_lots
к рыночной, sell_max_lots к продаже. Все три выражены в лотах.
buy_money_amount выражено в указанной валюте. Для [Sandbox](https://developer.tbank.ru/invest/intro/developer/sandbox/methods)
используется отдельный маршрут. Положительные тесты заимствования используют
только синтетическое подтверждение Credit. Флаг TradeForge по умолчанию выключен,
сохраняется для профиля подключения и счёта, подключение у брокера не меняет.
После отзыва проверьте открытые заявки. Автоматической отмены и закрытия нет.

[Лимиты запросов](https://developer.tbank.ru/invest/intro/intro/limits)
учитываются локально на экземпляр адаптера. При ответе RESOURCE_EXHAUSTED
вызовы временно блокируются. Внешние клиенты и ограничения конкретного тарифа
могут исчерпать общий лимит раньше. После изменения контракта, адаптера,
тарифа или окружения нужна повторная проверка.

### Декларация execution

В классе Mandate можно задать литерал условий. Пример для сигнала покупки
десяти лотов с зависимым рыночным выходом только из купленного поручением объёма.

```python
execution = {
    "side": "BUY",
    "order_type": "LIMIT",
    "limit_price": "100",
    "lots": 10,
    "repeats": 1,
    "conditional": True,
    "scope": "mandate",
    "interval_seconds": 10,
    "rationale": "Допустима задержка выхода до десяти секунд",
}
```

Обработчик сигнала вызывает `context.sdk.place_order(side="BUY", order_type="LIMIT", limit_price="100")`.
Вместо lots можно задать maximum либо шаг step в рублях. Без подтверждённой
комиссии бюджетный шаг блокируется. Для повторного шага без общего потолка
опустите repeats. Для запрета займа укажите own_only. Для продажи всей позиции
используйте SELL со scope account без lots. У прежних поручений без декларации
сохраняется проверка покрытия в SDK.

Сигналы требуют работающего Engine. Окно 5–3600 секунд начинается при первом
обнаруженном исполнении. Полное исполнение обрабатывается при обнаружении
без ожидания таймера. Задержка получения данных и пауза брокера могут увеличить
фактическую задержку. Цепочка поддерживает рыночный выход. Немедленная защита,
ограничение основной сессией и нативная взаимная отмена не гарантируются.
