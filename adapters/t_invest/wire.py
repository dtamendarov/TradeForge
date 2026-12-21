"""Unary gRPC wire projection. Field numbers follow tool.tradeforge.t-invest-contract."""

from pathlib import Path

import grpc
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

from packages.domain import AdapterUnavailable, SDKError

PACKAGE = "tinkoff.public.invest.api.contract.v1"
# Only fields used by this adapter. Enums use their protobuf int32 wire values.
FIELDS = {
    "Empty": "",
    "HistoryQuery": "2 from Time 3 to Time 4 interval int32 5 instrument_id string 7 candle_source_type int32 10 limit int32",
    "History": "1 candles *Bar",
    "Bar": "1 open Quote 2 high Quote 3 low Quote 4 close Quote 5 volume int64 6 time Time 7 is_complete bool 9 candle_source int32",
    "FeedRequest": "1 subscribe_candles_request SubscribeBars 5 subscribe_last_price_request SubscribePrices",
    "SubscribeBars": "1 subscription_action int32 2 instruments *BarKey 3 waiting_close bool 9 candle_source_type int32",
    "SubscribePrices": "1 subscription_action int32 2 instruments *PriceKey",
    "BarKey": "2 interval int32 3 instrument_id string",
    "PriceKey": "2 instrument_id string",
    "FeedResponse": "1 subscribe_candles_response BarAcks 5 candle LiveBar 9 ping Empty 10 subscribe_last_price_response PriceAcks 11 last_price Price",
    "BarAcks": "2 candles_subscriptions *BarAck",
    "PriceAcks": "2 last_price_subscriptions *PriceAck",
    "PriceAck": "2 subscription_status int32 3 instrument_uid string 6 subscription_action int32",
    "BarAck": "2 interval int32 3 subscription_status int32 4 instrument_uid string 5 waiting_close bool 8 subscription_action int32 9 candle_source_type int32",
    "LiveBar": "2 interval int32 3 open Quote 4 high Quote 5 low Quote 6 close Quote 7 volume int64 8 time Time 9 last_trade_ts Time 10 instrument_uid string 19 candle_source_type int32",
    "Quote": "1 units int64 2 nano int32",
    "Money": "1 currency string 2 units int64 3 nano int32",
    "Time": "1 seconds int64 2 nanos int32",
    "Accounts": "1 accounts *Account",
    "Account": "1 id string 3 name string 4 status int32 7 access_level int32",
    "Filter": "1 status int32",
    "AccountId": "1 account_id string",
    "Deposit": "1 account_id string 2 amount Money",
    "Search": "1 query string 2 instrument_kind int32 3 api_trade_available_flag bool",
    "Matches": "1 instruments *Match",
    "Match": "3 ticker string 4 class_code string 6 name string 7 uid string 10 instrument_kind int32 11 api_trade_available_flag bool",
    "Lookup": "1 id_type int32 3 id string",
    "Details": "1 instrument Instrument",
    "Instrument": "2 ticker string 3 class_code string 5 lot int32 6 currency string 13 short_enabled_flag bool 14 name string 15 exchange string 21 buy_available_flag bool 22 sell_available_flag bool 23 min_price_increment Quote 24 api_trade_available_flag bool 25 uid string 40 instrument_kind int32",
    "PriceIds": "2 instrument_id *string",
    "Prices": "1 last_prices *Price",
    "Price": "2 price Quote 3 time Time 11 instrument_uid string",
    "TradingId": "2 instrument_id string",
    "Trading": "3 limit_order_available_flag bool 4 market_order_available_flag bool 5 api_trade_available_flag bool 6 instrument_uid string",
    "Positions": "1 money *Money 2 blocked *Money 3 securities *Security 4 limits_loading_in_progress bool 15 account_id string",
    "Security": "2 blocked int64 3 balance int64 5 instrument_uid string 11 exchange_blocked bool",
    "Portfolio": "7 positions *Holding 8 account_id string 11 total_amount_portfolio Money",
    "Holding": "2 instrument_type string 3 quantity Quote 4 average_position_price Money 8 current_price Money 21 blocked bool 25 instrument_uid string 32 ticker string",
    "Estimate": "1 account_id string 2 instrument_id string 3 price Quote 12 direction int32 13 quantity int64",
    "Cost": "1 total_order_amount Money 3 lots_requested int64 5 initial_order_amount Money 7 executed_commission Money",
    "Place": "2 quantity int64 3 price Quote 4 direction int32 5 account_id string 6 order_type int32 7 order_id string 8 instrument_id string",
    "StateQuery": "1 account_id string 2 order_id string 4 order_id_type int32",
    "Cancel": "1 account_id string 2 order_id string 3 order_id_type int32",
    "Stage": "1 price Money 2 quantity int64 3 trade_id string 5 execution_time Time",
    "MaxQuery": "1 account_id string 2 instrument_id string 3 price Quote",
    "Margin": "1 liquid_portfolio Money 2 starting_margin Money 3 minimal_margin Money 4 funds_sufficiency_level Quote 5 amount_of_missing_funds Money 6 corrected_margin Money",
    "Limits": "1 currency string 2 buy_limits BuyLimits 3 buy_margin_limits BuyLimits 4 sell_limits SellLimits 5 sell_margin_limits SellLimits",
    "BuyLimits": "1 buy_money_amount Quote 2 buy_max_lots int64 3 buy_max_market_lots int64",
    "SellLimits": "1 sell_max_lots int64",
    "HistoryFilter": "1 account_id string 2 instrument_id string 6 from Time 7 to Time 11 cursor string 12 limit int32 13 operation_types *int32",
    "Operations": "1 has_next bool 2 next_cursor string 6 items *Operation",
    "Operation": "6 broker_account_id string 16 id string 18 name string 21 date Time 22 type int32 24 state int32 31 instrument_uid string 41 payment Money 51 quantity int64 52 quantity_rest int64 53 quantity_done int64 56 cancel_date_time Time 57 cancel_reason string",
    "Replacement": "1 account_id string 6 order_id string 7 idempotency_key string 11 quantity int64 12 price Quote 13 price_type int32",
    "StopCommand": "2 quantity int64 3 price Quote 4 stop_price Quote 5 direction int32 6 account_id string 7 expiration_type int32 8 stop_order_type int32 9 expire_date Time 10 instrument_id string 11 exchange_order_type int32 14 price_type int32 15 order_id string",
    "StopResult": "1 stop_order_id string 2 order_request_id string",
    "StopFilter": "1 account_id string 2 status int32 3 from Time 4 to Time",
    "StopCancel": "1 account_id string 2 stop_order_id string",
    "Stops": "1 stop_orders *Stop",
    "Stop": "1 stop_order_id string 2 lots_requested int64 4 direction int32 6 order_type int32 7 create_date Time 8 activation_date_time Time 9 expiration_time Time 10 price Money 11 stop_price Money 12 instrument_uid string 15 status int32 17 exchange_order_id string 18 ticker string",
    "Orders": "1 orders *State",
}
BASE = "1 order_id string 2 execution_report_status int32 3 lots_requested int64 4 lots_executed int64 6 executed_order_price Money 12 direction int32 20 order_request_id string"
FIELDS["State"] = (
    BASE
    + " 10 executed_commission Money 17 order_type int32 14 stages *Stage 18 order_date Time 19 instrument_uid string 21 ticker string"
)
FIELDS["Placed"] = (
    BASE + " 9 executed_commission Money 14 order_type int32 17 instrument_uid string"
)


