"""Only the injected TradeForge API client can perform operations."""

from pydantic_ai import Tool

DESCRIPTIONS = {
    "list_mandates": "Список поручений. Вызов без аргументов.",
    "get_mandate": "Прочитай поручение по mandate_id, например выбранную версию version=1.",
    "create_mandate": "Создай черновик сразу, даже без кода. Например title='Наблюдение', ticker='SBER'.",
    "create_version": "Получить или создать черновик для параметров по mandate_id.",
    "update_mandate": "Измени только переданные поля черновика по mandate_id. Например title='Наблюдение'.",
    "set_mandate_code": "Замени код целиком. Передай mandate_id и code с полным Python-классом.",
    "get_instrument": "Справка о бумаге, например ticker='SBER'.",
    "list_docs": "Список документов. Без аргументов.",
    "read_doc": "Текст документа, например doc_id='mandate_contract'.",
}


def tools(client, schemas, budget, results):
    def make(name):
        async def invoke(**kwargs):
            budget.use_tool(name, origin="model")
            response = await client.post("/api/v1/agent/tools/" + name, json=kwargs)
            data = response.json()
            if "ok" not in data:
                data = {"ok": False, "error": "Не удалось выполнить операцию."}
            results.append((name, data))
            return data

        schema = schemas[name].model_json_schema()
        if "params" in schema["properties"]:
            schema["properties"]["params"] = {"type": "object", "additionalProperties": True}
            schema.pop("$defs", None)
        return Tool.from_schema(invoke, name, DESCRIPTIONS[name], schema, sequential=True)

    return [make(n) for n in DESCRIPTIONS]
