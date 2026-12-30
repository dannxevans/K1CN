"""The small web service on the home network: what TDX talks to, and the page that sets the alerts.

POST /register    {device_token, environment, bundle_id, name, live_activity_start_token?, live_activity_token?}
POST /unregister  {device_token}
POST /test        {device_token, ...}  sends this iPhone a test alert
GET  /health
GET  /rules         the running print's layer rules        } only for an iPhone registered here,
POST /rules         {file, kind, layer, until?, percent?}  } named by its push token in the
POST /rules/remove  {id}                                   } X-TDX-Device header
GET  /overnight     what Auto AI Management does with the running print   } the same iPhones only
POST /overnight     {file, choice: default, off or stop}                       }
GET  /              the alerts page (web.html)
GET  /thermals      the temperatures and the last ten minutes of them, for that page
GET  /alerts        every alert and its settings           } for that page and TDX. They change which alerts are sent and,
POST /alerts        {id, on?, urgent?}                     } on the printer, only the case fan, whether a print the AI
POST /alerts/ai     {warn?, sure?, times?, minutes?}       } is sure has failed is stopped, and what's done about a
POST /alerts/fan    {any of FAN in alerts.py}              } paused print (carry on after a sensor blip, or turn the
POST /alerts/overnight {any of OVERNIGHT in alerts.py}     } nozzle and part fan off), so they need no registration,
POST /alerts/pauses {any of PAUSES in alerts.py}           } only JSON from the page itself: other websites can't
POST /alerts/own    {id?, kind, value, name, urgent, on}   } reach them through a browser.
POST /alerts/remove {id}                                   }
POST /alerts/save   {alerts?, ai?, fan?, overnight?, pauses?, own?, remove?} } TDX's Save: every change at once, or none
POST /alerts/test                                          }
Errors come back as {"error": "..."} so TDX can show them.
"""
import asyncio
import json
import logging
import os

from aiohttp import web

from push import content_state, num, seconds_left

log = logging.getLogger("k1c-notify")


PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web.html")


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


def live(d, job):
    """What the printer is doing, for the top of the alerts page."""
    def whole(v):
        v = num(v)
        return None if v is None else round(v)

    now = {"chamber": whole(d.get("boxTemp")), "fan": whole(d.get("caseFanPct")), "print": None}
    if job in ("printing", "paused"):
        state, left = content_state(d, job), seconds_left(d)
        now["print"] = {"file": str(d.get("printFileName") or "").rsplit("/", 1)[-1].removesuffix(".gcode"),
                        "progress": round(state["progress"] * 100), "layer": state.get("layer"),
                        "layers": state.get("totalLayers"),
                        "minutes_left": round(left / 60) if left and left > 0 else None}
    return now


