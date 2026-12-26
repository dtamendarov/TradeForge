# Как я проверяю работоспособность TradeForge

> Исторический эксперимент Intake. Для воспроизведения используйте [ревизию bd526a3](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md) в отдельной копии. [Текущий агент](../README.md) использует другой API.

Я запускаю учебный API из корня проекта после [установки зависимостей](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md#1-чистое-окружение). Режим `fixture` использует имитатор. Ключи и подключение к брокеру не нужны. Для работы выбираю свободный порт 8510.

## 1. Открываю API

```sh
TF_INTAKE_LAB=fixture .venv/bin/python -m uvicorn apps.backend.main:create_app --factory --host 127.0.0.1 --port 8510
```

Оставляю терминал открытым. В браузере проверяю [готовность](http://127.0.0.1:8510/health) и [версию](http://127.0.0.1:8510/version). Ожидаю `READY`, `source=fixture` и `variant=A`. Сохраняю `prompt_hash`, чтобы сверить его с ответом.

## 2. Сравниваю два запроса

В [Swagger UI](http://127.0.0.1:8510/docs) раскрываю **POST /ask**, нажимаю **Try it out**, заменяю тело запроса и нажимаю **Execute**. Для каждого примера читаю **Server response → Response body**.

| Тело запроса | Что ожидаю |
|---|---|
| `{"text":"Купи один лот по рынку при старте"}` | HTTP 200 и `answer.kind=ROUTE`. Можно перейти к планированию |
| `{"text":"Купи"}` | HTTP 200 и `answer.kind=CLARIFY`. В `answer.questions` есть вопрос о количестве |
| `{"text":""}` | HTTP 422. Запрос отклонён до обращения к модели |

В двух ответах с кодом 200 сверяю `prompt_hash` с версией сервиса. Значения `request_id` должны различаться. В [мониторинге](http://127.0.0.1:8510/monitor) нахожу оба идентификатора в `recent` и смотрю `duration_ms` и `status`. Пустой ввод не создаёт запись о вызове модели. Останавливаю процесс сочетанием Ctrl+C.

## 3. Проверяю переключение версии и качество

```sh
TF_INTAKE_LAB=fixture .venv/bin/python - < scripts/lifecycle_smoke.py
```

Ожидаю три JSON-записи. В поле `version.variant` вижу A, затем B и снова A. Первая и последняя записи должны совпадать по `version.prompt_hash`. Это проверка загрузки версий. Качество внешней LLM я проверяю отдельно по [сохранённым ответам](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md#3-проверка-качества-и-решение-о-выпуске).

Для просмотра экспериментов и блокировки выпуска использую [MLflow и Airflow](operations.md). Для запуска полной Студии использую [Docker Compose](manual.md#запуск-из-чистой-копии).
