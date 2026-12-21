"""In-process unary transport for tests. No credentials, gRPC channel or external network."""

from collections import Counter
from decimal import Decimal
from time import time

from adapters.t_invest import amount
from apps.backend.main import create_app
from packages.domain import AdapterUnavailable, SDKError

A = "account-101"
B = "account-202"
UID = "share-one"
MONEY = {"currency": "rub"}


class Exchange:
    def __init__(self):
        self.addresses = []
        self.calls = Counter()
        self.accounts = {A: 20000, B: 7000}
        self.orders = {}
        self.errors = {}
        self.lost = False
        self.fail_lookup = False
        self.filled_on_cancel = False
        self.trading = True
        self.commission = True
        self.requests = []
        self.operations = []

    def connect(self, address):
        self.addresses.append(address)
        return self

    def close(self):
        pass

    def __call__(self, path, req, response, token):
        method = path.split("/")[-1]
        name = method.replace("Sandbox", "")
        self.calls[method] += 1
        self.requests.append((method, req))
        if token == "invalid":
            raise SDKError("BAD_TOKEN")
        if name in self.errors:
            raise SDKError(self.errors[name])
        if name == "GetAccounts":
            return response(
                accounts=[
                    {
                        "id": x,
                        "name": "Основной" if x == A else "Второй",
                        "status": 2,
                        "access_level": 1,
                    }
                    for x in self.accounts
                ]
            )
        if name == "OpenAccount":
            self.accounts[A] = 0
            return response(account_id=A)
        if name == "PayIn":
            self.accounts[req.account_id] += req.amount.units
            return response()
        if name == "FindInstrument":
            return response(
                instruments=[
                    {
                        "uid": i,
                        "ticker": "DEMO",
                        "name": "Учебная акция",
                        "class_code": code,
                        "instrument_kind": 2,
                        "api_trade_available_flag": True,
                    }
                    for i, code in [(UID, "TQBR"), ("share-two", "EQBR")]
                ]
            )
        if name == "GetInstrumentBy":
            return response(
                instrument={
                    "uid": req.id,
                    "ticker": "DEMO",
                    "name": "Учебная акция",
                    "class_code": "TQBR",
                    "exchange": "MOEX",
                    "lot": 10,
                    "currency": "rub",
                    "instrument_kind": 2,
                    "min_price_increment": {"nano": 10000000},
                    "buy_available_flag": True,
                    "sell_available_flag": True,
                    "api_trade_available_flag": True,
                }
            )
        if name == "GetTradingStatus":
            return response(
                limit_order_available_flag=self.trading,
                market_order_available_flag=self.trading,
                api_trade_available_flag=True,
                instrument_uid=req.instrument_id,
            )
        if name == "GetLastPrices":
            return response(
                last_prices=[
                    {
                        "instrument_uid": req.instrument_id[0],
                        "price": {"units": 312},
                        "time": {"seconds": int(time())},
                    }
                ]
            )
        if name == "GetMaxLots":
            return response(
                buy_limits={"buy_max_lots": 100, "buy_max_market_lots": 100},
                sell_limits={"sell_max_lots": 100},
            )
        if name == "GetStopOrders":
            return response()
        if name == "GetOperationsByCursor":
            return response(items=self.operations)
        if name == "GetOrderPrice":
            return (
                response(executed_commission=MONEY | {"units": 1})
                if self.commission
                else response()
            )
        if name == "PostOrder":
            assert req.direction in (1, 2) and req.order_type in (1, 2)
            assert req.HasField("price") == (req.order_type == 1)
            oid = str(100000 + len(self.orders))
            self.orders[oid] = (
                req.account_id,
                {
                    "order_id": oid,
                    "order_request_id": req.order_id,
                    "instrument_uid": req.instrument_id,
                    "lots_requested": req.quantity,
                    "lots_executed": 0,
                    "execution_report_status": 4,
                    "direction": req.direction,
                    "order_type": req.order_type,
                },
            )
            if self.lost:
                raise AdapterUnavailable
            return response(**self.orders[oid][1])
        rows = [x for account, x in self.orders.values() if account == req.account_id]
        units = sum(x["lots_executed"] * 10 for x in rows)
        if name == "GetPositions":
            return response(
                money=[MONEY | amount(Decimal(self.accounts[req.account_id] - units * 310))]
                if self.accounts[req.account_id]
                else []
            )
        if name == "GetPortfolio":
            return response(
                positions=[
                    {
                        "ticker": "DEMO",
                        "instrument_type": "share",
                        "instrument_uid": UID,
                        "quantity": {"units": units},
                    }
                ]
                if units
                else []
            )
        if name == "GetOrders":
            return response(orders=[x for x in rows if x["execution_report_status"] in (4, 5)])
        if name == "GetOrderState":
            if self.fail_lookup:
                raise AdapterUnavailable
            field = "order_request_id" if req.order_id_type == 2 else "order_id"
            return response(**next(x for x in rows if x[field] == req.order_id))
        if name == "CancelOrder":
            row = self.orders[req.order_id][1]
            row["execution_report_status"] = 1 if self.filled_on_cancel else 3
            if self.filled_on_cancel:
                row["lots_executed"] = row["lots_requested"]
            return response()
        raise AssertionError(method)


def app():
    return create_app(transport=Exchange().connect)
