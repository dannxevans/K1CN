"""Auto AI Management: stops a print that Creality AI is sure has failed, between set hours.

The settings (on or off, the hours, how sure) are in alerts.py with the rest. One print can go its own way, set from
TDX: "off" leaves it alone, "stop" stops it even with the setting off, "default" follows the setting. The hours and how
sure the AI must be are the setting's either way. A print's own choice is kept in DATA_DIR/overnight.json, so a restart
keeps it, and never carries over to the next print.

It goes by the scores in the AI's own log (see ai.py), and one that's high enough does it: good prints have stayed
under 40 %.
"""
import asyncio
import json
import logging
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from push import DATA_DIR, num

log = logging.getLogger("k1c-notify")

CHOICES = ("default", "off", "stop")
RUNNING = ("printing", "paused")
CONFIRM_SECS = 60         # how long the printer gets to show it has stopped before it's asked again
TRIES = 3
LOOK_SECS = 1


def in_hours(settings, now=None):
    """Whether `now` is between the two times, which can have midnight between them. Two the same is all day."""
    try:
        zone = ZoneInfo(settings["zone"]) if settings["zone"] else None
    except (OSError, ValueError, KeyError):         # KeyError: a zone this machine doesn't have
        zone = None
    at = datetime.fromtimestamp(time.time() if now is None else now, zone).strftime("%H:%M")
    start, end = settings["from"], settings["to"]
    if start < end:
        return start <= at < end
    return at >= start or at < end


def print_of(d):
    """The print as (file, when it started); 0 until the printer says when."""
    return d.get("printFileName") or None, int(num(d.get("printStartTime")) or 0)


def same(a, b):
    """Two of those are one print. A start the printer hasn't said yet could be any."""
    return bool(a and b and a[0] and a[0] == b[0] and (a[1] == b[1] or not a[1] or not b[1]))


class Overnight:
    def __init__(self, path=None):
        self.path = path or os.path.join(DATA_DIR, "overnight.json")
        self.file, self.start, self.choice = None, 0, "default"
        self.stopping = None      # the print it has asked the printer to stop
        self.told = None          # the print it has said it couldn't stop
        try:
            with open(self.path) as f:
                saved = json.load(f)
            if saved["choice"] in CHOICES:
                self.file, self.start, self.choice = saved["file"], int(saved["start"]), saved["choice"]
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, KeyError):
            log.warning("%s is unreadable; prints follow the overnight setting", self.path)

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"file": self.file, "start": self.start, "choice": self.choice}, f, indent=2)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ from TDX -----
    def choice_for(self, d):
        file, start = print_of(d)
        return self.choice if file and file == self.file and start == self.start else "default"

    def listing(self, d, job, settings):
        file = d.get("printFileName") if job in RUNNING else None
        return {"file": file, "choice": self.choice_for(d) if file else "default", **settings}

    def choose(self, body, d, job):
        """Sets what happens to the running print. Raises ValueError with a reason TDX can show."""
        file, start = print_of(d)
        if job not in RUNNING or not file:
            raise ValueError("There's no print running.")
        if body.get("file") != file:
            raise ValueError("The printer has started a different print.")
        if body.get("choice") not in CHOICES:
            raise ValueError("A print can be default, off or stop.")
        before = self.file, self.start, self.choice
        self.file, self.start, self.choice = file, start, body["choice"]
        try:
            self.save()
        except OSError as exc:
            self.file, self.start, self.choice = before
            raise ValueError(f"The notifier couldn't save that: {exc.strerror}.")
        log.info("overnight, this print: %s", self.choice)

    # --------------------------------------------------------- the printer -----
    def on_status(self, d, job):
        """A choice made before the printer said when the print started belongs to it once it does."""
        file, start = print_of(d)
        if job in RUNNING and self.file and file == self.file and start and not self.start:
            self.start = start
            try:
                self.save()
            except OSError as exc:
                log.warning("couldn't save the overnight choice (%s)", exc.strerror)

    def watching(self, d, settings, now=None):
        """Whether a high score would stop this print now."""
        choice = self.choice_for(d)
        return (choice == "stop" or choice == "default" and settings["on"]) and in_hours(settings, now)

    def due(self, d, found, settings, now=None):
        """The score to stop this print for, out of the AI's latest; None to leave it."""
        if not found or not self.watching(d, settings, now):
            return None
        score = max(found)
        return score if round(score * 100, 6) >= settings["sure"] else None

    def is_ours(self, d):
        """Whether the print that has just stopped was stopped from here, so its alert is sent from here too."""
        return same(self.stopping, print_of(d))

    async def stop(self, score, status, send, notify, name, where, printer, priority=5):
        """Stops the running print, makes sure of it and says so. `status` gives (data, job) as they are now."""
        this, self.stopping = print_of(status()[0]), None
        sure = f"{round(score * 100)} %"
        log.info("overnight: Creality AI is %s sure %s has failed; stopping it", sure, name)
        for attempt in range(TRIES):
            d, job = status()
            if job in RUNNING and same(print_of(d), this):
                before, self.stopping = self.stopping, this      # first, as the printer can answer before send is done
                try:
                    await send({"stop": 1})
                except Exception as exc:
                    self.stopping = before
                    log.warning("overnight: couldn't send Stop (%s), attempt %d", exc or type(exc).__name__, attempt + 1)
            until = time.monotonic() + CONFIRM_SECS
            while time.monotonic() < until:
                d, job = status()
                over = job in ("stopped", "idle") or num(d.get("state")) == 4 or not same(print_of(d), this)
                if over or job == "completed":
                    if self.stopping and job != "completed":
                        log.info("overnight: %s has stopped", name)
                        await notify(f"{printer}: the AI stopped the print",
                                     f"Creality AI was {sure} sure {where} had gone wrong, so the print was stopped.",
                                     priority, "stop_sign,eyes")
                    return
                await asyncio.sleep(LOOK_SECS)
        self.stopping = None         # stopped by hand later, it gets the usual alert
        if self.told != this:
            self.told = this
            await notify(f"{printer} hasn't stopped",
                         f"Creality AI is {sure} sure {where} has gone wrong, but the printer didn't stop when asked. "
                         f"Stop it in TDX or on the printer.", 5, "rotating_light")
