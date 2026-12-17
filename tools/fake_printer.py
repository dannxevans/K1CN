#!/usr/bin/env python3
"""A pretend K1C for trying the notifier and TDX without a real printer.

Serves the printer's port-9999 WebSocket on this machine: a print of TOTAL layers that moves on a layer every
SECS seconds, and takes the pause, resume, stop and speed commands TDX and the layer rules send. It also serves
the bits of Moonraker (port 7125) that TDX and the notifier read, including Creality AI's log, and a control page
at http://127.0.0.1:7125/ for making Creality AI suspect the print, pause it or warn.

    python tools/fake_printer.py [--layers 580] [--start 370] [--secs 6] [--port 9999] [--http-port 7125]

Then run the notifier with PRINTER_HOST=127.0.0.1 (tools/run_local.py), and set TDX's printer to 127.0.0.1.
Its history is always empty, so TDX files nothing from it.
"""
import argparse
import asyncio
import json
import time

import websockets
from aiohttp import web

ap = argparse.ArgumentParser()
ap.add_argument("--layers", type=int, default=580)
ap.add_argument("--start", type=int, default=370, help="the layer the print is on when this starts")
ap.add_argument("--secs", type=float, default=6)
ap.add_argument("--port", type=int, default=9999)
ap.add_argument("--http-port", type=int, default=7125)
ap.add_argument("--ai-secs", type=float, default=8, help="seconds between Creality AI's checks when it suspects")
ap.add_argument("--file", default="/usr/data/printer_data/gcodes/AI test_PETG_9h19m38s.gcode")
args = ap.parse_args()

# The scores Creality AI gave the print that failed on 17 December 2026, from its first suspicion to the pause
FAILED = [0.44, 0.57, 0.42, 0.50, 0.31, 0.47, 0.60, 0.47, 0.56, 0.66, 0.68, 0.66, 0.58, 0.47, 0.48, 0.56,
          0.63, 0.72, 0.84, 0.65, 0.84, 0.84, 0.83]

clients = set()
p = {}
ai_log = bytearray(b"[2026/12/17-00:00:00.000000] [INFO ] [init] LOG INITIALISED\n")
ai_task = None


def new_print(layer=None):
    layer = layer or args.start
    p.clear()
    p.update({"state": 1, "printFileName": args.file, "printId": str(int(time.time())), "layer": layer,
              "TotalLayer": args.layers, "printProgress": int(100 * (layer - 1) / args.layers),
              "printLeftTime": int((args.layers - layer + 1) * args.secs),
              "printJobTime": int((layer - 1) * args.secs),
              "printStartTime": int(time.time() - (layer - 1) * args.secs), "curFeedratePct": 100,
              "err": {"errcode": 0, "key": 0}, "materialDetector1": 0, "nozzleTemp": "245.0",
              "targetNozzleTemp": 245, "bedTemp0": "75.0", "targetBedTemp0": 75, "boxTemp": 38, "lightSw": 1,
              "modelFanPct": 40, "caseFanPct": 100, "auxiliaryFanPct": 0, "maxNozzleTemp": 300, "maxBedTemp": 100,
              "usedMaterialLength": 41000.0})


async def broadcast(changes):
    p.update(changes)
    print(time.strftime("%H:%M:%S"), json.dumps(changes), flush=True)
    for ws in list(clients):
        try:
            await ws.send(json.dumps(changes))
        except Exception:
            clients.discard(ws)


def log_line(text):
    now = time.time()
    stamp = time.strftime("%Y/%m/%d-%H:%M:%S", time.localtime(now)) + f".{int(now % 1 * 1e6):06d}"
    ai_log.extend(f"[{stamp}] {text}\n".encode())


