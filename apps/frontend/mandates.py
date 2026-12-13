ACCOUNTS = ["demo-account-01", "demo-account-02"]
INSTRUMENTS = ["demo-equity-01", "demo-equity-02"]
TEMPLATE = {
    "name": "Наращивание позиции",
    "description": "Покупки по мере роста цены с плавающим стопом.",
    "instruction": "Открыть позицию по 310, увеличивать её с заданным шагом и отслеживать стоп.",
    "algorithm": "Открыть исходную позицию по цене входа.\nПри росте цены рассчитать следующий уровень от последней покупки с учётом шага.\nПеремещать уровень стопа вслед за максимумом цены закрытия.\nПри достижении уровня стопа завершить наращивание позиции.",
    "script": "# Учебный пример. Текст хранится без исполнения.\nnext_buy = last_buy * (1 + step / 100)\nstop_level = max_close * (1 - stop / 100)",
    "parameter_schema": [
        {
            "key": key,
            "name": label,
            "unit": "%",
            "type": "percent",
            "required": True,
            "minimum": "0.01",
            "maximum": "20",
            "default": default,
        }
        for key, label, default in [("step", "Шаг покупки", "0.5"), ("stop", "Отступ стопа", "1")]
    ],
    "state_schema": {
        "last_buy": "310.00",
        "max_close": "310.00",
        "next_buy": "0.00",
        "stop_level": "0.00",
    },
    "subscription_schema": [],
}
LABELS = {
    "last_buy": "Последняя покупка",
    "max_close": "Максимум закрытия",
    "next_buy": "Следующая покупка",
    "stop_level": "Уровень стопа",
}
