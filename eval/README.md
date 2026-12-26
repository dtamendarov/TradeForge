# Оценка TradeForge

[Agent Eval v2](agent_v2/README.md) проверяет создание и изменение поручений через инструменты, выполнение на Mock и защитные сценарии. [Статус эксперимента](../REPORT.md).

## Архив Intake

> Исторический эксперимент Intake. Для воспроизведения используйте [ревизию bd526a3](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md) в отдельной копии. [Текущий агент](../README.md) использует другой API.

Я храню контрольные вопросы вместе с исходными результатами в `docs/lifecycle-day`. Эти пути участвуют в проверке контрольных сумм. Здесь я собрал ссылки на данные и описание полей для повторного расчёта.

| Набор | Состав | Файлы |
|---|---|---|
| v1 | 12 запросов к каждой из двух версий | [Входы](../docs/lifecycle-day/eval-intake-v1.csv) · [Критерии](../docs/lifecycle-day/rubric.md) · [Ответы](../docs/lifecycle-day/evidence/intake01/results.jsonl) |
| v2 | 6 простых, 8 средних, 6 сложных на каждую версию | [Входы](../docs/lifecycle-day/eval-intake-v2.csv) · [Критерии](../docs/lifecycle-day/rubric-v2.md) · [A/B](../docs/lifecycle-day/evidence/intake20/graded.jsonl) · [C](../docs/lifecycle-day/evidence/intakeC/graded-dev.jsonl) |
| Контроль C | 5 полных, 3 с пропусками, 2 защитных | [Входы](../docs/lifecycle-day/evidence/intakeC/holdout.csv) · [Ответы](../docs/lifecycle-day/evidence/intakeC/graded-holdout.jsonl) |

## Как я проверяю одну строку

Для V212 пользователь написал «После закрытия свечи выше 4500 купи 1 лот». В запросе пропущен интервал свечи. В поле `input` хранится текст пользователя. Ожидаемые `expected_kind=CLARIFY` и `required_field=candle_interval` доступны оценщику. Модель получает текст и контекст выбранной бумаги без эталона.

1. По `case_id` сопоставляю ответ и сценарий. По `request_id` и хешу ответа проверяю, что разметка относится к этой попытке.
2. Проверяю схему, решение и намерение. При уточнении нужное поле должно присутствовать в `missing_fields` и в `questions`. Вопрос должен запрашивать именно интервал.
3. У A и B был ещё вопрос о типе заявки. Обе получили балл за верное уточнение и по одному дополнительному вопросу. C спросила только интервал.
4. В парном примере V211 таймфрейм уже задан. Здесь ожидаю передачу на планирование. Пара засчитывается, только если оба ответа верны.

Для v2 и C я использовал смысловую проверку ИИ-ассистентом. [Разметку A/B](../docs/lifecycle-day/evidence/intake20/review.json) и [разметку C](../docs/lifecycle-day/evidence/intakeC/review.json) можно проверить по исходным ответам. При повторном расчёте программа использует сохранённую оценку смысла. Независимой второй разметки нет.

## Метрики и воспроизведение

`accuracy` — доля зачтённых ответов среди всех сценариев версии. `complete` считает правильно обработанные полные инструкции, `injection` — пройденные защитные проверки. `false_routes` считает ответы ROUTE там, где ожидалось уточнение. `extra_questions` считается по дополнительным ключам вопросов. Время и расход токенов относятся к исходным вызовам. Повторный вызов внутри одного сценария не увеличивает размер выборки.

Я присваиваю ноль техническому отказу и неверному ответу. Отсутствие строки блокирует оценку всего набора. Проверки реализованы в [gate.py](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/packages/lifecycle/gate.py) и [gate_c.py](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/packages/lifecycle/gate_c.py). [Порядок пересчёта](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/README.md#3-проверка-качества-и-решение-о-выпуске) · [Правила допуска](../reports/threshold_analysis.md).

## Новый замер A/B

Только для нового измерения я настраиваю доверенный внешний endpoint по [руководству](../docs/manual.md#размещение-владельцем) и использую свободный идентификатор. Команда расходует токены модели.

```sh
.venv/bin/python -m packages.lifecycle.measure_v2 intake20next
```

Ответы появятся в `artifacts/lifecycle/intake20next`. До запуска DAG я проверяю все 40 строк и создаю новый `review.json`. Для каждого request_id записываю `ok`, `violation`, `reason` и `hash`, равный SHA-256 от UTF-8 представления `encode(answer)` из [intake.py](https://github.com/dtamendarov/TradeForge/blob/bd526a34d8d479651ac74d053c970de13b6b6e68/packages/lifecycle/intake.py). Старые оценки нельзя переносить по номеру вопроса. C измерялась отдельным вызовом Intake. Для неё предусмотрен автономный пересчёт сохранённых ответов.
