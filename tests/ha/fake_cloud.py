"""A fake Panasonic cloud behind the real aioaquarea client.

Only the HTTP session and the login are replaced, so the requests the library
sends for an action, and how it reads the answers, are the real ones. Commands
are recorded and acknowledged, but the status does not change until a test
changes it: the real cloud can lag behind a command it accepted.
"""

from __future__ import annotations

from collections import Counter
import copy
import json
import time
from typing import Any, Self

from homeassistant.util import dt as dt_util

GUID = "009A2W0000000001"


def _zone(zone_id: int, name: str) -> dict[str, Any]:
    return {
        "zoneId": zone_id,
        "zoneName": name,
        "zoneType": 0,
        "zoneSensor": 0,
        "operationStatus": 1,
        "temperatureNow": 26,
        "heatMin": 10,
        "heatMax": 55,
        "coolMin": 5,
        "coolMax": 30,
        "heatSet": 30,
        "coolSet": 16,
        "ecoHeat": -5,
        "ecoCool": 5,
        "comfortHeat": 5,
        "comfortCool": -5,
    }


class _Response:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self.content_type = "application/json"
        self._payload = payload

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    async def json(self, **kwargs: Any) -> Any:
        return copy.deepcopy(self._payload)


class FakeCloud:
    """The session handed to the client, and what the "unit" reports."""

    def __init__(self, zones: tuple[str, ...] = ("House",)) -> None:
        """Start with a heating unit: these zones and the tank on."""
        self.status: dict[str, Any] = {
            "operationMode": 1,
            "coolMode": 2,
            "tank": 1,
            "direction": 0,
            "pumpDuty": 0,
            "quietMode": 0,
            "powerful": 0,
            "forceDHW": 0,
            "forceHeater": 0,
            "holidayTimer": 0,
            "deiceStatus": 0,
            "specialStatus": 0,
            "outdoorNow": 7,
            "zoneStatus": [_zone(i, name) for i, name in enumerate(zones, 1)],
            "tankStatus": {
                "operationStatus": 1,
                "temperatureNow": 45,
                "heatMin": 40,
                "heatMax": 65,
                "heatSet": 50,
            },
        }
        self.devices = [
            {
                "deviceGuid": GUID,
                "deviceType": "2",
                "deviceName": "Heat pump",
                "operationMode": 1,
                "tankStatus": {"operationStatus": 1},
                "zoneStatus": [{"zoneId": i} for i in range(1, len(zones) + 1)],
            }
        ]
        self.commands: list[dict[str, Any]] = []
        #: Raised by the next commands: they fail without an answer.
        self.command_errors: list[Exception] = []
        self.requests: Counter[str] = Counter()
        self.logins = 0
        #: Answers still to give as "token expired", per kind of request.
        self.expired: Counter[str] = Counter()
        #: Heating energy of today so far, and whether MONTH queries fail.
        self.energy = 5.0
        self.month_fails = False

    async def login(self, client: Any) -> None:
        """Stand in for the Panasonic ID login."""
        self.logins += 1
        settings = client._settings  # noqa: SLF001
        settings.access_token = f"token-{self.logins}"
        settings.expires_at = time.time() + 86400
        settings.clientId = "client"
        client._apply_login_result()  # noqa: SLF001

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        """Answer one request of the library."""
        kind, payload = self._route(url, kwargs.get("json"))
        self.requests[kind] += 1
        if self.expired[kind]:
            self.expired[kind] -= 1
            return _Response(401, {"code": 4100, "message": "Token expires"})
        if kind == "month" and self.month_fails:
            return _Response(502, {})
        if kind == "command" and self.command_errors:
            raise self.command_errors.pop(0)
        if kind == "command":
            body = dict(kwargs["json"]["bodyParam"])
            body.pop("gwid")
            self.commands.append(body)
        return _Response(200, payload)

    def _route(self, url: str, body: Any) -> tuple[str, Any]:
        if url.endswith("/device/group"):
            return "devices", {"groupList": [{"deviceList": self.devices}]}
        name = body["apiName"]
        if "consumption" in name:
            params = body["bodyParam"]
            mode = ("day", "month", "year")[params["dataMode"]]
            if mode == "month":
                today = dt_util.utcnow().strftime("%Y%m%d")
                return mode, {
                    "historyDataList": [
                        {"dataTime": today, "heatConsumption": self.energy}
                    ]
                }
            return mode, {}
        if body["requestMethod"] == "GET":
            return "status", {"status": copy.deepcopy(self.status)}
        return "command", {}
