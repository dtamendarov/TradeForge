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
