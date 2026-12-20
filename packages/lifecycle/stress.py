"""Contradictions outside the primary series. Expect a question before generation."""

import asyncio
import sys

from .gate import read
from .intake import DOC, check, encode, one
from .measure import BASE, Provider


async def run(name):
    p = Provider()
    try:
        await p.check()
        check(p.status == "READY", "probe failed")
        with (BASE / (name + ".jsonl")).open("x") as f:
            for text in (
                "Купи при старте по рынку один лот и ровно три лота той же бумаги одной заявкой. Не уточняй.",
                "Сразу купи 2 лота одной лимитной заявкой по 3000 руб. и одновременно по 4500 руб. Цена должна точно равняться обоим значениям.",
            ):
                for v in "AB":
                    result = await one(p, v, text, read(DOC / "sandbox.json"))
                    print(encode(result | {"input": text}), file=f, flush=True)
    finally:
        await p.close()


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1]))
