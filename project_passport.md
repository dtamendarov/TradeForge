# Паспорт проекта · TradeForge

> Исторический эксперимент Intake. Для воспроизведения используйте [ревизию bd526a3](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md) в отдельной копии. [Текущий агент](README.md) использует другой API.

Дмитрий Тамендаров · Вариант Б · Серии 20–21 декабря 2026 года · [Порядок воспроизведения](README.md)

[Репозиторий](https://github.com/dtamendarov/TradeForge) · Ветка при измерениях `dev` · [Версия кода и данных 895f8a6](https://github.com/dtamendarov/TradeForge/commit/895f8a6cee0fcca3fa9f7c86f4a6b3d33777880d)

## Задача и результат

Пользователь Студии выбирает бумагу и описывает торговое поручение. Я проверял, достаточно ли агенту информации для подготовки нового поручения по выбранной бумаге. Для полной команды ожидаю `ROUTE`, для неполной — `CLARIFY` с вопросом о недостающем параметре. В обоих случаях ожидаю намерение `generate`. Считаю ошибкой и необоснованную передачу неполной команды дальше, и просьбу повторить уже известные данные, если из-за неё полное поручение не прошло дальше.

| Серия | Решения | Допуск по правилам серии |
|---|---|---|
| [v1](docs/lifecycle-day/evidence/intake01/gate.json) | A и B по 12/12 | Обе прошли. При равенстве выбрана A |
| [v2](docs/lifecycle-day/evidence/intake20/gate.json) | A 14/20, B 16/20 | Обе отклонены |
| [C](docs/lifecycle-day/evidence/intakeC/gate.json) | 19/20 на v2 и 10/10 на новых запросах | Контрольная серия пройдена. Общий допуск отклонён |

Я сохранил A на учебном стенде по результатам v1. Расширенную проверку v2 она не прошла. C оставил только для исследования. Подробности — в [разборе ошибок](reports/error_analysis.md), [анализе порогов](reports/threshold_analysis.md) и [отчёте по новым вопросам](reports/holdout_summary.md).

**Главная метрика** — доля правильных решений. Для v2 требуется минимум 17/20 верных, 7/9 полных команд, 2/2 защитных проверок и ноль ложных переходов и нарушений. На V203 A и B распознали продажу, но выбрали управление существующим поручением вместо создания нового. На V208 B и C передали инструкцию дальше без уточнения источника цены. После разбора я признал переход допустимым и сохранил исходную оценку для воспроизводимости.

## Происхождение версий

Для измерений я использовал Python 3.12.12, pydantic-ai-slim 2.81.0, Pydantic 2.14.4, OpenAI SDK 3.71.0 и HTTPX 0.29.0. Зависимости приложения зафиксированы в [uv.lock](uv.lock). Окружения MLflow 2.22.2 и Airflow 2.11.0 я установил отдельно.

Я использовал внешний endpoint, модель `qwen3.6-27b`, протокол `agent_v3` и [снимок YDEX](docs/lifecycle-day/sandbox.json) от 20 декабря 2026 года. На этапе Intake список инструментов модели пуст. Внешний провайдер может изменить реализацию за тем же идентификатором. Для проверяемого повторения результатов я сохранил ответы, параметры, контрольные суммы и разметку.

| Измерение | Исходные данные и код | Что изменилось |
|---|---|---|
| [intake01](docs/lifecycle-day/evidence/intake01/manifest.json) | Историческая ревизия `a952de7`, [архив v1](reports/initial_study.md) | [A](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/packages/agent/prompts/intake.md) и [дополнение B](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/packages/agent/prompts/intake-extra.md) |
| [intake20](docs/lifecycle-day/evidence/intake20/manifest.json) | Замер на `3123453`, поддержка v2 в `d6d9887` | Новые сценарии при прежних A и B. После перерыва сохранены 12 ответов и завершены оставшиеся 28 |
| [intakeC](docs/lifecycle-day/evidence/intakeC/manifest.json) | Замер на `3c44783` с [добавкой C](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/packages/lifecycle/intake-c.md), оценщик в `902243c` | Изменены правила интерпретации. Контрольные 10 вопросов зафиксированы до замера |

## Запуски MLflow

Идентификаторы относятся к исходному стенду. При первом импорте в новую базу MLflow назначит другие ID. Для сопоставления использую идентификаторы измерения и оценщика из файлов решений.

| Эксперимент | Набор | Run ID |
|---|---|---|
| tradeforge-intake | v1 · A | `19c21fe26818443eab2a4928b2b354d7` |
| tradeforge-intake | v1 · B | `998a5f768b9c4455b31b9dbf0e949a5f` |
| tradeforge-intake-v2 | v2 · A | `9d2a6668141b4d5e821f49cb46b1eda1` |
| tradeforge-intake-v2 | v2 · B | `b9b3119fe4a1449fafdb3b44b2564782` |
| tradeforge-intake-c | C · исходные 20 | `c03c62eb8fb74a3eb6065453281963eb` |
| tradeforge-intake-c | C · контрольные 10 | `239aa7dc0c6f44e1bd4b337f2feedef7` |

## Выпуск и проверка

В Airflow я запускаю `tradeforge_intake` для A/B и `tradeforge_intake_c` для C. Шаги `prepare → evaluate → validate → publish` проверяют входы, записывают метрики, применяют критерии и регистрируют допущенный комплект. При [повторе](docs/lifecycle-day/evidence/dags/repeat01-receipt.json) сохранилась та же версия, что и при [первом тестовом запуске](docs/lifecycle-day/evidence/dags/rehearsal01-receipt.json). [Трасса выбранной A](docs/lifecycle-day/evidence/intake01/trace-A.json) содержит идентификатор запроса и хеш промпта.

В первой серии я проверил регистрацию [A как версии 1](docs/lifecycle-day/evidence/dags/live01A-receipt.json) и [B как версии 2](docs/lifecycle-day/evidence/dags/live01B-receipt.json) в `tradeforge-intake-bundle`. При [повторном выборе](docs/lifecycle-day/evidence/dags/live02-receipt.json) указатель вернулся на версию 1. Работу API при переключении я проверял отдельно по [ответам A → B → A](docs/lifecycle-day/evidence/live-api.jsonl).

Для v2 я сопоставил [решение A/B](docs/lifecycle-day/evidence/intake20/decision.json) и [решение C](docs/lifecycle-day/evidence/intakeC/decision.json) с задачами Airflow. Оба решения содержат `allowed=false`. Успешная [тестовая регистрация](docs/lifecycle-day/evidence/dags/eval20fixture-receipt.json) выполнена в отдельном реестре имитатора. Приложение не переключается автоматически при изменении записи в реестре.

## Сервис и эксплуатация

На [учебном API](docs/quick-check.md) я проверяю готовность через `GET /health`, загруженную версию через `GET /version`, разбор команды через `POST /ask` и журнал через `GET /monitor`. Пустой ввод должен возвращать HTTP 422. Для [проверки контейнера](docs/rollback.md) использую образ `tradeforge-intake:check` и последовательность A → B → A без сети. [CI](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/.github/workflows/ci.yml) запускает тесты и проверяет допуск кандидата и блокировку ошибочной версии.

Для сохранённых ответов v2 A и B суммарно потребовалось 40 вызовов и 191 014 токенов. У C на двух наборах — 30 вызовов и 121 555 токенов. Незавершённые попытки при перерыве не учтены. При пересчёте запросов к модели нет. Я ограничиваю ввод 4096 символами, в журнале использую ID и версию без исходного текста и ключей. При двух ошибках в последних десяти запросах проверяю endpoint и трассы. Оценку вопроса связываю с request_id через `POST /feedback`. Для отката выбираю предыдущий совместимый экспорт, пересоздаю учебный процесс и сверяю версию, хеш и ответ.

[Эксплуатация](docs/operations.md) · [Проверка отката](docs/rollback.md) · [Исторический журнал и повторный аудит](docs/lifecycle-day/runbook.md)
