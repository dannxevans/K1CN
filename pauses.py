"""Why a print paused, carrying on after a sensor blip, and cooling down when a pause is left.

The K1C pauses the moment its filament sensor loses the filament, even for a few thousandths of a second, and only its
own log (klippy.log) says that's what happened. The two switches are in alerts.py with the rest.

Resume after a sensor blip: when the log shows the filament was back within BLIP_SECS, and it then stays for WAIT_SECS,
the print is resumed. Anything else stays paused: filament that's really gone, a pause from you, a rule, the file or
Creality AI, the third blip within WINDOW_SECS, or a log that can't be read.

Cool down: after COOL_SECS paused, the nozzle heater and the part and side fans are turned off, once in each pause. The
bed is never touched, as the print would come loose. When the print carries on the fans get their speeds back, and the
nozzle its temperature if the printer hasn't seen to that.
"""
import asyncio
import logging
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime

import ai
from overnight import print_of, same
from push import num

log = logging.getLogger("k1c-notify")

LOG_BYTES = 200_000       # over a minute of the log
LOOK_SECS = 3             # for the printer to write the pause down
LOOKS = 3
FRESH_SECS = 60           # a pause in the log older than this is an earlier one
BLIP_SECS = 1.0
CAUSE_SECS = 5            # the sensor's event comes this soon before the pause
ASKED_SECS = 30           # a pause that was asked for can wait for the moves already planned
WAIT_SECS = 10
WINDOW_SECS = 600
MOST_BLIPS = 3
CONFIRM_SECS = 30
TRIES = 2
HEAT_SECS = 300           # how long the nozzle gets to heat back up
STEP_SECS = 1

COOL_SECS = 900
COOL_CONFIRM_SECS = 10
COOL_TRIES = 3
NOZZLE_WAIT_SECS = 3      # for the printer to set the nozzle's temperature itself when it resumes
HOT = 150                 # a nozzle target of this or more is a printing one; the printer pauses at 140

SENSOR_ERRORS = (116, 200)      # the codes the printer shows while its sensor has it paused

LINE = re.compile(r"^\[\w+ *\] (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) (.*)$", re.M)
PAUSES = re.compile(r"^(PAUSE|M600|M601|M0|M25|M226)\b", re.I)


# ------------------------------------------------------------ the printer's log -----
def why(text):
    """What the end of klippy.log says the print paused for, and where in the file it was: (reason, position).

    "blip": the sensor lost the filament and had it back within BLIP_SECS, and hasn't lost it since.
    "sensor": the sensor lost it for longer. "asked": something sent a pause. None with a position: none of those.
    (None, None): there's no pause at the end of this."""
    exited = position = last = None
    lost, asked, states = [], [], []
    for m in LINE.finditer(text):
        at, what = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S,%f").timestamp(), m[2]
        last = at
        if "Exiting SD card print" in what:
            found = re.search(r"position (\d+)", what)
            exited, position = at, int(found[1]) if found else None
        elif "Starting SD card print" in what:
            exited = position = None
        elif "runout event detected" in what:
            lost.append(at)
        elif "_button_handler" in what:
            state = re.search(r"state:(\d)", what)
            if state:
                states.append((at, state[1]))
        elif "pause_resume/pause" in what:
            asked.append(at)
    if exited is None or position is None or last - exited > FRESH_SECS:
        return None, None
    if any(exited - ASKED_SECS <= at <= last for at in asked):
        return "asked", position
    cause = [at for at in lost if exited - CAUSE_SECS <= at <= exited]
    if not cause:
        return None, position
    since = [(at, state) for at, state in states if at >= cause[-1] - 0.1]
    back = len(since) >= 2 and since[0][1] == "0" and since[-1][1] == "1" and since[-1][0] - since[0][0] <= BLIP_SECS
    return "blip" if back else "sensor", position


def _range(url, start, end):
    """(bytes start to end, the file's size). Only ever that much: the printer sends the whole file if it doesn't
    understand what it's asked for, which is a lot of work for it in the middle of a print."""
    req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        size = ai._total(r.headers.get("Content-Range"))
        if r.status != 206 or size is None:
            raise OSError("the printer didn't send just the part asked for")
        return r.read(end - start + 1), size


class Printer:
    """What's read from the printer to explain a pause."""

    def __init__(self, host):
        self.files = f"http://{host}:7125/server/files"

    def end_of_log(self):
        url = f"{self.files}/logs/klippy.log"
        _, size = _range(url, 0, 0)
        return _range(url, max(0, size - LOG_BYTES), size - 1)[0].decode("utf-8", "replace")

    def file_pauses(self, file, position):
        """Whether the last thing the file did before `position` was pause."""
        path = file.split("/gcodes/", 1)[-1].lstrip("/")
        body, _ = _range(f"{self.files}/gcodes/{urllib.parse.quote(path)}", max(0, position - 2000), position)
        lines = [line.split(";")[0].strip() for line in body.decode("utf-8", "replace").splitlines()]
        return any(PAUSES.match(line) for line in [line for line in lines if line][-2:])