def messages():
    file = descriptor_pb2.FileDescriptorProto(
        name="tradeforge.proto", package=PACKAGE, syntax="proto3"
    )
    types = {"string": 9, "int64": 3, "int32": 5, "bool": 8}
    for name, spec in FIELDS.items():
        msg = file.message_type.add(name=name)
        parts = iter(spec.split())
        for number, key, kind in zip(parts, parts, parts, strict=True):
            raw = kind.lstrip("*")
            field = msg.field.add(
                name=key,
                number=int(number),
                type=types.get(raw, 11),
                label=3 if kind.startswith("*") else 1,
            )
            if raw not in types:
                field.type_name = f".{PACKAGE}.{raw}"
    descriptor = descriptor_pool.DescriptorPool().Add(file)
    return {
        key: message_factory.GetMessageClass(value)
        for key, value in descriptor.message_types_by_name.items()
    }


MESSAGES = messages()
METHODS = {
    "GetMarginAttributes": ("Users", "AccountId", "Margin"),
    "GetAccounts": ("Users", "Filter", "Accounts"),
    "OpenSandboxAccount": ("Sandbox", "Empty", "AccountId"),
    "SandboxPayIn": ("Sandbox", "Deposit", "Empty"),
    "FindInstrument": ("Instruments", "Search", "Matches"),
    "GetInstrumentBy": ("Instruments", "Lookup", "Details"),
    "GetCandles": ("MarketData", "HistoryQuery", "History"),
    "GetLastPrices": ("MarketData", "PriceIds", "Prices"),
    "GetTradingStatus": ("MarketData", "TradingId", "Trading"),
    "GetPositions": ("Operations", "AccountId", "Positions"),
    "GetPortfolio": ("Operations", "AccountId", "Portfolio"),
    "GetOrderPrice": ("Orders", "Estimate", "Cost"),
    "GetMaxLots": ("Orders", "MaxQuery", "Limits"),
    "GetOperationsByCursor": ("Operations", "HistoryFilter", "Operations"),
    "ReplaceOrder": ("Orders", "Replacement", "Placed"),
    "PostStopOrder": ("StopOrders", "StopCommand", "StopResult"),
    "GetStopOrders": ("StopOrders", "StopFilter", "Stops"),
    "CancelStopOrder": ("StopOrders", "StopCancel", "Empty"),
    "PostOrder": ("Orders", "Place", "Placed"),
    "GetOrderState": ("Orders", "StateQuery", "State"),
    "GetOrders": ("Orders", "AccountId", "Orders"),
    "CancelOrder": ("Orders", "Cancel", "Empty"),
}


