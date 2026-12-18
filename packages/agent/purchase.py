"""Fully specified, one-off market purchase in the general account chat."""

import re

from .context import ROOT
from .contracts import Candidate

PURCHASE = re.compile(
    r"(?:(?:сделай|создай|подготовь|составь) поручение на покупку|купи) "
    r"(?P<count>[1-9][0-9]{0,8}) акци(?:ю|и|й|я) "
    r'(?P<share>[\w.-]+|«[\w .-]+»|"[\w .-]+") по рыночной цене[.!]?',
    re.IGNORECASE,
)


def market_purchase(ticker, lots):
    return Candidate(
        kind="CANDIDATE",
        title=f"Рыночная покупка {ticker}",
        description=f"После запуска однократно купить {ticker} по рынку. Объём задан в лотах.",
        message="Разовая покупка",
        source=(ROOT / "examples/market_purchase.py").read_text(encoding="utf8"),
        parameters={"lots": lots},
    )
