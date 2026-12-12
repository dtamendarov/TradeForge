from typing import NewType

from pydantic import BaseModel, ConfigDict, PositiveInt

InstrumentId = NewType("InstrumentId", str)


class Instrument(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    instrument_id: InstrumentId
    ticker: str
    name: str
    currency: str
    lot_size: PositiveInt


class InstrumentNotFound(Exception):
    pass


class AdapterUnavailable(Exception):
    pass