def make_app(push, printer_name, watcher=None):
    devices = push.devices

    def registered(request):
        """Layer rules can pause the print and the overnight choice can stop it, so only an iPhone that
        registered for alerts may set them."""
        token = request.headers.get("X-TDX-Device", "").lower()
        if not token or token not in devices.all:
            raise web.HTTPForbidden(text=json.dumps({"error": "This iPhone isn't registered with the notifier: "
                                                              "turn printer alerts on in TDX."}),
                                    content_type="application/json")
        if watcher is None:
            raise web.HTTPServiceUnavailable(text=json.dumps({"error": "Layer rules aren't running."}),
                                             content_type="application/json")

    async def rules(request):
        registered(request)
        d, job = watcher.status()
        return web.json_response(watcher.rules.listing(d, job))

    async def add_rule(request):
        registered(request)
        body = await _body(request)
        d, job = watcher.status()
        try:
            watcher.rules.add(body, d, job)
        except ValueError as exc:
            return _error(400, str(exc))
        return web.json_response(watcher.rules.listing(d, job))

    async def remove_rule(request):
        registered(request)
        body = await _body(request)
        watcher.rules.remove(str(body.get("id", "")))
        d, job = watcher.status()
        return web.json_response(watcher.rules.listing(d, job))

    def overnight_now():
        return web.json_response(watcher.overnight.listing(*watcher.status(), watcher.alerts.overnight))

    async def get_overnight(request):
        registered(request)
        return overnight_now()

    async def set_overnight(request):
        registered(request)
        body = await _body(request)
        try:
            watcher.overnight.choose(body, *watcher.status())
        except ValueError as exc:
            return _error(400, str(exc))
        return overnight_now()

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

    def alerts():
        if watcher is None:
            raise web.HTTPServiceUnavailable(text=json.dumps({"error": "The notifier isn't watching a printer."}),
                                             content_type="application/json")
        return watcher.alerts

    async def from_page(request):
        """A change from the page. A browser asks before letting another website send JSON here, and gets no yes."""
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text=json.dumps({"error": "Send JSON."}),
                                               content_type="application/json")
        return await _body(request)

    def alerts_now():
        d, job = watcher.status()
        return web.json_response({"printer": printer_name, "connected": watcher.ws is not None, "job": job,
                                  "live": live(d, job),
                                  "iphones": len(devices.all) if push.apns else 0, **alerts().listing()})

    async def page(request):
        return web.FileResponse(PAGE, headers={
            "Cache-Control": "no-cache", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                       "connect-src 'self'; img-src data:"})

    async def get_alerts(request):
        alerts()
        return alerts_now()

    async def get_thermals(request):
        if watcher is None:
            return _error(503, "The notifier isn't watching a printer.")
        try:
            return web.json_response(await asyncio.to_thread(watcher.thermals.listing,
                                                             watcher.fan.aim(*watcher.status())))
        except (OSError, ValueError) as exc:
            log.debug("no temperatures: %s", exc)
            return _error(502, "The printer isn't answering.")

    def changes(apply):
        async def handler(request):
            body = await from_page(request)
            try:
                apply(alerts(), body)
            except ValueError as exc:
                return _error(400, str(exc))
            return alerts_now()
        return handler

    async def test_all(request):
        await from_page(request)
        if not push.apns or not devices.all:
            return _error(503, "No iPhone is registered for alerts yet: turn printer alerts on in TDX.")
        reason = await push.alert(f"{printer_name} test alert", "Alerts from the printer reach this iPhone.", 3)
        if reason:
            return _error(502, f"Apple didn't take it: {reason}.")
        return web.json_response({"ok": True})

    async def health(request):
        return web.json_response({"ok": True, "apple_push": bool(push.apns), "iphones": len(devices.all),
                                  "layer_rules": watcher is not None})

    app = web.Application(client_max_size=64 * 1024)
    app.add_routes([web.post("/register", register), web.post("/unregister", unregister),
                    web.post("/test", test), web.get("/health", health),
                    web.get("/rules", rules), web.post("/rules", add_rule), web.post("/rules/remove", remove_rule),
                    web.get("/overnight", get_overnight), web.post("/overnight", set_overnight),
                    web.get("/", page), web.get("/alerts", get_alerts), web.get("/thermals", get_thermals),
                    web.post("/alerts", changes(lambda a, body: a.change(body))),
                    web.post("/alerts/ai", changes(lambda a, body: a.change_ai(body))),
                    web.post("/alerts/fan", changes(lambda a, body: a.change_fan(body))),
                    web.post("/alerts/overnight", changes(lambda a, body: a.change_overnight(body))),
                    web.post("/alerts/pauses", changes(lambda a, body: a.change_pauses(body))),
                    web.post("/alerts/own", changes(lambda a, body: a.put_own(body))),
                    web.post("/alerts/remove", changes(lambda a, body: a.remove_own(body.get("id")))),
                    web.post("/alerts/save", changes(lambda a, body: a.apply(body))),
                    web.post("/alerts/test", test_all)])
    return app


async def serve(push, printer_name, port, watcher=None):
    runner = web.AppRunner(make_app(push, printer_name, watcher), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("listening for TDX on port %d", port)
    return runner
