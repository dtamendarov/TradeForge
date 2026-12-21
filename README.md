# TradeForge · как агент понимает торговые поручения

Я разработал TradeForge, чтобы пользователь мог описать поручение обычными словами, проверить план и отдельно подтвердить запуск. В Студии пользователь выбирает бумагу. Для уже выбранной YDEX команда «Купи 5» означает покупку пяти лотов по рынку. Если пользователь написал только «Купи», агент должен спросить объём. Именно это решение я проверял на первом этапе работы агента — **Intake**.

**Вариант Б · внешняя LLM.** На 20 одинаковых запросах я получил 14 верных решений с инструкцией A, 16 с B и 19 с C. Несмотря на 95% у C, я сохранил на учебном стенде A. В одном случае C пропустила обязательный по исходным правилам вопрос. Кроме того, я уже знал ошибки на этих примерах, когда менял инструкцию.

[Быстрая проверка](docs/quick-check.md) · [Паспорт](project_passport.md) · [Наборы оценки](eval/README.md) · [Ошибки](reports/error_analysis.md) · [Пороги](reports/threshold_analysis.md) · [Контрольная выборка](reports/holdout_summary.md) · [Эксплуатация](docs/operations.md) · [Откат](docs/rollback.md) · [Руководство по приложению](docs/manual.md)

## Как устроен проект

В приложении агент уточняет условия, предлагает план и после согласования генерирует код поручения. Запуск требует отдельного подтверждения. Для эксперимента я изолировал [разбор запроса](packages/lifecycle/intake.py). На вход подал текст и [фиксированный снимок YDEX из Sandbox](docs/lifecycle-day/sandbox.json). Проверял, можно ли передать инструкцию дальше (`ROUTE`) или нужно задать вопрос (`CLARIFY`). На этом измерение заканчивалось. Заявки брокеру не отправлялись.

Я использовал одну модель `qwen3.6-27b` в режиме `agent_v3` и менял инструкцию. В MLflow я записывал параметры, метрики и файлы экспериментов. Airflow проверял сохранённые результаты и решал, можно ли зарегистрировать версию. В реестре хранится комплект инструкций и настроек. Веса модели остаются у поставщика.

## 1. Чистое окружение

Команды ниже я выполняю из корня проекта в Bash или Zsh на macOS. Нужны Git и Python 3.12. Для первого скачивания зависимостей требуется сеть. Для пересчёта результатов ключи брокера и модели не нужны. Для запуска полной Студии использую Docker Desktop с Compose v2. На компьютере с ограниченной памятью запускаю компоненты по очереди. Отдельный GPU для проверки не требуется. Проверяемая ветка — `dev`.

```sh
git clone --branch dev https://github.com/dtamendarov/TradeForge.git
cd TradeForge
python3.12 -m venv .lifecycle/bootstrap
.lifecycle/bootstrap/bin/python -m pip install uv==0.9.18
.lifecycle/bootstrap/bin/uv sync --locked --python 3.12
```

Если проект уже открыт в настроенном окружении, я начинаю с раздела 2. Для воспроизведения беру копию, содержащую [ответы A и B](docs/lifecycle-day/evidence/intake20/) и [ответы C](docs/lifecycle-day/evidence/intakeC/).

## 2. Эксперименты и MLflow

На [первых 12 запросах](reports/initial_study.md) A и B получили 12/12. Я расширил проверку до 20 сценариев, добавив продажи, ценовые условия, свечи, проценты и зависимые выходы. Каждый сценарий начинал в новом диалоге. Версию C проверил дополнительно на десяти новых запросах.

| Инструкция | Что я проверял | Верно | Лишние вопросы | Ложные переходы |
|---|---|---:|---:|---:|
| [A](packages/agent/prompts/intake.md) | Исходное поведение | 14/20 (70%) | 11 | 0 |
| [B](packages/agent/prompts/intake-extra.md) | Проверка параметров и пример уточнения | 16/20 (80%) | 7 | 1 |
| [C](packages/lifecycle/intake-c.md) | Значения по умолчанию и правила для условных поручений | 19/20 (95%) | 0 | 1 |

[Сравнение по каждому вопросу](docs/lifecycle-day/evidence/intakeC/comparison.csv) · [Эксперимент A/B](docs/lifecycle-day/results-v2.md) · [Эксперимент C](docs/lifecycle-day/results-c.md)

В MLflow я разделил серии по экспериментам. В `tradeforge-intake-v2` сравниваю `intake20-A` и `intake20-B`. В `tradeforge-intake-c` открываю `intakeC-dev` и `intakeC-holdout`. Сначала смотрю на `accuracy`, `false_routes` и `passed`, затем проверяю исходные ответы в артефактах. Статус `FINISHED` означает, что запись результата завершилась. Разрешение на выпуск показывает решение проверки качества.

[Как открыть интерфейсы и записать результаты в чистую базу](docs/operations.md). Для проверки чисел без MLflow достаточно следующего раздела.

## 3. Проверка качества и решение о выпуске

Я пересчитываю решения по сохранённым ответам и разметке. Команды записывают результат в отдельные каталоги. Для v1 ожидаю код 0. Для двух последующих серий ожидаю код 3, которым оценщик обозначает отказ в допуске.

