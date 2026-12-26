"""Public projection of Session. Platform-owned arguments never cross the proxy."""

from inspect import Parameter, signature

from packages.trading_sdk import Session

READ = frozenset(
    [
        "get_instrument",
        "get_balance",
        "get_positions",
        "get_position",
        "get_portfolio",
        "get_max_lots",
        "preview_order",
        "get_order",
        "list_orders",
        "get_stop_order",
        "list_stop_orders",
        "list_trades",
        "execution_summary",
    ]
)
PLACE = frozenset({"place_order", "place_stop_order", "replace_order"})
WRITE = PLACE | {"cancel_order", "cancel_stop_order"}
MANDATE_SDK_METHODS = {name: getattr(Session, name) for name in sorted(READ | WRITE)}


def public_signature(name):
    raw = signature(MANDATE_SDK_METHODS[name])
    return raw.replace(
        parameters=[
            p.replace(kind=Parameter.KEYWORD_ONLY, annotation=Parameter.empty)
            for key, p in raw.parameters.items()
            if key not in {"self", "client_id"}
        ],
        return_annotation=Parameter.empty,
    )
