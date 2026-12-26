# Эксплуатация учебного стенда Intake

> Исторический эксперимент Intake. Для воспроизведения используйте [ревизию bd526a3](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md) в отдельной копии. [Текущий агент](../README.md) использует другой API.

Я разделил проверку на два режима. Для сверки метрик достаточно автономного [пересчёта](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md#3-проверка-качества-и-решение-о-выпуске). Для демонстрации записи в MLflow и решения Airflow я использую отдельную чистую копию проекта с уже настроенной `.venv`. Команды выполняю в корне этой копии. Базы и идентификаторы запусков будут локальными.

## 1. Окружения

Внешний endpoint на этих шагах не нужен. При первой установке нужен доступ к пакетам. Для MLflow и Airflow использую отдельные окружения Python 3.12. Пакет с полным интерфейсом MLflow устанавливаю отдельно от клиента, которым пользуется pipeline.

```sh
.venv/bin/python -m venv .lifecycle/ml
.lifecycle/ml/bin/python -m pip install mlflow-skinny==2.22.2 sqlalchemy==2.0.41 alembic==1.15.2
.venv/bin/python -m venv .lifecycle/ml-ui
.lifecycle/ml-ui/bin/python -m pip install mlflow==2.22.2 sqlalchemy==2.0.41 alembic==1.15.2
.venv/bin/python -m venv .lifecycle/af
.lifecycle/af/bin/python -m pip install apache-airflow==2.11.0 --constraint https://raw.githubusercontent.com/apache/airflow/constraints-2.11.0/constraints-3.12.txt
export AIRFLOW_HOME="$PWD/.lifecycle/airflow"
export AIRFLOW__CORE__LOAD_EXAMPLES=False
export AIRFLOW__CORE__DAGS_FOLDER="$PWD/dags"
.lifecycle/af/bin/python -m airflow db migrate
```

## 2. Запуски Airflow

Для этой демонстрации нужны свободные имена серий и запусков. В уже настроенной копии я сначала сверяю имена и содержимое каталогов. Не заменяю сохранённые результаты. Команды ниже рассчитаны на первый запуск в чистой копии.

```sh
mkdir -p artifacts/lifecycle
cp -R docs/lifecycle-day/evidence/intake20 artifacts/lifecycle/
cp -R docs/lifecycle-day/evidence/intakeC artifacts/lifecycle/
.venv/bin/python -m packages.lifecycle.fixture demo01
.lifecycle/af/bin/python scripts/lifecycle_dag.py demo01 demo_pass auto
```

Первым запуском я проверяю все четыре задачи на синтетической серии v1 из 12 примеров. Ожидаю `success` и квитанцию `artifacts/lifecycle/jobs/demo_pass/receipt.json`. Регистрация ограничена пространством fixture. В исходной истории проекта также есть [положительная проверка v2](lifecycle-day/evidence/dags/eval20fixture.json).

Затем по очереди запускаю два независимых сценария отказа на сохранённых ответах модели. Каждую команду выполняю отдельно. У каждой ожидаю код выхода 1, запись `quality gate blocked` и файл решения.

```sh
.lifecycle/af/bin/python scripts/lifecycle_dag.py intake20 demo_ab auto
```

```sh
.lifecycle/af/bin/python scripts/lifecycle_dag_c.py intakeC demo_c
```

| Запуск | Где я проверяю решение | Ожидаемый результат |
|---|---|---|
| demo_ab | `artifacts/lifecycle/jobs/demo_ab/decision.json` | `allowed=false`, нет выбранного кандидата |
| demo_c | `artifacts/lifecycle/jobs-c/demo_c/decision.json` | `allowed=false`, контроль пройден, исходная серия отклонена |

Я проверяю, что `prepare` и `evaluate` завершились успешно, `validate` получил `failed`, а `publish` получил `upstream_failed`. Если решение не создано или сбой произошёл раньше, разбираю техническую ошибку. Одного кода выхода для вывода о качестве недостаточно. Скрипты создают ручные DagRun и выполняют задачи в процессе. Планировщик для этого не нужен.

## 3. Интерфейсы

Для просмотра при подготовке отчёта я использовал [MLflow](http://127.0.0.1:5051/) и [Airflow](http://127.0.0.1:8082/) с локальными снимками. Ссылки доступны только на машине с работающими процессами. Для новой копии ниже использую отдельные порты 5052 и 8083. Оба сервиса привязываю к 127.0.0.1.

**MLflow.** В новом терминале из корня проекта запускаю интерфейс для базы, созданной на шаге 2.

```sh
export PATH="$PWD/.lifecycle/ml-ui/bin:$PATH"
.lifecycle/ml-ui/bin/python -m mlflow ui --backend-store-uri sqlite:///.lifecycle/ml.db --host 127.0.0.1 --port 5052 --workers 1
```

В [Experiments](http://127.0.0.1:5052/) выбираю `tradeforge-intake-v2`, отмечаю два запуска и открываю Compare. Сверяю `accuracy`, `complete`, `false_routes`, `extra_questions` и `passed`. Для C в `tradeforge-intake-c` сравниваю размер и назначение двух наборов. Время работы импорта в MLflow отличается от `latency_ms`, рассчитанного по вызовам модели. В Models после демонстрации на чистой базе ожидаю только тестовую регистрацию. Исторические версии из [паспорта](../project_passport.md) в новую базу сами не попадут.

**Airflow.** В другом терминале из корня задаю настройки той же базы. При первой установке создаю локальную учётную запись с ролью Viewer и задаю пароль по приглашению. При повторном запуске пропускаю создание пользователя.

```sh
export AIRFLOW_HOME="$PWD/.lifecycle/airflow"
export AIRFLOW__CORE__LOAD_EXAMPLES=False
export AIRFLOW__CORE__DAGS_FOLDER="$PWD/dags"
export AIRFLOW__WEBSERVER__BASE_URL=http://127.0.0.1:8083
.lifecycle/af/bin/python -m airflow dags reserialize
.lifecycle/af/bin/python -m airflow sync-perm
.lifecycle/af/bin/python -m airflow users create --username viewer --firstname Demo --lastname Viewer --role Viewer --email viewer@example.invalid
.lifecycle/af/bin/python -m airflow webserver --hostname 127.0.0.1 --port 8083
```

Команда `sync-perm` создаёт стандартные роли, включая Viewer. На стенде без планировщика в `/health` я проверяю состояние metadatabase. Поле scheduler может показывать unhealthy, поскольку задачи здесь выполняются вручную.

В [Airflow](http://127.0.0.1:8083/) открываю Grid для `tradeforge_intake` и `tradeforge_intake_c`. Сопоставляю задачи с файлами из шага 2. Для завершения локальных серверов использую Ctrl+C. Сохранённые ответы и базы не удаляю.

## 4. Диагностика

Если при локальном тесте HTTPX возвращает `InvalidURL: Invalid port` для `::1`, я проверяю формат списка исключений прокси. Для проверки только локального API временно задаю обе переменные в одном процессе. Пример для запущенного учебного сервиса из README

```sh
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost .venv/bin/python -c 'import httpx; print(httpx.get("http://127.0.0.1:8510/health").json())'
```


На [учебном API](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/apps/backend/intake_lab.py) я проверяю готовность через `GET /health`, фактическую версию через `GET /version`, затем выполняю [запрос из README](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md#4-запуск-api). Для расследования сохраняю request_id, время, версию, код ошибки и длительность без ключей, данных счёта и исходных пользовательских текстов.

| Наблюдение | Что я делаю |
|---|---|
| Две технические ошибки среди последних десяти | Проверяю `GET /monitor`, поле `investigate`, доступность endpoint, версию и трассу |
| 422 | Проверяю поле text, ограничения длины и отсутствие дополнительных полей |
| 503 или 504 | Проверяю готовность провайдера и таймаут. Выделяю технические отказы при анализе качества |
| Неуместный вопрос | Связываю `POST /feedback` с request_id и сверяю вопрос с критериями соответствующей серии |
| Передача поручения с отсутствующим обязательным объёмом | Приостанавливаю выпуск, воспроизвожу случай на копии и проверяю [возврат предыдущей версии](rollback.md) |

Учебный сервис хранит до 100 записей в памяти процесса. Монитор показывает последние десять. Перезапуск очищает эту историю. В [пяти проверках с имитатором](lifecycle-day/evidence/fixture-api.jsonl) и [трёх проверках с провайдером](lifecycle-day/evidence/live-api.jsonl) не было технических ошибок. Эти короткие проверки подтверждают работу маршрута API и не оценивают надёжность под нагрузкой.