```sh
(
  set -e
  data=docs/lifecycle-day/evidence
  out=.lifecycle/replay
  .venv/bin/python -m packages.lifecycle.gate "$data/intake01" "$out/intake01"
  cmp "$data/intake01/gate.json" "$out/intake01/gate.json"
  for batch in intake20 intakeC; do
    scorer=packages.lifecycle.gate
    if [ "$batch" = intakeC ]; then scorer=packages.lifecycle.gate_c; fi
    gate_code=0
    .venv/bin/python -m "$scorer" "$data/$batch" "$out/$batch" || gate_code=$?
    test "$gate_code" -eq 3
    cmp "$data/$batch/gate.json" "$out/$batch/gate.json"
  done
  echo "Все три решения совпали с сохранёнными"
)
```

На v2 я требовал минимум 17/20 верных решений, 7/9 полных инструкций, 2/2 защитных проверок и ноль ложных переходов или нарушений. В V208 исходный критерий требовал выяснить источник котировки. После анализа я признал переход к планированию допустимым. Чтобы сохранить историю эксперимента, оставил исходные оценки. [Как это повлияло на решение](reports/threshold_analysis.md).

## 4. Запуск API

Для автономной проверки я использую [учебный FastAPI](apps/backend/intake_lab.py) с имитатором модели. Он изолирован от торговых операций. В первом терминале запускаю процесс на свободном порту 8510.

```sh
TF_INTAKE_LAB=fixture .venv/bin/python -m uvicorn apps.backend.main:create_app --factory --host 127.0.0.1 --port 8510
```

Во втором терминале проверяю готовность, версию, ответ и запись запроса в мониторинге.

```sh
curl -fsS http://127.0.0.1:8510/health
curl -fsS http://127.0.0.1:8510/version
curl -fsS http://127.0.0.1:8510/ask -H 'Content-Type: application/json' -d '{"text":"Купи один лот по рынку при старте"}'
curl -fsS http://127.0.0.1:8510/monitor
```

Ожидаю `READY`, источник `fixture`, вариант A и решение `ROUTE`. В ответе `POST /ask` проверяю `answer.kind`, `answer.intent`, `request_id`, `variant` и `prompt_hash`. Вход — JSON с одним полем `text` (1–4096 символов). Пустой текст возвращает HTTP 422 до обращения к модели. Через [Swagger UI](http://127.0.0.1:8510/docs) можно повторить запрос. Для сборки и проверки учебного контейнера использую [Docker smoke-test](docs/rollback.md#2-репетиция-a--b--a-без-брокера). Для запуска всей Студии с Docker Compose использую [руководство](docs/manual.md#запуск-из-чистой-копии).

## 5. Airflow

[Основной DAG](dags/tradeforge_intake.py) и [отдельный DAG для C](dags/tradeforge_intake_c.py) запускаю вручную по готовым наборам. Запросы к модели выполняются до запуска DAG. При повторной оценке токены модели не расходуются.

| Шаг | Что я проверяю |
|---|---|
| `prepare` | Все пары версий и запросов на месте, контрольные суммы совпадают |
| `evaluate` | Оценки пересчитаны, метрики и артефакты записаны в MLflow |
| `validate` | Выполнены все обязательные условия допуска |
| `publish` | Допущенный комплект зарегистрирован в соответствующем реестре |

[На синтетических данных](docs/lifecycle-day/evidence/dags/eval20fixture.json) я проверил успешный путь. В реальных сериях [A/B](docs/lifecycle-day/evidence/dags/eval20auto.json) и [C](docs/lifecycle-day/evidence/dags/evalC01.json) шаг `validate` завершился отказом, а `publish` получил `upstream_failed`. [Команды для повторения всех трёх запусков](docs/operations.md#2-запуски-airflow).

## 6. CI, диагностика и завершение

При push и pull request в [GitHub Actions](.github/workflows/ci.yml) я проверяю сохранённую серию v1, отдельный допуск B и отказ B при допустимой A. Второе задание проверяет SDK, стиль кода, контейнеры и тесты приложения. Для локальной проверки v1, v2 и C после [подготовки окружений](docs/operations.md) выполняю

```sh
.venv/bin/python -m pytest -q tests/test_lifecycle*.py tests/test_intake*.py
TF_INTAKE_LAB=fixture .venv/bin/python - < scripts/lifecycle_smoke.py
```

Первой командой я запускаю тесты жизненного цикла. Второй проверяю переход A → B → A на имитаторе. Без отдельного окружения MLflow часть тестов может быть пропущена. [Порядок отката](docs/rollback.md) и [проверка после сбоя](docs/operations.md#4-диагностика) описаны отдельно.

Локальные процессы останавливаю через Ctrl+C в их терминалах. Если запускал Студию через Compose, выполняю `docker compose down`. Для продолжения работы сохраняю базы и артефакты экспериментов.

### License

Copyright © 2026 Dmitri Tamendarov. All rights reserved.

TradeForge is proprietary and confidential software.
Unauthorized use, modification, reproduction, or distribution
is prohibited.

See the [LICENSE](LICENSE) file for details.
