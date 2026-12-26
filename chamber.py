"""The case fan for a warm chamber: on full once the chamber is too warm for PLA or PETG, so a long print with the lid
on doesn't soften its filament before the nozzle and jam.

Only while printing, and only for PLA and PETG. Once on, the fan is left on: the print's own file turns it off at the
end. If it's turned down again it stays down for the rest of that print, but one that's off after a pause is turned
back on, as the printer may have done that itself. Where each print has got to is kept in DATA_DIR/fan.json, so a
restart doesn't turn it back up. The switch and the temperatures are in alerts.py, with
everything else the web page and TDX change.
"""
import asyncio
import json
import logging
import os
import re
import time
import urllib.request

from push import DATA_DIR, num

log = logging.getLogger("k1c-notify")

FULL = 95                 # percent: what counts as full on
CONFIRM_SECS = 30         # how long the printer has to show the fan on before it's asked again
TRIES = 3
SETTLE_SECS = 300         # how long the fan gets to bring the temperature down before an alert
REARM = 3                 # degrees the chamber must drop before the alert can go again
LOOKUP_SECS = 60          # between tries at finding out what's printing


def kinds(metadata):
    """What a file prints with, out of "pla", "petg" and "other", from Moonraker's details of it.

    A file lists every filament in the slicer, used or not, so only those with a length count."""
    types = [t.strip() for t in str(metadata.get("filament_type") or "").split(";") if t.strip()]
    used = [num(u) for u in str(metadata.get("filament_color_used") or "").split(",")]
    if len(used) == len(types) and any(used):
        types = [t for t, u in zip(types, used) if u]
    found = set()
    for t in types:
        words = re.findall("[A-Z]+", t.upper())
        found.add("petg" if "PETG" in words else "pla" if "PLA" in words else "other")
    return found


def printing_now(host, file):
    """What `file`, the print that's running, prints with. None if the printer doesn't say."""
    with urllib.request.urlopen(f"http://{host}:7125/server/history/list?limit=1&order=desc", timeout=5) as r:
        jobs = json.load(r).get("result", {}).get("jobs") or []
    if not jobs or jobs[0].get("status") != "in_progress" \
            or str(jobs[0].get("filename")).rsplit("/", 1)[-1] != str(file).rsplit("/", 1)[-1]:
        return None
    return kinds(jobs[0].get("metadata") or {}) or None


class Fan:
    def __init__(self, host, path=None):
        self.host = host
        self.path = path or os.path.join(DATA_DIR, "fan.json")
        self.job = None
        # waiting for the chamber to warm up, asked for, on, or left: turned down since, or it wouldn't come on
        self.state = "waiting"
        self.since = 0            # when it got to that state
        self.tries = 0
        self.alerted = 0          # the temperature an alert went for, until the chamber has cooled
        self.paused = False       # the print has been paused since its last status here
        self.kinds, self.looked = None, 0
        try:
            with open(self.path) as f:
                saved = json.load(f)
            if saved["state"] in ("waiting", "asked", "on", "left"):
                self.job, self.state = str(saved["job"]), saved["state"]
                self.since, self.alerted = float(saved["since"]), float(saved["alerted"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("%s isn't readable (%s); starting afresh", self.path, exc)

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"job": self.job, "state": self.state, "since": self.since, "alerted": self.alerted}, f)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("couldn't save %s (%s)", self.path, exc)

    def _now(self, state, now):
        self.state, self.since = state, now
        self._save()

    async def _material(self, d, now):
        if self.kinds is None and now - self.looked >= LOOKUP_SECS:
            self.looked = now
            try:
                self.kinds = await asyncio.to_thread(printing_now, self.host, d.get("printFileName"))
            except Exception as exc:
                log.warning("couldn't find out what's printing (%s)", exc)
            if self.kinds:
                log.info("printing with %s", " and ".join(sorted(self.kinds)))
        return self.kinds

    async def on_status(self, d, job, send, notify, name, printer, settings, now=None):
        now = time.time() if now is None else now
        if job == "paused":
            self.paused = True
        if job != "printing" or not settings["on"]:
            return
        key = f"{d.get('printFileName')}@{int(num(d.get('printStartTime')) or 0)}"
        if key != self.job:
            self.job, self.state, self.since, self.tries, self.alerted = key, "waiting", 0, 0, 0
            self.kinds, self.looked, self.paused = None, 0, False
        chamber, fan = num(d.get("boxTemp")), num(d.get("caseFanPct"))
        full = fan is not None and fan >= FULL
        paused, self.paused = self.paused, False
        if paused and self.state in ("asked", "on") and not full:
            self.tries = 0
            self._now("waiting", now)
        elif self.state == "on" and not full:
            log.info("the case fan was turned down to %s %%: leaving it for this print", fan)
            self._now("left", now)
        elif self.state == "asked" and full:
            self._now("on", now)
        elif self.state == "asked" and now - self.since >= CONFIRM_SECS:
            self._now("waiting" if self.tries < TRIES else "left", now)
            if self.state == "left":
                log.warning("the case fan didn't come on")
        if self.alerted and chamber is not None and chamber <= self.alerted - REARM:
            self.alerted = 0
            self._save()
        if chamber is None or chamber < min(settings["pla"], settings["petg"]):
            return
        material = await self._material(d, now)
        if not material or "other" in material:
            return
        which = "pla" if "pla" in material else "petg"        # the lower of the two if a print has both
        hot = settings[which + "_alert"]

        if self.state == "waiting" and chamber > settings[which]:
            if full:
                self._now("on", now)
            else:
                try:
                    await send({"gcodeCmd": "M106 P1 S255"})
                except Exception as exc:
                    log.warning("couldn't turn the case fan on (%s)", exc)
                    return                                    # tried again with the next status
                self.tries += 1
                self._now("asked", now)
                log.info("chamber at %g °C: case fan on for %s", chamber, name)

        if chamber >= hot and not self.alerted and self.state in ("on", "left") and now - self.since >= SETTLE_SECS:
            self.alerted = hot
            self._save()
            fan_is = "with the case fan on full" if full else f"and the case fan is at {round(fan or 0)} %"
            do = "Take the lid off, but keep the door closed." if "petg" in material else \
                 "Open the door or take the lid off."
            await notify(f"{printer}: chamber at {round(chamber)} °C", f"{name} is printing {fan_is}. {do}", 4,
                         "thermometer")
