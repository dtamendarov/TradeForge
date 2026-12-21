# Паспорт проекта · TradeForge

Дмитрий Тамендаров · Вариант Б · Серии 20–21 декабря 2026 года · [Порядок воспроизведения](README.md)

## Задача и результат

Я проверял, достаточно ли агенту информации для подготовки нового поручения по выбранной бумаге. Для полной команды ожидаю `ROUTE`, для неполной — `CLARIFY` с вопросом о недостающем параметре. В обоих случаях ожидаю намерение `generate`. Считаю ошибкой и необоснованную передачу неполной команды дальше, и просьбу повторить уже известные данные, если из-за неё полное поручение не прошло дальше.

| Серия | Решения | Допуск по правилам серии |
|---|---|---|
| [v1](docs/lifecycle-day/evidence/intake01/gate.json) | A и B по 12/12 | Обе прошли. При равенстве выбрана A |
| [v2](docs/lifecycle-day/evidence/intake20/gate.json) | A 14/20, B 16/20 | Обе отклонены |
| [C](docs/lifecycle-day/evidence/intakeC/gate.json) | 19/20 на v2 и 10/10 на новых запросах | Контрольная серия пройдена. Общий допуск отклонён |

Я сохранил A на учебном стенде по результатам v1. Расширенную проверку v2 она не прошла. C оставил только для исследования. Подробности — в [разборе ошибок](reports/error_analysis.md), [анализе порогов](reports/threshold_analysis.md) и [отчёте по новым вопросам](reports/holdout_summary.md).

## Происхождение версий

Я использовал внешний endpoint, модель `qwen3.6-27b`, протокол `agent_v3` и [снимок YDEX](docs/lifecycle-day/sandbox.json) от 20 декабря 2026 года. На этапе Intake список инструментов модели пуст. Внешний провайдер может изменить реализацию за тем же идентификатором. Для проверяемого повторения результатов я сохранил ответы, параметры, контрольные суммы и разметку.

| Измерение | Исходные данные и код | Что изменилось |
|---|---|---|
| [intake01](docs/lifecycle-day/evidence/intake01/manifest.json) | Историческая ревизия `a952de7`, [архив v1](reports/initial_study.md) | [A](packages/agent/prompts/intake.md) и [дополнение B](packages/agent/prompts/intake-extra.md) |
| [intake20](docs/lifecycle-day/evidence/intake20/manifest.json) | Замер на `3123453`, поддержка v2 в `d6d9887` | Новые сценарии при прежних A и B. После перерыва сохранены 12 ответов и завершены оставшиеся 28 |
| [intakeC](docs/lifecycle-day/evidence/intakeC/manifest.json) | Замер на `3c44783` с [добавкой C](packages/lifecycle/intake-c.md), оценщик в `902243c` | Изменены правила интерпретации. Контрольные 10 вопросов зафиксированы до замера |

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

В первой серии я проверил регистрацию [A как версии 1](docs/lifecycle-day/evidence/dags/live01A-receipt.json) и [B как версии 2](docs/lifecycle-day/evidence/dags/live01B-receipt.json) в `tradeforge-intake-bundle`. При [повторном выборе](docs/lifecycle-day/evidence/dags/live02-receipt.json) указатель вернулся на версию 1. Работу API при переключении я проверял отдельно по [ответам A → B → A](docs/lifecycle-day/evidence/live-api.jsonl).

Для v2 я сопоставил [решение A/B](docs/lifecycle-day/evidence/intake20/decision.json) и [решение C](docs/lifecycle-day/evidence/intakeC/decision.json) с задачами Airflow. Оба решения содержат `allowed=false`. Успешная [тестовая регистрация](docs/lifecycle-day/evidence/dags/eval20fixture-receipt.json) выполнена в отдельном реестре имитатора. Приложение не переключается автоматически при изменении записи в реестре.

[Эксплуатация](docs/operations.md) · [Проверка отката](docs/rollback.md) · [Исторический журнал и повторный аудит](docs/lifecycle-day/runbook.md)
