#!/usr/bin/env python3
"""K1C notifier: ntfy and the TDX app.

Listens to the Creality K1C's built-in local WebSocket (port 9999, no root needed)
and sends a phone notification when a print pauses, finishes, stops, hits an error
or runs out of filament: through ntfy, and through Apple push to iPhones that
registered in TDX, which also get the print as a Live Activity.

Settings come from environment variables (see docker-compose.yml).
"""
import asyncio
import base64
import json
import logging
import math
import os
import time
import urllib.request

import websockets

import ai
import alerts
import chamber
import overnight
import pauses
import push as apple
import rules as layer_rules
import server
import thermals

PRINTER_HOST = os.environ["PRINTER_HOST"]
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()     # optional now that TDX gets alerts
PRINTER_NAME = os.environ.get("PRINTER_NAME", "K1C")
NOTIFY_ON = {s.strip() for s in os.environ.get(
    "NOTIFY_ON", "paused,runout,error,completed,stopped").split(",") if s.strip()}
SEND_STARTUP = os.environ.get("SEND_STARTUP", "1") == "1"
LOG_FRAMES = os.environ.get("LOG_FRAMES", "0") == "1"
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8099"))
# Early warnings from Creality AI's own log while printing (see ai.py)
AI_WATCH = os.environ.get("AI_WATCH", "1") == "1"
AI_WARN_AT = float(os.environ.get("AI_WARN_AT", "0.60"))
AI_SURE_AT = float(os.environ.get("AI_SURE_AT", "0.65"))
AI_POLL_SECS = 60

WS_URL = f"ws://{PRINTER_HOST}:9999"
POLL_SECS = 10          # ask the printer for a full status this often
STALE_SECS = 45         # reconnect if nothing arrives for this long
WATCH_KEYS = ("state", "printProgress", "dProgress", "layer", "TotalLayer",
              "printLeftTime", "materialDetector1", "materialStatus", "err", "printFileName")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("k1c-notify")


# ---------------------------------------------------------------- ntfy -----
def _header(text):
    """A header can't hold °, accents or emoji as they are; ntfy reads this form of them."""
    return text if text.isascii() else f"=?UTF-8?B?{base64.b64encode(text.encode()).decode()}?="


def _post(title, message, priority, tags):
    req = urllib.request.Request(
        f"{NTFY_SERVER}/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": _header(title), "Priority": str(priority), "Tags": tags},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


PUSH = None   # Apple push to TDX, set up in main()


async def notify(title, message, priority=3, tags="", ntfy_only=False):
    log.info("notify [%s] %s: %s", priority, title, message)
    if PUSH and not ntfy_only:
        await PUSH.alert(title, message, priority)
    if not NTFY_TOPIC:
        return
    for attempt in range(3):
        try:
            await asyncio.to_thread(_post, title, message, priority, tags)
            return
        except Exception as exc:  # network blip: retry a couple of times
            log.warning("ntfy send failed (%s), attempt %d", exc, attempt + 1)
            await asyncio.sleep(5 * (attempt + 1))


# --------------------------------------------------------- state logic -----
def num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def error_code(d):
    err = d.get("err")
    code = err.get("errcode", 0) if isinstance(err, dict) else err
    return num(code) or 0


# The K1C's code for no filament at its sensor, which it also reports when the filament comes out at a colour change
NO_FILAMENT = 200


def job_state(d):
    """Printer status from the K1C's telemetry.

    state: 1 printing, 5 paused, 4 stopped, 2 finished; 0/7/9 are brief
    in-between states at the start or end of a job, and 8 is heating back up
    to carry on after a pause. Creality AI's codes are not errors: with 101,
    103 and 104 the print is paused, waiting for you, and with the rest it
    carries on. A paused print stays paused whatever the printer reports, as
    it can still be resumed, and NO_FILAMENT never makes a print an error.
    """
    state = num(d.get("state"))
    code = error_code(d)
    can_carry_on = d.get("printFileName") and (state in (5, 8) or (state == 1 and code == NO_FILAMENT))
    if code and not ai.kind(code) and not can_carry_on:
        return "error"
    if not d.get("printFileName"):
        return "idle"
    progress = num(d.get("printProgress"))
    if progress is None:
        progress = num(d.get("dProgress"))
    left = num(d.get("printLeftTime"))
    # The K1C shows 100 % with a little time still left before it really ends
    still_running = state in (1, 5) and left is not None and left > 0
    if progress is not None and progress >= 100 and not still_running:
        return "completed"
    if state == 5:
        return "paused"
    if state == 4:
        return "stopped"
    if state == 1:
        return "printing"
    if state in (0, 7, 8, 9):
        return "processing"
    return "idle"


