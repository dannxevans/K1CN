#!/usr/bin/env python3
"""Runs the notifier on this Mac against tools/fake_printer.py, with its alerts going to TDX in the iOS Simulator
through `xcrun simctl push` instead of Apple. For trying things out only; nothing here is used in the container.

    python tools/run_local.py SIMULATOR_UDID

The notifier listens on port 8099 as usual, so set TDX's notifier address to 127.0.0.1:8099. The Live Activity is
kept up by TDX itself while it's open; Apple's Live Activity pushes can't be sent to a simulator this way.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
if len(sys.argv) != 2:
    sys.exit(__doc__)
UDID = sys.argv[1]

os.environ.setdefault("PRINTER_HOST", "127.0.0.1")
os.environ.setdefault("NTFY_TOPIC", "")
os.environ.setdefault("SEND_STARTUP", "0")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="k1cn-"))

import notifier  # noqa: E402
import push as apple  # noqa: E402

notifier.AI_POLL_SECS = 10        # check Creality AI's log more often than the real one's 60 s


async def alert(self, title, body, priority=3, only=None):
    payload = {"aps": {"alert": {"title": title, "body": body}, "sound": "default",
                       "interruption-level": "time-sensitive" if priority >= 4 else "active"},
               "tdx": "printer"}
    done = await asyncio.to_thread(subprocess.run, ["xcrun", "simctl", "push", UDID, apple.APNS_TOPIC, "-"],
                                   input=json.dumps(payload).encode(), capture_output=True)
    if done.returncode:
        notifier.log.warning("simctl push failed: %s", done.stderr.decode().strip())
        return "simctl push failed"
    return None


apple.Push.alert = alert
asyncio.run(notifier.main())
