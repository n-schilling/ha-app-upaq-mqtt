"""A stand-in for a UniFi console with Protect, for tests/apparmor.sh: HTTPS
login, a bootstrap with one UP-AirQuality sensor, an update stream that sends
one new CO2 reading and stays open, and sensor settings that are printed.

Runs with the image's own Python and aiohttp:
    python3 fake_console.py <certificate.pem> <key.pem>
"""

import asyncio
import json
import ssl
import struct
import sys
import zlib

from aiohttp import web

SENSOR = {
    "id": "5f0c1e2d3a4b5c6d7e8f9a0b",
    "mac": "00:00:5E:00:53:01",
    "name": "Test room",
    "type": "UP-AirQuality",
    "state": "CONNECTED",
    "isConnected": True,
    "firmwareVersion": "1.0.16",
    "latestFirmwareVersion": "1.0.16",
    "fwUpdateState": "upToDate",
    "airQuality": {"co2": {"value": 655, "status": "good"}},
    "airQualitySettings": {"ringLedBrightness": 40, "ringLedMetric": 1},
    "ledSettings": {"isEnabled": True},
}


def frame(obj: dict) -> bytes:
    data = zlib.compress(json.dumps(obj).encode())
    return struct.pack(">BBBxI", 1, 1, 1, len(data)) + data


async def login(request: web.Request) -> web.Response:
    body = await request.json()
    if (body.get("username"), body.get("password")) != ("bridge", "pw"):
        return web.Response(status=401)
    resp = web.json_response({})
    resp.set_cookie("TOKEN", "session")
    resp.headers["X-CSRF-Token"] = "csrf"
    return resp


async def bootstrap(request: web.Request) -> web.Response:
    if not request.cookies.get("TOKEN"):
        return web.Response(status=401)
    return web.json_response({"lastUpdateId": "u1", "sensors": [SENSOR]})


async def patch(request: web.Request) -> web.Response:
    print("PATCH", request.match_info["id"], json.dumps(await request.json()), flush=True)
    return web.json_response({})


async def updates(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await asyncio.sleep(1)
    action = {"action": "update", "modelKey": "sensor", "id": SENSOR["id"]}
    await ws.send_bytes(
        frame(action) + frame({"airQuality": {"co2": {"value": 701, "status": "good"}}})
    )
    async for _ in ws:
        pass
    return ws


def main() -> None:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(sys.argv[1], sys.argv[2])
    app = web.Application()
    app.add_routes(
        [
            web.post("/api/auth/login", login),
            web.get("/proxy/protect/api/bootstrap", bootstrap),
            web.patch("/proxy/protect/api/sensors/{id}", patch),
            web.get("/proxy/protect/ws/updates", updates),
        ]
    )
    web.run_app(app, host="127.0.0.1", port=8443, ssl_context=context, print=None)


if __name__ == "__main__":
    main()
