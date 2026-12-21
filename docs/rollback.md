# Как я проверил откат Intake

В TradeForge я разделяю выбор версии в реестре и загрузку инструкции процессом API. Для подтверждения отката проверяю оба события. Само изменение указателя не обновляет уже запущенный процесс.

## 1. Проверка истории без переключения

В серии v1 я зарегистрировал [A как версию 1](lifecycle-day/evidence/dags/live01A-receipt.json), затем [B как версию 2](lifecycle-day/evidence/dags/live01B-receipt.json). Автоматический выбор при равной точности вернул A. В [квитанции live02](lifecycle-day/evidence/dags/live02-receipt.json) поля previous и registry показывают переход с 2 на 1.

Отдельно я проверил [три запуска учебного API](lifecycle-day/evidence/live-api.jsonl) с внешним провайдером. Чтобы проверить сохранённые доказательства без новых запросов, выполняю из корня проекта

```sh
.venv/bin/python -m pytest -q tests/test_lifecycle.py -k real_rollback_evidence
```

Исторические экспорты live01A и live01B созданы до усиления проверок совместимости. Для текущего API они служат архивом. Порядок повторного аудита описан в [журнале стенда](lifecycle-day/runbook.md).

## 2. Репетиция A → B → A без брокера

```sh
TF_INTAKE_LAB=fixture .venv/bin/python - < scripts/lifecycle_smoke.py
```

[Сценарий](../scripts/lifecycle_smoke.py) трижды создаёт учебное приложение с FastAPI TestClient. Сначала используется [тестовая A](lifecycle-day/audit14/releases/fixtureA.json), затем [тестовая B](lifecycle-day/audit14/releases/fixtureB.json), затем снова A. Для каждой версии выполняется пять запросов, проверяются готовность, вариант, хеш снимка и промпта, вид ответа и приём обратной связи.

| Запуск | Версия тестового реестра | Что я получил |
|---|---|---|
| A | 3 | 5 успешных запросов |
| B | 4 | 5 успешных запросов |
| A | 3 | 5 успешных запросов после возврата |

В первом и третьем запусках должны совпасть run_id, prompt_hash и snapshot_hash. Номера 3 и 4 относятся к отдельному тестовому реестру. Для проверки внутри Docker при работающем Docker Engine использую те же входные файлы.

```sh
docker build -t tradeforge-intake:check -f infrastructure/Dockerfile .
docker run --rm -i --network none -e TF_INTAKE_LAB=fixture tradeforge-intake:check python - < scripts/lifecycle_smoke.py
```

## 3. Возврат версии в учебном сервисе

При ошибке после выпуска я сохраняю сведения из `/version` и `/monitor`. Выбираю предыдущий одобренный экспорт с совместимыми настройками, снимком и хешами. В режиме live нужен файл из пространства `tradeforge-intake-bundle`. Тестовые экспорты и экспериментальную C для этого не использую.

Указываю путь к совместимому файлу через `TF_INTAKE_RELEASE` и пересоздаю только учебный процесс. Проверяю READY в `/health`, ожидаемые release, run_id и prompt_hash в `/version`, затем ответ и хеши на контрольном запросе. Если эти значения расходятся, оставляю выпуск приостановленным. Откат инструкции не отменяет ранее отправленные брокеру заявки. Учебный API сам заявок не отправляет.
