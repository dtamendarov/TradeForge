from packages.domain import Instrument, InstrumentId, InstrumentNotFound
from packages.trading_sdk import BrokerAdapter

_DEMO = Instrument(
    instrument_id=InstrumentId("demo-equity-01"),
    ticker="DEMO",
    name="Учебная компания",
    currency="RUB",
    lot_size=10,
)


_SECOND = Instrument(
    instrument_id=InstrumentId("demo-equity-02"),
    ticker="DEMO2",
    name="Вторая учебная компания",
    currency="RUB",
    lot_size=1,
)


class MockAdapter(BrokerAdapter):
    name = "mock"

    def is_ready(self) -> bool:
        return True

    def get_instrument(self, instrument_id: InstrumentId) -> Instrument:
        for instrument in (_DEMO, _SECOND):
            if instrument.instrument_id == instrument_id:
                return instrument
        raise InstrumentNotFound