def ai_check(score=None):
    """One of Creality AI's checks, written to its log the way the real one writes it."""
    log_line("[INFO ] [faultDet] [AIEngineImpl.cpp](298) - Entered function:[faultDet]")
    if score is None:
        log_line("[INFO ] [faultDet] [AIEngineImpl.cpp](321) - detection finished ,no fault detected.")
        return
    log_line(f"[INFO ] [faultDet] [YoloNCNN.cpp](468) - inference result: 1 = score: 0.00 prob: {score:.2f}")
    log_line("[INFO ] [faultDet] [AIEngineImpl.cpp](318) - detection finished and detected fault.")
    log_line(f"[INFO ] [AI_DetectStateManager] [ai_engine_app.cpp](391) - AIPrintingDet completed, "
             f"and the target is detected, score = {score:.2f}")
    log_line("[INFO ] [AI_DetectStateManager] [ai_engine_app.cpp](393) - print can be paused and reported."
             if score >= 0.8 else
             "[INFO ] [AI_DetectStateManager] [ai_engine_app.cpp](403) - print can continue without reporting.")


async def set_error(code, state=None):
    changes = {"err": {"errcode": code, "key": code}}
    if state is not None:
        changes["state"] = state
    await broadcast(changes)


async def suspect(pause=True):
    """Replays the failed print: the AI's rising suspicions in its log, then the pause with code 101."""
    for score in FAILED:
        while p.get("state") != 1:          # it only looks while printing
            await asyncio.sleep(1)
        ai_check(score)
        print(time.strftime("%H:%M:%S"), f"Creality AI scored {score:.2f}", flush=True)
        await asyncio.sleep(args.ai_secs)
    if pause and p.get("state") == 1:
        log_line("[INFO ] [hs_ai_get_video.cpp](65) - report_result success. type:7")
        await set_error(101, 5)


async def printer():
    last_check = time.monotonic()
    while True:
        await asyncio.sleep(args.secs * 100 / max(p["curFeedratePct"], 1))
        if p["state"] != 1:
            continue
        if time.monotonic() - last_check > 40 and not (ai_task and not ai_task.done()):
            ai_check()                              # a check that found nothing, as most are
            last_check = time.monotonic()
        if p["layer"] >= args.layers:
            await broadcast({"state": 2, "printProgress": 100, "printLeftTime": 0})
            continue
        layer = p["layer"] + 1
        await broadcast({"layer": layer, "printProgress": int(100 * (layer - 1) / args.layers),
                         "printLeftTime": int((args.layers - layer + 1) * args.secs),
                         "printJobTime": int(p["printJobTime"] + args.secs),
                         "usedMaterialLength": round(p["usedMaterialLength"] + 30, 1)})


async def client(ws):
    clients.add(ws)
    print("client connected", flush=True)
    try:
        async for raw in ws:
            if raw == "ok":
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            params = msg.get("params", {})
            if msg.get("method") == "get":
                await ws.send(json.dumps(p))
            elif msg.get("method") == "set":
                print("set", params, flush=True)
                if params.get("pause") == 1 and p["state"] == 1:
                    await broadcast({"state": 5})
                elif params.get("pause") == 0 and p["state"] == 5:
                    await broadcast({"state": 1, "err": {"errcode": 0, "key": 0}})
                elif params.get("stop") == 1:
                    await broadcast({"state": 4, "err": {"errcode": 0, "key": 0}})
                elif "setFeedratePct" in params:
                    await broadcast({"curFeedratePct": int(params["setFeedratePct"])})
    finally:
        clients.discard(ws)


# ------------------------------------------------------- Moonraker -----
async def solusp(request):
    data, size = bytes(ai_log), len(ai_log)
    want = request.headers.get("Range", "")
    if want.startswith("bytes=") and want.endswith("-") and want[6:-1].isdigit():
        start = int(want[6:-1])
        if start >= size:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        return web.Response(status=206, body=data[start:],
                            headers={"Content-Range": f"bytes {start}-{size - 1}/{size}"})
    if want == "bytes=0-0":
        return web.Response(status=206, body=data[:1], headers={"Content-Range": f"bytes 0-0/{size}"})
    return web.Response(body=data)


