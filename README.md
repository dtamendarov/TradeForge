# TradeForge

TradeForge помогает подготовить торговое поручение на Python по описанию на русском языке. В Студии можно проверить код и параметры, посмотреть журнал и подтвердить запуск. Агент работает с черновиками. У него нет инструмента для запуска поручения или отправки заявки брокеру.

[Руководство](docs/manual.md) · [Контракт поручения](docs/agent_kb/mandate_contract.md) · [SDK](docs/agent_kb/sdk_for_mandate.md) · [Оценка агента](eval/agent_v2/README.md) · [Отчёт](REPORT.md)

## Быстрый старт на Mock

Нужны Git и Docker с Compose v2. Для ручной работы в чистой копии достаточно настроек по умолчанию. Для чата перед запуском создайте локальный `.env` по [образцу](.env.example). Сохраните `BROKER_ADAPTER=mock`, задайте `AGENT_ENABLED=true`, доверенный HTTPS-адрес `AGENT_BASE_URL` с путём `/v1`, идентификатор `AGENT_MODEL` и ключ модели `AGENT_TOKEN`. Оставьте `AGENT_API_TOKEN` пустым для автоматической генерации внутреннего ключа. Не публикуйте файл с секретами.

```sh
git clone https://github.com/dtamendarov/TradeForge.git
cd TradeForge
# Настройте .env здесь, если нужен чат
docker compose up -d --build --wait
docker compose ps
```

Откройте [Студию](http://localhost:8501) и выберите учебный счёт Mock. [Документация API](http://localhost:8000/docs) и [проверка Backend](http://localhost:8000/health) доступны отдельно. Статус подключения модели передаётся в заголовке `X-TradeForge-Agent`.

```sh
curl -si http://localhost:8000/health
docker compose logs --tail=80 backend
```

Для остановки без удаления томов выполните `docker compose down`. Перед остановкой проверьте активные поручения.

## Первое поручение

1. В чате напишите «Создай пустое поручение для DEMO с названием „Проверка“». Убедитесь, что в списке появилась карточка в состоянии `DRAFT`.
2. В контексте этой карточки опишите алгоритм, например «Купи один лот по рынку один раз при запуске». Проверьте код, параметры и результат статической проверки. В отчёте агента видны вызовы инструментов.
3. Исправьте ошибки и проверьте версию. После первого выхода из `DRAFT` тикер, название, назначение, код и схема параметров фиксируются. Чтобы изменить значения параметров, создайте черновик версии. Для другой логики создайте отдельное поручение.
4. Готовность `READY` не запускает исполнение. Для знакомства с интерфейсом можно остановиться на этом шаге.

[Правила проверки SDK и примеры на Mock](docs/agent/tz13.md) · [Отладка чата](docs/manual.md#отладка-агента)

## Оценка агента

[Agent Eval v2](eval/agent_v2/README.md) сравнивает две конфигурации одной модели. У A закрыт доступ к примерам, у B доступны примеры заявок и стопов. Для каждой конфигурации предусмотрены 20 сценариев по три повтора. Airflow управляет сбором и проверкой, MLflow хранит результаты.

Автономная проверка прошла все семь тестов. **26 декабря 2026 года в 19:52:58 МСК** Airflow зафиксировал недоступность endpoint модели до первого сценария полного замера. [Описание запуска и ограничения](REPORT.md).

## Разработка

Для локальных тестов нужны Python 3.12, uv 0.9.18 и Node.js 22. Команды выполняются из корня репозитория.

```sh
uv sync --locked
npm ci --prefix infrastructure/analysis --ignore-scripts
uv run --no-sync python scripts/gen_agent_sdk_doc.py --check
uv run --no-sync pytest -q tests/test_sdk.py
```

[Проверки в GitHub Actions](.github/workflows/ci.yml) включают сборку контейнеров, проверку SDK, Ruff и тесты приложения.

## Архив экспериментов Intake

В ранней версии проекта оценивался только выбор между уточнением и передачей запроса на планирование. На 20 вопросах инструкции A, B и C получили 14, 16 и 19 верных решений соответственно. Эти оценки относятся к старому этапу Intake. В Agent Eval v2 проверяется результат работы с поручением.

[Паспорт Intake](project_passport.md) · [Данные](eval/README.md) · [Разбор ошибок](reports/error_analysis.md) · [Воспроизведение в ревизии bd526a3](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md)

Для повторения старых команд используйте отдельную рабочую копию с исходным кодом лаборатории.

```sh
git worktree add --detach ../TradeForge-intake bd526a34d8d479651ac74d053c970de13b6b6e68
```

### License

Copyright © 2026 Dmitri Tamendarov. All rights reserved.

TradeForge is proprietary and confidential software.
Unauthorized use, modification, reproduction, or distribution
is prohibited.

See the [LICENSE](LICENSE) file for details.
