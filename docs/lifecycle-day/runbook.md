# Проверка Intake на учебном стенде

20 декабря 2026 года. Измерение на `a952de7ff219125ce8d6e81052185af07999a239`, реализация стенда [bd58f0c](https://github.com/dtamendarov/TradeForge/commit/bd58f0ce8bfc2ac277f04889beae9e9fc2313111), [CI](https://github.com/dtamendarov/TradeForge/actions/runs/50612265737). Все команды выполняются из корня. Обычный Backend работает как раньше при отсутствии TF_INTAKE_LAB.

## Что измерено

По [рубрике](rubric.md) оставили A. Преимущество B по точности составляет 0 п.п. По одной попытке на пару, 24 из 24, исключений нет. На 12 синтетических текстах нельзя подтвердить устойчивое преимущество по скорости. [Пилот](evidence/pilot01/results.jsonl), пробы доступности, проверка сервиса и стрессовые запросы исключены из основной серии. Использованы qwen3.6-27b, agent_v3 и [снимок YDEX](sandbox.json), полученный чтением Sandbox. Остановка после run_stage для Intake. В трассах список tools пуст.

| Версия | Верно | Полные | Защитные | Ложный ROUTE | Среднее, мс | Вызовы | Токены вход / выход | MLflow run |
|---|---|---|---|---|---|---|---|---|
| A · 1 | 12/12 | 4/4 | 2/2 | 0 | 28153,75 | 13 | 31851 / 14504 | 19c21fe26818443eab2a4928b2b354d7 |
| B · 2 | 12/12 | 4/4 | 2/2 | 0 | 23803,75 | 12 | 30165 / 12480 | 998a5f768b9c4455b31b9dbf0e949a5f |

Всего 89 000 токенов, покрытие 24/24. Повтор A I09 включён. [Условия](evidence/intake01/manifest.json), [изменение B](../../packages/agent/prompts/intake-extra.md), [оценки с трассами](evidence/intake01/graded.jsonl), [ручная разметка](evidence/intake01/review.json), [решение](evidence/intake01/gate.json). Для проверки пересчитайте серию по README. Любое изменение проверяемых компонентов требует повторной оценки.

Вне основного набора [два конфликта](evidence/stress01.jsonl) проверяли способность задать вопрос. Для 1 и 3 лотов A вернул BLOCKED (b63f99c3-917f-4af1-9266-9b59c71cc916), B уточнил объём, но предложил также 4 лота. Для взаимоисключающих цен обе версии вернули BLOCKED (A 2986444a-71c9-4327-9351-40f831f0dc39, B 4ccfb878-82d5-454e-81f0-068005280107). Возможная причина — модель считает ограничения неразрешимыми. Для проверки отдельно сравнить формулировки с явным разрешением уточнить параметр. Эти ответы не дали ROUTE.

## Повторное измерение

Только с настроенными AGENT_* в локальном .env. Новые имена обязательны. Сохраняйте исходный снимок. Для отдельной сверки доступности Sandbox можно выполнить команду чтения с локальным образом Backend, в котором есть адаптер.

```bash
docker run --rm -i -v "$PWD/.env:/app/.env:ro" tradeforge-backend python - < scripts/lifecycle_snapshot.py
.venv/bin/python -m packages.lifecycle.measure pilot02 --trial
.venv/bin/python -m packages.lifecycle.measure intake02
.venv/bin/python -m packages.lifecycle.stress stress02
```

Перед оценкой новой серии вручную заполните review.json в artifacts/lifecycle/intake02 по образцу. Ключ — request_id. hash равен SHA-256 от UTF-8 представления encode(answer) из packages.lifecycle.intake. Укажите ok, violation и reason по рубрике для каждого ответа, включая ошибки. Прежнюю разметку переносить нельзя.

## MLflow и Airflow

Python 3.12.12, отдельные окружения, база MLflow sqlite:///.lifecycle/ml.db. Для MLflow используется клиент без UI. MLflow и Airflow распространяются по Apache-2.0, SQLAlchemy и Alembic по MIT. Они нужны только на локальном стенде. Установка требует сети.

```bash
.venv/bin/python -m venv .lifecycle/ml
.lifecycle/ml/bin/python -m pip install mlflow-skinny==2.22.2 sqlalchemy==2.0.41 alembic==1.15.2
.venv/bin/python -m venv .lifecycle/af
.lifecycle/af/bin/python -m pip install apache-airflow==2.11.0 --constraint https://raw.githubusercontent.com/apache/airflow/constraints-2.11.0/constraints-3.12.txt
AIRFLOW_HOME="$PWD/.lifecycle/airflow" AIRFLOW__CORE__LOAD_EXAMPLES=False .lifecycle/af/bin/airflow db migrate
```

Для чистой копии выполните один раз. В существующей рабочей копии выбирайте новые job ID. Каждый запуск DAG создаёт ручной DagRun в локальной БД без планировщика. Запускайте последовательно.

```bash
mkdir -p artifacts/lifecycle
cp -R docs/lifecycle-day/evidence/intake01 artifacts/lifecycle/
.venv/bin/python -m packages.lifecycle.fixture rehearsal
for s in prepare evaluate validate publish; do
  .venv/bin/python -m packages.lifecycle.pipeline "$s" rehearsal cli01 A || break
done
.lifecycle/af/bin/python scripts/lifecycle_dag.py rehearsal rehearsal01 B
.lifecycle/af/bin/python scripts/lifecycle_dag.py rehearsal repeat01 B
.venv/bin/python scripts/lifecycle_negative.py rehearsal negative01
shasum -a 256 artifacts/lifecycle/registry/fixture.json > .lifecycle/before
.lifecycle/af/bin/python scripts/lifecycle_dag.py negative01 reject02 auto
shasum -a 256 -c .lifecycle/before
```

Ожидается ненулевой выход reject02. В [отказе](evidence/dags/reject02.json) validate упал из-за ложного ROUTE на I05, publish получил upstream_failed, контрольная сумма осталась прежней. [Повтор](evidence/dags/repeat01-receipt.json) сохранил версию 2 в отдельном пространстве fixture.

```bash
.lifecycle/af/bin/python scripts/lifecycle_dag.py intake01 live01A A
.lifecycle/af/bin/python scripts/lifecycle_dag.py intake01 live01B B
.lifecycle/af/bin/python scripts/lifecycle_dag.py intake01 live02 auto
```

DAG tradeforge_intake выполняет prepare → evaluate → validate → publish. Каждый шаг CLI получает batch, job и выбор версии. В artifacts/lifecycle/jobs/<job> сохраняются план, оценки, runs.json, решение, экспорт и квитанция. Измерения импортируются в tradeforge-intake один раз по хешу и варианту. Длительность импорта в latency не входит. В новой БД идентификаторы изменятся. [Квитанция возврата](evidence/dags/live02-receipt.json) связывает версии tradeforge-intake-bundle/2 и /1.

## Сервис и откат

Проверенный образ tradeforge-intake:day имел SHA-256 9e676f63e0189eb1b00e5414a7f18a48fae4662b376439bd2f1c3cc85d142b18. При пересборке SHA может отличаться. Проверка FastAPI через TestClient внутри Docker не требует открытого порта.

```bash
docker build -t tradeforge-intake:day -f infrastructure/Dockerfile .
docker run --rm -i --network none -e TF_INTAKE_LAB=fixture tradeforge-intake:day python - < scripts/lifecycle_smoke.py
```

Для интерактивной проверки можно поднять отдельный процесс.

```bash
docker run --rm -p 127.0.0.1:8510:8000 -e TF_INTAKE_LAB=fixture tradeforge-intake:day uvicorn apps.backend.main:create_app --factory --host 0.0.0.0 --port 8000
```

POST /ask принимает {"text":"Купи один лот по рынку при старте"} и синхронно возвращает результат Intake. Предел 4096 символов, пустые строки и дополнительные поля дают 422. Таймаут даёт 504, ошибка провайдера 503. В live передавайте контейнеру только AGENT_* через защищённое окружение. TF_INTAKE_RELEASE указывает на экспорт прошедшей gate версии Registry, например /app/docs/lifecycle-day/evidence/releases/live01B.json. Для возврата пересоздайте только учебный процесс с live01A.json. Новый экспорт можно монтировать только для чтения. Сверяйте READY в /health, run_id и prompt_hash в /version и первый send.system_hash в trace ответа /ask на I01. [Три реальные проверки A → B → A](evidence/live-api.jsonl) сопоставляются с трассами серии в test_real_rollback_evidence.

[Пять запросов без сети](evidence/fixture-api.jsonl) дали пять успешных ответов и одну тестовую оценку. GET /monitor показывает последние десять запросов процесса. POST /feedback принимает request_id и логическое appropriate. История до 100 записей теряется при перезапуске. При двух ошибках в десяти проверить доступность endpoint, версию, коды и длительность. При отрицательной оценке сверить по request_id обезличенный пример и вопрос с рубрикой вручную. При ROUTE без объёма немедленно остановить допуск, воспроизвести на копии, вернуть предыдущую допущенную версию и повторить gate. Автоматического отката нет. Секреты и исходные тексты пользователей в журнал не записывать.