async def history(request):
    return web.json_response({"result": {"count": 0, "jobs": []}})


async def totals(request):
    return web.json_response({"result": {"job_totals": {"total_jobs": 0, "total_time": 0, "total_print_time": 0,
                                                        "total_filament_used": 0, "longest_job": 0,
                                                        "longest_print": 0}}})


async def missing(request):
    return web.json_response({"error": {"code": 404, "message": "Not found"}}, status=404)


SCENARIOS = {
    "suspect": "Creality AI grows suspicious, then pauses (101). About 3 minutes",
    "suspect-only": "Creality AI grows suspicious, but never pauses",
    "101": "Pause now: spaghetti (101)",
    "103": "Pause now: first layer problem (103)",
    "104": "Pause now: something on the bed (104)",
    "500": "Warning, keeps printing: spaghetti (500)",
    "503": "Warning, keeps printing: first layer (503)",
    "505": "Message: LiDAR not responding (505)",
    "2564": "A real printer error, for comparison (2564)",
    "clear": "Clear the code",
    "restart": "Start the print again from layer " + str(args.start),
}


async def scenario(request):
    global ai_task
    name = request.match_info["name"]
    if name in ("suspect", "suspect-only", "restart") or p.get("state") in (2, 4):
        if ai_task and not ai_task.done():
            ai_task.cancel()
        if name == "restart" or p.get("state") in (2, 4):
            new_print()
            await broadcast(dict(p))
    if name in ("suspect", "suspect-only"):
        ai_task = asyncio.create_task(suspect(pause=name == "suspect"))
    elif name in ("101", "103", "104"):
        await set_error(int(name), 5)
    elif name in ("500", "503", "505", "2564"):
        await set_error(int(name))
    elif name == "clear":
        await set_error(0)
    elif name != "restart":
        raise web.HTTPNotFound()
    raise web.HTTPFound("/")


async def page(request):
    state = {1: "printing", 5: "paused", 4: "stopped", 2: "finished"}.get(p.get("state"), p.get("state"))
    code = p.get("err", {}).get("errcode", 0)
    buttons = "".join(f'<form method="post" action="/scenario/{k}"><button>{v}</button></form>'
                      for k, v in SCENARIOS.items())
    running = "<br>Creality AI is suspicious of the print now." if ai_task and not ai_task.done() else ""
    html = f"""<!doctype html><meta name=viewport content="width=device-width"><meta http-equiv=refresh content=4>
<title>Fake K1C</title><style>body{{font:16px -apple-system,sans-serif;margin:24px;max-width:560px}}
button{{font:inherit;padding:10px 14px;margin:4px 0;width:100%;text-align:left;border-radius:10px;
border:1px solid #ccc;background:#f6f6f6;cursor:pointer}}</style>
<h2>Fake K1C</h2><p><b>{state}</b>, layer {p.get('layer')} of {p.get('TotalLayer')}, code {code}{running}</p>
{buttons}<p style="color:#666">Resume and Stop come from TDX. This page refreshes every 4 seconds.</p>"""
    return web.Response(text=html, content_type="text/html")


async def main():
    new_print()
    app = web.Application()
    app.add_routes([web.get("/", page), web.post("/scenario/{name}", scenario),
                    web.get("/server/files/logs/solusp.log", solusp),
                    web.get("/server/history/list", history), web.get("/server/history/totals", totals),
                    web.get("/{tail:.*}", missing)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", args.http_port).start()
    async with websockets.serve(client, "127.0.0.1", args.port, subprotocols=["wsslicer"]):
        print(f"fake K1C on ports {args.port} and {args.http_port}: layer {args.start} of {args.layers}, "
              f"one every {args.secs:g} s. Controls: http://127.0.0.1:{args.http_port}/", flush=True)
        await printer()


asyncio.run(main())
