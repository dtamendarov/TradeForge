from packages.domain import Instrument, InstrumentId, InstrumentNotFound
from packages.trading_sdk import BrokerAdapter

_DEMO = Instrument(
    instrument_id=InstrumentId("demo-equity-01"),
    ticker="DEMO",
    name="Учебная компания",
    currency="RUB",
    lot_size=10,
)


class MockAdapter(BrokerAdapter):
    name = "mock"

    def is_ready(self) -> bool:
        return True

    def get_instrument(self, instrument_id: InstrumentId) -> Instrument:
        if instrument_id != _DEMO.instrument_id:
            raise InstrumentNotFound
        return _DEMO