def empty(d):
    return num(d.get("materialDetector1")) == 1


def error_of(d):
    err = d.get("err")
    return int(num(err.get("errcode") if isinstance(err, dict) else err) or 0)


def about(secs):
    m = max(1, round(secs / 60))
    return "about a minute" if m == 1 else f"about {m} minutes"


# --------------------------------------------------------- a sensor blip -----
class Pauses:
    def __init__(self, host):
        self.printer = Printer(host)
        self.blips = []           # when the last few were
        self.ours = None          # the print being resumed from here, until its alert is sent
        self.tasks = set()

    def start(self, task):
        task = asyncio.create_task(task)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def is_ours(self, d):
        """Whether the print that's carrying on was resumed from here, so its alert is sent from here too."""
        return same(self.ours, print_of(d))

    async def _why(self, file, paused):
        for _ in range(LOOKS):
            await asyncio.sleep(LOOK_SECS)
            if not paused():
                break
            try:
                reason, position = why(await asyncio.to_thread(self.printer.end_of_log))
                if position is None:
                    continue
                # A file's own pause is never carried on from, even if the sensor blipped just before it
                if reason in (None, "blip") and await asyncio.to_thread(self.printer.file_pauses, file, position):
                    reason = "file"
                return reason, position
            except Exception as exc:
                log.warning("couldn't read why the print paused (%s)", exc or type(exc).__name__)
        return None, None

    async def look(self, status, send, alert, notify, settings, name, printer):
        """Finds out why the print has just paused, and says so or carries on.

        `status` gives (data, job) as they are now, `alert` sends the paused alert if it's on, and `settings` gives
        PAUSES in alerts.py. Runouts, rules and Creality AI's pauses have alerts of their own."""
        this, began = print_of(status()[0]), time.monotonic()

        def paused():
            d, job = status()
            return job == "paused" and same(print_of(d), this)

        layer = int(num(status()[0].get("layer")) or 0)
        at = f"{name} paused at layer {layer}" if layer else f"{name} paused"
        reason, position = await self._why(this[0], paused)
        d, _ = status()
        if not paused() or empty(d) or ai.kind(error_of(d)) == ai.PAUSE:
            return
        log.info("%s: %s", at, reason or "no reason found")
        if reason == "file":
            await alert(f"{printer} paused: swap filament",
                        f"{at}. Swap filament on the printer screen, then resume.", "pause_button,art")
            return
        if reason == "blip":
            now = time.monotonic()
            self.blips = [t for t in self.blips if now - t < WINDOW_SECS] + [now]
            if len(self.blips) >= MOST_BLIPS:
                await alert(f"{printer} paused: check the filament",
                            f"The sensor has blipped {len(self.blips)} times in {WINDOW_SECS // 60} minutes. "
                            f"The filament may be catching.", "pause_button,warning")
                return
            if settings()["resume"]:
                if await self._carry_on(status, paused, send, notify, settings, this, position, began, at, printer):
                    return
            elif paused():
                await alert(f"{printer} paused", f"{at} after a sensor blip.", "pause_button")
                return
        if paused():
            await alert(f"{printer} paused", f"{at}.", "pause_button")

    async def _carry_on(self, status, paused, send, notify, settings, this, position, began, at, printer):
        """Resumes the print if the filament stays put. False if it should be left paused and said so."""
        until = time.monotonic() + WAIT_SECS
        while True:
            d, _ = status()
            code = error_of(d)
            if not paused():
                return True               # resumed or stopped by hand
            if empty(d) or not settings()["resume"] or code and code not in SENSOR_ERRORS and ai.kind(code) != ai.WARN:
                return False
            if time.monotonic() >= until:
                break
            await asyncio.sleep(STEP_SECS)
        try:
            again = why(await asyncio.to_thread(self.printer.end_of_log))
        except Exception as exc:
            log.warning("couldn't check the sensor again (%s)", exc or type(exc).__name__)
            return False
        if again != ("blip", position):
            return False
        if not paused():
            return True
        try:
            for _ in range(TRIES):
                self.ours = this          # first, as the printer can answer before send is done
                try:
                    await send({"pause": 0})
                    log.info("%s for a sensor blip: resuming it", at)
                except Exception as exc:
                    log.warning("couldn't resume the print (%s)", exc or type(exc).__name__)
                if await self._until(lambda: not paused(), CONFIRM_SECS):
                    break
            else:
                await notify(f"{printer} hasn't carried on",
                             f"{at} after a sensor blip, but the printer didn't resume when asked. "
                             f"Resume it in TDX or on the printer.", 5, "rotating_light")
                return True
            await self._until(lambda: status()[1] not in ("processing", "error"), HEAT_SECS)
            d, job = status()
            if job == "printing" and same(print_of(d), this):
                await notify(f"{printer} carried on after a sensor blip",
                             f"{at} for {about(time.monotonic() - began)}.", 2, "arrow_forward")
            return True
        finally:
            self.ours = None

    async def _until(self, done, secs):
        until = time.monotonic() + secs
        while not done():
            if time.monotonic() >= until:
                return False
            await asyncio.sleep(STEP_SECS)
        return True


