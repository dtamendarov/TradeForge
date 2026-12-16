"""Only the built-in identifier can select this executor. No user code runs."""

from packages.domain.mandates import Definition, MandateState, Parameter, Problem

TEMPLATE = "limit_buy"


def definition(account, instrument, template=TEMPLATE, side="BUY", order_type="LIMIT"):
    single = template == "single_order"
    return Definition(
        template_id=template,
        side=side,
        order_type=order_type,
        account_id=account,
        instrument_id=instrument,
        name="Разовая заявка" if single else "Лимитная покупка",
        description=f"{side} · {order_type}"
        if single
        else "Одна заявка на покупку акций за рубли.",
        instruction=f"Отправить {side} {order_type} после подтверждения."
        if single
        else "Выставить одну лимитную заявку после подтверждения.",
        algorithm="Проверить цену и лоты. Отправить один раз. Сверять до завершения.",
        script=f"# Встроенный исполнитель {template}. Пользовательский код не запускается.",
        parameter_schema=[
            Parameter(
                key="price", name="Цена за акцию", type="decimal", unit="₽", minimum="0.000000001"
            ),
            Parameter(key="lots", name="Количество лотов", type="integer", unit="лотов", minimum=1),
        ][1 if order_type == "MARKET" else 0 :],
    )


class LimitRuntime:
    def prepare(self, version_id, parameters, initial):
        return MandateState(phase="limit_buy")

    def activate(self, version_id, parameters, snapshot):
        return snapshot

    def transfer(self, *args):
        raise Problem("INVALID_TRANSITION", "Сначала дождитесь завершения заявки.")

    def stop(self, version_id):
        return False

    def submit(self, session, client_id, parameters, units, side="BUY", order_type="LIMIT"):
        return session.place_order(
            client_id,
            side,
            parameters.get("price"),
            parameters["lots"],
            expected_units=units,
            order_type=order_type,
        )
