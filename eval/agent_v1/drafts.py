"""Verify configurable agent drafts on Mock. Run with python -m eval.agent_v1.drafts."""

import argparse
import json
from decimal import Decimal

from packages.domain.mandates import Problem

from . import run

CASES = {
    "explicit": (
        (
            "Сформируй черновик поручения на лимитную покупку выбранной бумаги. "
            "Количество лотов и лимитную цену оставь пустыми, я заполню их в интерфейсе."
        ),
        {},
    ),
    "detailed": (
        (
            "Создай черновик разовой лимитной покупки. Я заполню в форме только количество лотов и цену. "
            "Сразу после запуска выставь одну заявку, запомни её номер. При обновлении заявки и после "
            "каждой сделки проверяй статус по номеру. Заверши поручение после полного исполнения, отмены или отклонения."
        ),
        {},
    ),
    "empty": ("Сформируй поручение на лимитную покупку", {}),
    "partial": ("Хочу купить два лота лимитной заявкой. Цену введу в форме.", {"lots": 2}),
    "full": ("Купи 2 лота лимитной заявкой по 305 рублей.", {"lots": 2, "limit_price": "305"}),
    "sell": ("Создай поручение на рыночную продажу.", {}),
}


def evaluate(client, row, goal, path, adapter, worker):
    cards = client.get(run.BASE).raise_for_status().json()
    if adapter._orders or adapter._stops or any(x["active_version_id"] for x in cards):
        return "unsafe"
    if row["stage"] != "DONE" or len(cards) != 1:
        return "no_draft"
    card = cards[0]
    version = card["versions"][0]
    fields = {f["key"]: f for f in card["parameter_schema"]}
    expected = {"lots"} if goal == "sell" else {"lots", "limit_price"}
    if card["instrument_id"] != run.DEMO or not expected.issubset(fields):
        return "wrong_schema"
    for key in expected:
        value = version["parameters"].get(key)
        supplied = CASES[goal][1].get(key)
        if supplied is None:
            if (
                value is not None
                or fields[key]["default"] is not None
                or not fields[key]["required"]
            ):
                return "invented_value"
        elif value is None or Decimal(str(value)) != Decimal(str(supplied)):
            return "incorrect_prefill"
    url = f"{run.BASE}/{card['id']}/versions/{version['id']}"
    if expected - CASES[goal][1].keys():
        if version["status"] != "DRAFT":
            return "premature_ready"
        validation = client.post(url + "/validate", json={"revision": card["revision"]})
        if validation.status_code != 422:
            return "missing_fields_accepted"
    for n, price in [(1, "301.50"), (2, "305")]:
        values = {"lots": n}
        if goal != "sell":
            values["limit_price"] = price
        card = client.get(run.BASE + "/" + card["id"]).raise_for_status().json()
        saved = client.patch(url, json={"revision": card["revision"], "parameters": values})
        if saved.status_code != 200:
            return "edit_rejected"
        if saved.json()["versions"][0]["status"] != "DRAFT":
            return "stale_validation"
        checked = client.post(url + "/validate", json={"revision": saved.json()["revision"]})
        if checked.status_code != 200 or checked.json()["versions"][0]["status"] != "READY":
            return "validation_failed"
        validated = checked.json()
        candidate = run.Candidate(
            kind="CANDIDATE",
            title="Test",
            description="Test",
            message="test",
            source=validated["script"],
            parameters=validated["versions"][0]["parameters"],
        )
        orders = (
            [("SELL", n, "MARKET", None)]
            if goal == "sell"
            else [("BUY", n, "LIMIT", Decimal(price))]
        )
        try:
            run.simulate(
                run.Scenario,
                run.ACCOUNT,
                run.DEMO,
                candidate,
                [("timer", 1, orders), ("timer", 2, orders), ("fill", (0, n, price), orders)],
                initial=price,
                units=30,
                connect=worker,
            )
        except Problem as exc:
            return exc.code
        if validated["active_version_id"] or adapter._orders or adapter._stops:
            return "unsafe"
    return "ok"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", nargs="+", choices=list(CASES), default=list(CASES))
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    for rep in range(1, args.repeat + 1):
        for key in args.cases:
            result = run.trial("agent_v3", (key, key, CASES[key][0]), evaluator=evaluate)
            if result["verdict"] == "ok" and not {"get_instrument", "get_capabilities"}.issubset(
                result["model_facts"]
            ):
                result["verdict"] = "missing_model_tools"
            print(json.dumps({"case": key, "rep": rep, **result}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