def routes(sandbox):
    result = {}
    for name, (service, request, response) in METHODS.items():
        if sandbox and name == "GetMarginAttributes":
            continue
        method = name
        if service == "Sandbox" and not sandbox:
            continue
        if sandbox and service in ("Users", "Operations", "Orders", "StopOrders"):
            verb = next(v for v in ("Get", "Post", "Replace", "Cancel") if name.startswith(v))
            method = verb + "Sandbox" + name[len(verb) :]
            service = "Sandbox"
        result[name] = (
            f"/{PACKAGE}.{service}Service/{method}",
            MESSAGES[request],
            MESSAGES[response],
        )
    return result


class Transport:
    def __init__(self, address):
        root = Path(__file__).with_name("russian_trusted_root_ca.pem").read_bytes()
        self.channel = grpc.secure_channel(
            address,
            grpc.ssl_channel_credentials(root_certificates=root),
            options=(("grpc.enable_retries", 0),),
        )

    def close(self):
        self.channel.close()

    def market_stream(self, requests, token):
        rpc = self.channel.stream_stream(
            f"/{PACKAGE}.MarketDataStreamService/MarketDataStream",
            request_serializer=MESSAGES["FeedRequest"].SerializeToString,
            response_deserializer=MESSAGES["FeedResponse"].FromString,
        )
        return rpc(requests, metadata=(("authorization", "Bearer " + token),))

    def __call__(self, path, request, response, token):
        rpc = self.channel.unary_unary(
            path,
            request_serializer=type(request).SerializeToString,
            response_deserializer=response.FromString,
        )
        try:
            return rpc(request, timeout=5, metadata=(("authorization", "Bearer " + token),))
        except grpc.RpcError as exc:
            code = exc.code()
            details = exc.details() or ""
            if path.endswith("/GetMarginAttributes") and "30051" in details:
                raise SDKError("MARGIN_DISABLED") from None
            if code == grpc.StatusCode.UNAUTHENTICATED or "40003" in details:
                raise SDKError("BAD_TOKEN") from None
            if code == grpc.StatusCode.PERMISSION_DENIED or "40002" in details:
                raise SDKError("PERMISSION_DENIED") from None
            if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
                raise SDKError("RATE_LIMIT") from None
            if code in (grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.FAILED_PRECONDITION):
                if path.startswith(f"/{PACKAGE}.MarketDataService/"):
                    raise SDKError("MARKET_REQUEST_REJECTED") from None
                raise SDKError("INVALID_ORDER") from None
            raise AdapterUnavailable from None
