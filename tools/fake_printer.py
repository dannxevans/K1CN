#!/usr/bin/env python3
"""A pretend K1C for trying the notifier and TDX without a real printer.

Serves the printer's port-9999 WebSocket on this machine: a print of TOTAL layers that moves on a layer every
SECS seconds, and takes the pause, resume, stop and speed commands TDX and the layer rules send.

    python tools/fake_printer.py [--layers 40] [--secs 15] [--port 9999]

Then run the notifier with PRINTER_HOST=127.0.0.1.
"""
import argparse
import asyncio
import json
import time

import websockets

ap = argparse.ArgumentParser()
ap.add_argument("--layers", type=int, default=40)
ap.add_argument("--secs", type=float, default=15)
ap.add_argument("--port", type=int, default=9999)
ap.add_argument("--file", default="/usr/data/printer_data/gcodes/Test cube.gcode")
args = ap.parse_args()

clients = set()
p = {"state": 1, "printFileName": args.file, "layer": 1, "TotalLayer": args.layers, "printProgress": 0,
     "printLeftTime": args.layers * args.secs, "curFeedratePct": 100, "printJobTime": 0, "err": {"errcode": 0},
     "materialDetector1": 0, "nozzleTemp": "220.0", "targetNozzleTemp": 220, "bedTemp0": "60.0",
     "targetBedTemp0": 60, "lightSw": 1}


async def broadcast(changes):
    p.update(changes)
    print(time.strftime("%H:%M:%S"), json.dumps(changes))
    for ws in list(clients):
        try:
            await ws.send(json.dumps(changes))
        except Exception:
            clients.discard(ws)


async def printer():
    while True:
        await asyncio.sleep(args.secs * 100 / max(p["curFeedratePct"], 1))
        if p["state"] != 1:
            continue
        if p["layer"] >= args.layers:
            await broadcast({"state": 2, "printProgress": 100, "printLeftTime": 0})
            return
        layer = p["layer"] + 1
        await broadcast({"layer": layer, "printProgress": int(100 * (layer - 1) / args.layers),
                         "printLeftTime": int((args.layers - layer + 1) * args.secs)})


async def client(ws):
    clients.add(ws)
    print("client connected")
    try:
        async for raw in ws:
            if raw == "ok":
                continue
            msg = json.loads(raw)
            params = msg.get("params", {})
            if msg.get("method") == "get":
                await ws.send(json.dumps(p))
            elif msg.get("method") == "set":
                print("set", params)
                if params.get("pause") == 1 and p["state"] == 1:
                    await broadcast({"state": 5})
                elif params.get("pause") == 0 and p["state"] == 5:
                    await broadcast({"state": 1})
                elif params.get("stop") == 1:
                    await broadcast({"state": 4})
                elif "setFeedratePct" in params:
                    await broadcast({"curFeedratePct": int(params["setFeedratePct"])})
    finally:
        clients.discard(ws)


async def main():
    async with websockets.serve(client, "0.0.0.0", args.port, subprotocols=["wsslicer"]):
        print(f"fake K1C on port {args.port}: {args.layers} layers, one every {args.secs:g} s")
        await printer()
        await asyncio.sleep(3600)


asyncio.run(main())
