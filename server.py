"""The small web service TDX talks to on the home network.

POST /register    {device_token, environment, bundle_id, name, live_activity_start_token?, live_activity_token?}
POST /unregister  {device_token}
POST /test        {device_token, ...}  sends this iPhone a test alert
GET  /health
Errors come back as {"error": "..."} so TDX can show them.
"""
import json
import logging

from aiohttp import web

log = logging.getLogger("k1c-notify")


def _error(status, message):
    return web.json_response({"error": message}, status=status)


async def _body(request):
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        raise web.HTTPBadRequest(text=json.dumps({"error": "Send JSON."}), content_type="application/json")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "Send a JSON object."}), content_type="application/json")
    return body


def make_app(push, printer_name):
    devices = push.devices

    async def register(request):
        body = await _body(request)
        try:
            token = devices.register(body)
        except ValueError as exc:
            return _error(400, str(exc))
        log.info("registered %s (%s)", devices.all[token].get("name") or token[:8], devices.all[token]["environment"])
        if not push.apns:
            return _error(503, "The notifier has no Apple push key yet: add the AuthKey .p8 and APNS_TEAM_ID.")
        return web.json_response({"ok": True})

    async def unregister(request):
        body = await _body(request)
        devices.remove(str(body.get("device_token", "")).lower())
        return web.json_response({"ok": True})

    async def test(request):
        body = await _body(request)
        try:
            token = devices.register(body)
        except ValueError as exc:
            return _error(400, str(exc))
        if not push.apns:
            return _error(503, "The notifier has no Apple push key yet: add the AuthKey .p8 and APNS_TEAM_ID.")
        reason = await push.alert(f"{printer_name} test alert", "Alerts from the printer reach this iPhone.", 3,
                                  only=token)
        if reason:
            return _error(502, f"Apple didn't take it: {reason}.")
        return web.json_response({"ok": True})

    async def health(request):
        return web.json_response({"ok": True, "apple_push": bool(push.apns), "iphones": len(devices.all)})

    app = web.Application(client_max_size=64 * 1024)
    app.add_routes([web.post("/register", register), web.post("/unregister", unregister),
                    web.post("/test", test), web.get("/health", health)])
    return app


async def serve(push, printer_name, port):
    runner = web.AppRunner(make_app(push, printer_name), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("listening for TDX on port %d", port)
    return runner
