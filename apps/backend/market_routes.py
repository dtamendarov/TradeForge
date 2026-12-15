from fastapi import APIRouter, Depends, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from apps.backend.broker import session_header
from apps.backend.market import Demand, Diagnostics, Failure, Limits, MarketStatus, View
from packages.domain.trading import Capabilities


class MarketRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def validated(request):
            try:
                return await handle(request)
            except RequestValidationError:
                raise Failure(422, "INVALID_MARKET_REQUEST") from None

        return validated


class Options(BaseModel):
    capabilities: Capabilities
    limits: Limits


class Problem(BaseModel):
    code: str
    available: int | None = None


def register_market(app, broker):
    @app.exception_handler(Failure)
    async def failure(request, exc):
        return JSONResponse(exc.body, status_code=exc.status)

    header = Depends(session_header)

    def access(response: Response, session=header):
        response.headers["Cache-Control"] = "no-store"
        with broker.lock:
            if session != broker.sid:
                raise Failure(401, "STALE_SESSION")
            return broker.market

    dependency = Depends(access)
    router = APIRouter(
        prefix="/api/v1/market",
        tags=["Market data"],
        route_class=MarketRoute,
        responses={n: {"model": Problem} for n in (401, 404, 409, 422, 503)},
    )

    @router.get("/capabilities")
    def options(service=dependency) -> Options:
        return Options(capabilities=service.sdk.get_capabilities(), limits=service.limits)

    @router.post("/subscriptions")
    def subscribe(body: Demand, service=dependency) -> MarketStatus:
        return service.get_subscription_status(service.subscribe(body, view=True))

    path = "/subscriptions/{sid}"

    @router.get(path + "/status")
    def status(sid: str, service=dependency) -> MarketStatus:
        return service.get_subscription_status(sid)

    @router.get(path)
    def snapshot(sid: str, service=dependency) -> View:
        return service.get_snapshot(sid)

    @router.get(path + "/events")
    def events(sid: str, after: int = Query(default=0, ge=0), service=dependency) -> Diagnostics:
        return service.diagnostics(sid, after)

    @router.delete(path)
    def unsubscribe(sid: str, service=dependency) -> dict[str, str]:
        return {"state": service.unsubscribe(sid)}

    app.include_router(router)
