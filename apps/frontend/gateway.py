"""One Streamlit session forwards explicit commands to the existing HTTP API."""

from urllib.parse import quote
from uuid import UUID

import httpx

MARKET = "/api/v1/market/subscriptions"
BASE = "/api/v1/mandates"


def request(client, command):
    action = command["action"]
    body = command.get("body", {})
    if command.get("sid"):
        client.headers["X-TradeForge-Session"] = command["sid"]
    if action == "ask":
        return client.post("/ask", json=body)
    if action == "agent-check":
        return client.post("/agent/check")
    if action in {"agent-get", "agent-cancel"}:
        path = f"/agent/tasks/{UUID(body['task_id'])}"
        if action == "agent-get":
            return client.get(path)
        return client.post(
            path + "/" + action[6:], json={k: v for k, v in body.items() if k != "task_id"}
        )
    if action in ("account-summary", "account-operations"):
        return client.post("/api/v1/account/" + action.removeprefix("account-"), json=body)
    if action == "market-subscribe":
        return client.post(MARKET, json=body)
    if action == "market-unsubscribe":
        return client.delete(f"{MARKET}/{UUID(body['id'])}")
    if action == "market-options":
        return client.get("/api/v1/market/capabilities")
    if action in {
        "broker-connect",
        "broker-disconnect",
        "broker-account",
        "broker-open",
        "broker-deposit",
        "broker-margin",
        "broker-search",
        "broker-select",
    }:
        client.headers["X-Command-ID"] = command["id"]
        return client.post("/api/v1/broker/" + action.removeprefix("broker-"), json=body)
    if action == "instrument":
        identifier = body["instrument_id"].strip()
        if not identifier or identifier in {".", ".."} or "/" in identifier:
            raise ValueError("Некорректный идентификатор")
        return client.get("/api/v1/instruments/" + quote(identifier, safe=""))
    if action == "create":
        return client.post(BASE, json=body)
    card = f"{BASE}/{UUID(command['mid'])}"
    if action == "history":
        return client.get(card + "/history")
    if action == "edit":
        return client.patch(card, json=body)
    if action in ("copy", "versions"):
        return client.post(f"{card}/{action}", json=body)
    version = f"{card}/versions/{UUID(command['vid'])}"
    if action == "save":
        return client.patch(version, json=body)
    if action in ("validate", "start", "replace", "cancel", "reconcile"):
        return client.post(f"{version}/{action}", json=body)
    raise ValueError("Неизвестная команда")


def exchange(client, command, seen):
    """Deduplicate writes before I/O, including when a reply is lost."""
    result = {"id": command.get("id"), "online": False}
    action = command.get("action", "refresh")
    if action != "refresh" and command["id"] not in seen:
        seen.add(command["id"])
        try:
            response = request(client, command)
            result["reply"] = {
                "ok": response.is_success,
                "status": response.status_code,
                "data": response.json(),
            }
        except httpx.RequestError:
            result["reply"] = {
                "ok": False,
                "data": {
                    "code": "UNKNOWN_RESULT",
                    "message": "Ответ не получен. Проверьте фактическое состояние перед повтором.",
                },
            }
        except (ValueError, KeyError):
            result["reply"] = {"ok": False, "data": {"message": "Проверьте данные запроса."}}
        finally:
            if action == "broker-connect":
                command.get("body", {}).pop("token", None)
    try:
        broker = client.get("/api/v1/broker/session").raise_for_status().json()
        result["broker"] = broker
        if action not in ("broker-connect", "broker-disconnect") and command.get(
            "sid"
        ) != broker.get("session_id"):
            result.pop("reply", None)
        if broker.get("session_id"):
            client.headers["X-TradeForge-Session"] = broker["session_id"]
        else:
            client.headers.pop("X-TradeForge-Session", None)
        if (
            command.get("market")
            and command.get("sid") == broker.get("session_id")
            and action == "refresh"
        ):
            path = f"{MARKET}/{UUID(command['market'])}"
            snapshot = client.get(path)
            if snapshot.is_success:
                result["market"] = snapshot.json()
                result["diagnostics"] = client.get(
                    path + "/events", params={"after": command.get("cursor", 0)}
                ).json()
            else:
                result["market_error"] = snapshot.json().get("code")
                if snapshot.status_code == 503:
                    result["market_status"] = client.get(path + "/status").json()
        health_response = client.get("/health").raise_for_status()
        result["agent_status"] = health_response.headers.get("X-TradeForge-Agent")
        health = health_response.json()
        version = client.get("/version").raise_for_status().json()
        cards = client.get(BASE).raise_for_status().json()
        mid = command.get("mid")
        if action in ("create", "copy") and result.get("reply", {}).get("ok"):
            mid = result["reply"]["data"]["id"]
        events = []
        if any(m["id"] == mid for m in cards):
            events = client.get(f"{BASE}/{UUID(mid)}/events").raise_for_status().json()
        result.update(
            online=True,
            broker=broker,
            health=health,
            version=version,
            cards=cards,
            mid=mid,
            events=events,
        )
    except (httpx.HTTPError, ValueError):
        pass
    return result