# A print that runs out pauses within this many seconds of its sensor emptying. One that empties later than this into
# a pause had its filament taken out, for a colour change.
RUNOUT_PAUSE_SECS = 10
RUNOUT_BLIP_SECS = 2        # with resuming after a blip on, filament that's back this soon hasn't run out


def runout(d):
    return num(d.get("materialDetector1")) == 1


def job_name(d):
    name = (d.get("printFileName") or "").rsplit("/", 1)[-1]
    for ext in (".gcode", ".3mf"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
    return name or "print"


def layer_text(d):
    layer, total = num(d.get("layer")), num(d.get("TotalLayer"))
    if layer and total:
        return f"layer {int(layer)} of {int(total)}"
    return ""


MOONRAKER_STATUS = {"completed": "completed", "cancelled": "stopped", "error": "error",
                    "klippy_shutdown": "error", "klippy_disconnect": "error", "interrupted": "error"}


def last_job_status():
    """How the printer's newest job ended, from Moonraker's history, if it ended in the last 10 minutes.

    The K1C can clear the file from its status the moment a print ends, so the notifier may never see the
    finished state itself; this tells a finished print from a stopped one when that happens."""
    url = f"http://{PRINTER_HOST}:7125/server/history/list?limit=1&order=desc"
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            jobs = json.load(r).get("result", {}).get("jobs") or []
    except Exception as exc:
        log.warning("couldn't read the print history (%s)", exc)
        return None
    if not jobs or not jobs[0].get("end_time") or time.time() - jobs[0]["end_time"] > 600:
        return None
    return MOONRAKER_STATUS.get(jobs[0].get("status"))


def minutes_left(d):
    left = apple.seconds_left(d)
    if left and left > 0:
        h, m = divmod(int(left // 60), 60)
        return f"{h} h {m} min left" if h else f"{m} min left"
    return ""


class Watcher:
    def __init__(self):
        self.data = {}
        self.last = None          # last job state we acted on
        self.runout_sent = False
        self.sensor_empty = None  # the filament sensor in the last status
        self.paused_at = None     # when the pause the print is in began; 0 if it was already paused on connecting
        self.swapping = False     # the filament was taken out while the print was paused
        self.err_sent = 0
        self.was_paused = False   # the print was paused, and may be heating back up to carry on
        self.job = {}             # the print in progress as last seen, for when it leaves the status
        self.rules = layer_rules.Rules()
        self.ws = None            # the printer connection, for the layer rules' commands
        self.alerts = alerts.Alerts(NOTIFY_ON, AI_WATCH, AI_WARN_AT, AI_SURE_AT)
        self.fan = chamber.Fan(PRINTER_HOST)
        self.thermals = thermals.Thermals(PRINTER_HOST)
        self.ai_warnings = ai.Warnings()
        self.overnight = overnight.Overnight()
        self.pauses = pauses.Pauses(PRINTER_HOST)
        self.cooldown = pauses.CoolDown()
        self.resumes = 0          # times this has seen a paused print carry on

    async def alert(self, which, title, message, priority, tags):
        """One of the built-in alerts, if it's on."""
        if self.alerts.on(which):
            await notify(title, message, self.alerts.priority(which, priority), tags)

    async def send(self, params):
        """One of the printer's `set` commands, the same ones TDX sends."""
        if not self.ws:
            raise ConnectionError("not connected to the printer")
        await self.ws.send(json.dumps({"method": "set", "params": params}))

    def status(self):
        return self.data, job_state(self.data)

    async def handle(self, frame):
        before = {k: self.data.get(k) for k in WATCH_KEYS}
        self.data.update(frame)
        d = self.data
        if LOG_FRAMES:
            changed = {k: d.get(k) for k in WATCH_KEYS if d.get(k) != before[k]}
            if changed:
                log.info("frame %s", json.dumps(changed, default=str))

        now = job_state(d)
        if now == "printing" != self.last and self.was_paused:
            self.resumes += 1          # before anything here waits, so read_ai never takes older scores as new
        if now in ("printing", "paused", "processing") and d.get("printFileName"):
            self.job = dict(d)
        elif now == "idle" and self.last in ("printing", "paused", "processing") and self.job:
            # The file went with no finished or stopped state in between: ask the history how it ended
            ended = await asyncio.to_thread(last_job_status)
            log.info("the print left the printer's status; its history says %s", ended)
            if ended:
                now, d = ended, dict(self.job)
                if ended == "completed":
                    d["printProgress"] = 100
            self.job = {}
        carried_on = self.pauses.is_ours(d)      # before anything here waits, as that ends when its alert is sent
        self.watch_swap(d, now)
        if PUSH:
            await PUSH.activity(d, now, job_name(d), self.swapping)
        await self.rules.on_status(d, now, self.send, notify, job_name(d), PRINTER_NAME)
        await self.alerts.on_status(d, now, notify, job_name(d), PRINTER_NAME)
        await self.cooldown.on_status(d, now, self.send, notify, job_name(d), PRINTER_NAME, self.alerts.pauses["cool"])
        await self.fan.on_status(d, now, self.send, notify, job_name(d), PRINTER_NAME, self.alerts.fan,
                                 cooling=self.cooldown.cooling)
        self.overnight.on_status(d, now)
        if self.last is None:          # first status after (re)connecting: baseline only
            self.last = now
            self.was_paused = now == "paused"
            self.runout_sent = runout(d)
            self.err_sent = error_code(d)
            log.info("printer status: %s (%s)", now, job_name(d) if d.get("printFileName") else "no job")
            return

        name, layer, left = job_name(d), layer_text(d), minutes_left(d)

        # Filament runout (sensor), sent once per runout; not for filament taken out during a pause
        if runout(d) and not self.runout_sent and not self.swapping:
            self.runout_sent = True
            if self.alerts.pauses["resume"]:
                self.pauses.start(self.ran_out(name, layer))
            else:
                await self.ran_out(name, layer, 0)
        elif not runout(d):
            self.runout_sent = False

        # Printer error or Creality AI finding, sent once per code
        code = error_code(d)
        if code and code != self.err_sent:
            self.err_sent = code
            await self.ai_code(code, name, layer)
            if not ai.kind(code) and not (code == NO_FILAMENT and self.swapping):
                if self.alerts.pauses["resume"] and code in pauses.SENSOR_ERRORS:
                    self.pauses.start(self.error(code, name, layer, RUNOUT_BLIP_SECS))
                else:
                    await self.error(code, name, layer)
        elif not code:
            self.err_sent = 0

        if now == self.last:
            return
        prev, self.last = self.last, now
        resumed = now == "printing" and self.was_paused
        self.was_paused = now == "paused" or (now == "processing" and self.was_paused)
        log.info("status %s -> %s", prev, now)

        ruled = self.rules.pause_was_ours() if now == "paused" else None
        if ruled and not runout(d):
            await notify(f"{PRINTER_NAME} paused at layer {ruled}",
                         f"{name} paused at layer {ruled}, as you asked. Resume on the printer or in TDX.",
                         5, "pause_button")
        elif now == "paused" and ai.kind(code) != ai.PAUSE and (not runout(d) or self.alerts.pauses["resume"]):
            self.pauses.start(self.pauses.look(
                self.status, self.send, lambda title, message, tags: self.alert("paused", title, message, 5, tags),
                notify, lambda: self.alerts.pauses, name, PRINTER_NAME))
        elif resumed and carried_on:
            pass
        elif resumed:
            await self.alert("resumed", f"{PRINTER_NAME} resumed", f"{name} {left}".strip(), 2, "arrow_forward")
        elif now == "printing" and prev in ("idle", "processing", "completed", "stopped"):
            await self.alert("started", f"{PRINTER_NAME} started", f"{name} {left}".strip(), 2, "printer")
        elif now == "completed":
            await self.alert("completed", f"{PRINTER_NAME}: print finished", f"{name} is done.", 3, "white_check_mark")
        elif now == "stopped" and prev in ("printing", "paused") and not self.overnight.is_ours(d):
            await self.alert("stopped", f"{PRINTER_NAME}: print stopped",
                             f"{name} was stopped at {layer or 'an unknown layer'}.", 4, "stop_sign")

    async def ran_out(self, name, layer, wait=RUNOUT_BLIP_SECS):
        """The runout alert, unless the filament is back within `wait` seconds."""
        await asyncio.sleep(wait)
        if runout(self.data) and not self.swapping:
            await self.alert("runout", f"{PRINTER_NAME}: filament ran out",
                             f"{name} paused at {layer or 'current layer'}. Load filament and resume.", 5, "warning")

    async def error(self, code, name, layer, wait=0):
        """The alert for a printer error. With a `wait` it's one the sensor causes, and a pause explains that itself."""
        if wait:
            await asyncio.sleep(wait)
            if job_state(self.data) == "paused" or error_code(self.data) != code:
                return
        await self.alert("error", f"{PRINTER_NAME}: error {int(code)}",
                         f"{name} {('at ' + layer) if layer else ''}. Check the printer screen.".strip(),
                         5, "rotating_light")

    def watch_swap(self, d, now):
        """Works out whether an empty sensor is a colour change rather than a runout."""
        was_empty, self.sensor_empty = self.sensor_empty, runout(d)
        if now != "paused":
            self.paused_at, self.swapping = None, False
            return
        if self.paused_at is None:
            self.paused_at = 0 if self.last is None else time.monotonic()
        if not self.sensor_empty:
            self.swapping = False
        elif was_empty is False and (not self.paused_at or time.monotonic() - self.paused_at > RUNOUT_PAUSE_SECS):
            self.swapping = True

    async def ai_code(self, code, name, layer):
        """An alert for one of Creality AI's codes in the status."""
        what = ai.kind(code)
        at = f"{name} at {layer}" if layer else name
        if what == ai.PAUSE:
            await self.alert("ai_paused", f"{PRINTER_NAME} paused: {ai.CODES[int(code)][1]}",
                             f"{ai.sentence(code)} {at}. Check the camera in TDX, then Resume or Stop.",
                             5, "pause_button,eyes")
        elif what == ai.WARN:
            await self.alert("ai_warning", f"{PRINTER_NAME}: {ai.CODES[int(code)][1]}",
                             f"{ai.sentence(code)} {at}. Have a look at the camera in TDX.", 4, "eyes")
        elif what == ai.INFO:
            await self.alert("ai_warning", f"{PRINTER_NAME}: {ai.CODES[int(code)][1]}", ai.sentence(code), 3, "eyes")

    async def ai_scores(self, found):
        """Creality AI's suspicions from its log. During the overnight hours one it's sure of stops the print;
        otherwise there are at most two alerts a print, before the AI would pause it itself."""
        d = self.data
        job = job_state(d)
        if job not in ("printing", "paused") or not found:
            return
        score = self.overnight.due(d, found, self.alerts.overnight)
        if score is not None:
            name, layer = job_name(d), layer_text(d)
            await self.overnight.stop(score, self.status, self.send, notify, name,
                                      f"{name} at {layer}" if layer else name, PRINTER_NAME,
                                      self.alerts.priority("stopped", 4))
            return
        if job != "printing":
            return
        key = f"{d.get('printFileName')}@{int(num(d.get('printStartTime')) or 0)}"
        limits = self.alerts.ai
        self.ai_warnings.set(limits["warn"] / 100, limits["sure"] / 100, limits["times"], limits["minutes"] * 60)
        alert = self.ai_warnings.check(key, found)
        if not alert:
            return
        level, score = alert
        name, layer = job_name(d), layer_text(d)
        at = f"{name} at {layer}" if layer else name
        sure = f"{round(score * 100)} %"
        if level == 1:
            await self.alert("ai_early", f"{PRINTER_NAME}: Creality AI suspects a problem",
                             f"It's {sure} sure {at} has gone wrong. Have a look at the camera in TDX.", 4, "eyes")
        else:
            await self.alert("ai_early", f"{PRINTER_NAME}: Creality AI is fairly sure of a problem",
                             f"It's {sure} sure {at} has gone wrong, and pauses the print if it gets surer. "
                             f"Check the camera in TDX.", 5, "eyes,warning")


async def watch_ai(w):
    """Reads Creality AI's log once a minute while a print is printing, for its suspicions."""
    reader = ai.Log(PRINTER_HOST)
    following = None
    while True:
        await asyncio.sleep(AI_POLL_SECS)
        following = await read_ai(w, reader, following)


async def read_ai(w, reader, following):
    """One look at the log. `following` is the stretch of printing the last look was in; the one this was in comes back.

    Scores only ever count for the stretch they came in: a new print, or one you resumed after looking at it, starts
    from the end of the log. When the AI has just paused the print itself, the scores it did that for are still read."""
    def stretch():
        return (*overnight.print_of(w.data), w.resumes)

    now, job = stretch(), job_state(w.data)
    wanted = w.alerts.on("ai_early") or w.overnight.watching(w.data, w.alerts.overnight)
    just_paused = job == "paused" and ai.kind(error_code(w.data)) == ai.PAUSE and following == now
    if not wanted or not (job == "printing" or just_paused):
        reader.offset = None
        return None
    if now != following:
        reader.offset, reader.rest = None, b""
    try:
        found = await asyncio.to_thread(reader.read)
    except Exception as exc:
        log.info("couldn't read Creality AI's log (%s)", exc)
        return now
    if found:
        log.info("Creality AI suspicions: %s", ", ".join(f"{s:.2f}" for s in found))
    if stretch() == now:
        await w.ai_scores(found)
    return now if job == "printing" else None


# ---------------------------------------------------------- WebSocket -----
async def run_once(w):
    async with websockets.connect(WS_URL, subprotocols=["wsslicer"], ping_interval=None,
                                  max_size=8 * 1024 * 1024, open_timeout=10) as ws:
        log.info("connected to %s", WS_URL)
        w.ws = ws
        last_rx = time.monotonic()

        async def poll():
            while True:
                try:
                    await ws.send(json.dumps({"method": "get", "params": {"ReqPrinterPara": 1}}))
                except Exception:
                    return
                await asyncio.sleep(POLL_SECS)
                if time.monotonic() - last_rx > STALE_SECS:
                    log.warning("no data for %ds, reconnecting", STALE_SECS)
                    await ws.close()
                    return

        poller = asyncio.create_task(poll())
        try:
            async for raw in ws:
                last_rx = time.monotonic()
                text = raw.decode("utf-8", "ignore") if isinstance(raw, (bytes, bytearray)) else raw
                if text == "ok":
                    continue
                try:
                    payload = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("ModeCode") == "heart_beat":
                    await ws.send("ok")          # the printer expects a plain "ok" back
                    continue
                await w.handle(payload)
        finally:
            poller.cancel()
            w.ws = None


async def main():
    global PUSH
    log.info("watching %s, notifying %s for: %s", PRINTER_HOST,
             f"ntfy topic {NTFY_TOPIC}" if NTFY_TOPIC else "TDX only (no ntfy topic)", ", ".join(sorted(NOTIFY_ON)))
    PUSH = apple.Push(apple.APNs.from_env(), apple.Devices(), PRINTER_NAME)
    w = Watcher()
    await server.serve(PUSH, PRINTER_NAME, LISTEN_PORT, w)
    if SEND_STARTUP:
        # ntfy only: TDX has its own test button, and a restart shouldn't buzz every iPhone
        await notify(f"{PRINTER_NAME} notifier running",
                     "You'll get an alert here when a print pauses, finishes or has a problem.", 2, "printer",
                     ntfy_only=True)
    asyncio.create_task(watch_ai(w))
    backoff = 5
    while True:
        try:
            await run_once(w)
            backoff = 5
        except Exception as exc:
            # Printer off or asleep: keep retrying quietly, up to once a minute
            log.info("printer not reachable (%s); retrying in %ds", exc.__class__.__name__, backoff)
        w.last = None   # re-baseline after reconnecting so nothing fires twice
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    asyncio.run(main())