# ------------------------------------------------------- a pause left waiting -----
class CoolDown:
    PARTS = {"nozzle": ("targetNozzleTemp", "nozzle"), "part": ("modelFanPct", "part fan"),
             "side": ("auxiliaryFanPct", "side fan")}
    FANS = {"part": 0, "side": 2}

    def __init__(self):
        self.nozzle = 0           # the nozzle's target when the print was last printing
        self._reset()

    def _reset(self):
        self.this = None          # the paused print
        self.began = 0            # when it paused
        self.since = 0            # the same, or when `mark` last changed
        self.mark = None          # the filament and the nozzle's target: a change means someone's at the printer
        self.was = None           # what was on, once it's being turned off
        self.on = set()           # what still is
        self.tries, self.asked = 0, 0
        self.done = False
        self.left = None          # when the print began to carry on

    def _read(self, d, part):
        return num(d.get(self.PARTS[part][0])) or 0

    @staticmethod
    def _command(part, value):
        if part == "nozzle":
            return {"nozzleTempControl": int(value)}
        return {"gcodeCmd": f"M106 P{CoolDown.FANS[part]} S{round(value * 255 / 100)}"}

    async def _send(self, send, part, value):
        try:
            await send(self._command(part, value))
        except Exception as exc:
            log.warning("couldn't change the %s (%s)", self.PARTS[part][1], exc or type(exc).__name__)

    async def on_status(self, d, job, send, notify, name, printer, on, now=None):
        now = time.monotonic() if now is None else now
        if job != "paused":
            await self._carry_on(d, job, send, now)
            return
        self.left = None
        if not same(self.this, print_of(d)):
            self._reset()
            self.this, self.began, self.since = print_of(d), now, now
        if self.done:
            return
        if self.was is None:
            mark = empty(d), self._read(d, "nozzle")
            if mark != self.mark:
                self.mark, self.since = mark, now
            if not on or now - self.since < COOL_SECS:
                return
            self.was = {part: self._read(d, part) for part in self.PARTS if self._read(d, part) > 1}
            self.on = set(self.was)
        self.on = {part for part in self.on if self._read(d, part) > 1}     # once off, it's not turned off again
        if self.on and self.tries and now - self.asked < COOL_CONFIRM_SECS:
            return
        if self.on and self.tries < COOL_TRIES:
            self.tries, self.asked = self.tries + 1, now
            log.info("still paused: turning off the %s", ", ".join(self.PARTS[part][1] for part in sorted(self.on)))
            for part in sorted(self.on):
                await self._send(send, part, 0)
            return
        self.done = True
        await notify(f"{printer} still paused", self._says(d, name, now), 5, "pause_button,warning")

    def _says(self, d, name, now):
        def these(parts):
            words = [self.PARTS[part][1] for part in self.PARTS if part in parts]
            return (" and ".join([", ".join(words[:-1]), words[-1]] if len(words) > 1 else words),
                    "are" if len(words) > 1 else "is")

        layer = int(num(d.get("layer")) or 0)
        text = f"{name} has been paused{f' at layer {layer}' if layer else ''} for {round((now - self.began) / 60)} minutes."
        off = set(self.was) - self.on
        if off:
            words, verb = these(off)
            bed = ", and the bed is still on" if num(d.get("targetBedTemp0")) else ""
            text += f" The {words} {verb} now off{bed}."
        if self.on:
            words, verb = these(self.on)
            text += f" The {words} {verb} still on: the printer didn't turn {'them' if verb == 'are' else 'it'} off."
        return text

    async def _carry_on(self, d, job, send, now):
        """Puts back what was turned off, once the print is printing again."""
        target = self._read(d, "nozzle")
        if self.was is None or job not in ("processing", "printing", "error") or not same(self.this, print_of(d)):
            if self.this:
                self._reset()
            if job == "printing" and target >= HOT:
                self.nozzle = target
            return
        if job != "printing":
            return                    # heating up, or on its way to being stopped
        if self.left is None:
            self.left = now
            for part in self.FANS:
                if self.was.get(part) and self._read(d, part) <= 1:
                    await self._send(send, part, self.was[part])
        if target >= HOT or not self.nozzle or "nozzle" not in self.was:
            self._reset()
        elif now - self.left >= NOZZLE_WAIT_SECS:
            log.info("the nozzle is still off: heating it to %d °C to carry on", self.nozzle)
            await self._send(send, "nozzle", self.nozzle)
            self._reset()

    @property
    def cooling(self):
        """Whether the pause has gone on long enough for things to be turned off."""
        return self.was is not None
