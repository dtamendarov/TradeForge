"""Only the built-in identifier can select this executor. No user code runs."""

from packages.domain.mandates import Definition, MandateState, Parameter, Problem

TEMPLATE = "limit_buy"


def definition(account, instrument):
    return Definition(
        template_id=TEMPLATE,
        account_id=account,
        instrument_id=instrument,
        name="Лимитная покупка",
        description="Одна заявка на покупку акций за рубли.",
        instruction="Выставить одну лимитную заявку после подтверждения.",
        algorithm="Проверить цену и лоты. Отправить один раз. Сверять до завершения.",
        script="# Встроенный исполнитель limit_buy. Пользовательский код не запускается.",
        parameter_schema=[
            Parameter(
                key="price", name="Цена за акцию", type="decimal", unit="₽", minimum="0.000000001"
            ),
            Parameter(key="lots", name="Количество лотов", type="integer", unit="лотов", minimum=1),
        ],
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

    def submit(self, session, client_id, parameters, units):
        return session.place_order(
            client_id, "BUY", parameters["price"], parameters["lots"], expected_units=units
        )
