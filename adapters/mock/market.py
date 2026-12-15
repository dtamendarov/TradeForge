"""Deterministic synthetic exchange. Only an explicit clock pulse advances the feed."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from packages.domain import SDKError
from packages.domain.trading import SECONDS, Candle, MarketPacket, Quote


def candle(instrument, interval, start, prices, lots, closed):
    if not instrument.lot_size:
        raise SDKError("INVALID_MARKET_DATA")
    return Candle(
        instrument_id=instrument.instrument_id,
        interval=interval,
        start=start,
        end=start + timedelta(seconds=SECONDS[interval]),
        open=Decimal(prices[0]),
        high=Decimal(prices[1]),
        low=Decimal(prices[2]),
        close=Decimal(prices[3]),
        volume_units=lots * instrument.lot_size,
        closed=closed,
    )


class SyntheticFeed:
    def __init__(self):
        self.at = None

    @staticmethod
    def price(iid, second):
        return Decimal(310 if iid.endswith("01") else 125) + Decimal(second % 97) / 100

    def quote(self, iid):
        return Quote(
            instrument_id=iid,
            price=self.price(iid, int(self.at.timestamp())),
            currency="RUB",
            occurred_at=self.at,
            received_at=self.at,
        )

    def bar(self, instrument, interval, second):
        duration = SECONDS[interval]
        last = min(second + duration - 1, int(self.at.timestamp()))
        iid = instrument.instrument_id
        a = self.price(iid, second)
        b = self.price(iid, last)
        wrapped = second // 97 != last // 97
        return candle(
            instrument,
            interval,
            datetime.fromtimestamp(second, UTC),
            [a, self.price(iid, 96) if wrapped else b, self.price(iid, 0) if wrapped else a, b],
            last - second + 1,
            second + duration <= self.at.timestamp(),
        )

    def history(self, instrument, interval, start, end):
        step = SECONDS[interval]
        first = int(start.timestamp()) // step * step
        stop = min(int(end.timestamp()) + 1, int(self.at.timestamp()) + 1)
        if stop - first > step * 5001:
            raise SDKError("INVALID_TIME_RANGE")
        return [
            bar
            for t in range(first, stop, step)
            if start <= (bar := self.bar(instrument, interval, t)).start < end
        ]

    def pump(self, instant, streams, lookup):
        instant = instant.replace(microsecond=0)
        if self.at == instant:
            return
        self.at = instant
        for stream, send in streams:
            if stream.account_id is not None or stream.interval == "1H":
                continue
            if stream.interval:
                step = SECONDS[stream.interval]
                second = int(instant.timestamp()) // step * step
                value = self.bar(lookup(stream.instrument_id), stream.interval, second)
            else:
                value = self.quote(stream.instrument_id)
            send(MarketPacket(data=value, occurred_at=instant, received_at=instant))
