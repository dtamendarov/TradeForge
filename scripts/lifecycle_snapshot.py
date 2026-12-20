"""Read-only, explicitly Sandbox. No account data."""

import json
from datetime import UTC, datetime
from pathlib import Path

from fastapi.encoders import jsonable_encoder

from adapters.t_invest import TInvest


def main():
    token = next(
        l.split("=", 1)[1].strip().strip('"')
        for l in Path(".env").read_text().splitlines()
        if l.startswith("TINVEST_SANDBOX_TOKEN=")
    )
    b = TInvest(True, token)
    try:
        rows = [x for x in b.search("YDEX") if x["ticker"] == "YDEX" and x["venue"] == "TQBR"]
        [r] = rows
        i = b.get_instrument(r["instrument_id"])
        data = {
            "utc": datetime.now(UTC).isoformat(),
            "address": b.address,
            "instrument": jsonable_encoder(i),
            "capabilities": jsonable_encoder(b.get_capabilities()),
        }
        print(json.dumps(data, ensure_ascii=False, sort_keys=True))
    finally:
        b.close()


if __name__ == "__main__":
    main()
