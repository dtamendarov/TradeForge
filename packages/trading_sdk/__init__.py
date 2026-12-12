from typing import Protocol

from packages.domain import Instrument, InstrumentId


class BrokerAdapter(Protocol):
    @property
    def name(self) -> str: ...

    def is_ready(self) -> bool: ...

    def get_instrument(self, instrument_id: InstrumentId) -> Instrument:
        """Raise InstrumentNotFound or AdapterUnavailable on failure."""
        ...


class TradingSDK:
    def __init__(self, adapter: BrokerAdapter):
        self._adapter = adapter

    def get_instrument(self, instrument_id: InstrumentId) -> Instrument:
        return self._adapter.get_instrument(instrument_id)
