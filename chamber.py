"""The case fan for a warm chamber: faster the warmer it gets while PLA or PETG prints, so a long print with the lid on
doesn't soften its filament before the nozzle and jam, and no louder than it needs to be.

The fan has three speeds, each from its own temperature (alerts.py keeps them, with everything else the web page and TDX
change). It speeds up as soon as the chamber gets to a step, and slows down once it's COOLER degrees below that step.

A print's own file may put the fan on full as it starts; that's turned down to match. After that, a speed that isn't the
one asked for was set by hand, or by the file as it ends, so the fan is left alone for the rest of that print. One that's
off after a pause is put back, as the printer may have done that itself. Not every file turns the fan off at the end, so
that's done here too. Where the print has got to is kept in DATA_DIR/fan.json, so a restart changes none of this.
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

COOLER = 2                # degrees below a step before the fan slows down
FULL = 95                 # percent: what an alert calls full
SAME = 3                  # percent either way that still counts as the speed asked for
CONFIRM_SECS = 30         # how long the printer has to show the speed before it's asked again
TRIES = 3
SETTLE_SECS = 300         # how long the fan gets to bring the temperature down before an alert
REARM = 3                 # degrees the chamber must drop before the alert can go again
AIM = {"pla": 35, "petg": 40}     # what the chamber should be kept to, shown as its target on the web page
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


def rule(material):
    """Whose temperatures a print goes by: the lower of the two if it has both, None if it has anything else."""
    if not material or "other" in material:
        return None
    return "pla" if "pla" in material else "petg"


def print_key(d):
    return f"{d.get('printFileName')}@{int(num(d.get('printStartTime')) or 0)}"


def step(chamber, temps, now):
    """Which step the fan should be on, from 0 (off), when it's on `now`."""
    up = sum(chamber >= t for t in temps)
    while now > up and chamber <= temps[now - 1] - COOLER:
        now -= 1
    return max(now, up)


class Fan:
    # What's kept about the print
    NEW = {"job": None,
           "step": 0,
           "asked": None,         # the speed asked for, None before the first
           "seen": False,         # the printer has shown that speed
           "left": False,         # changed by hand, or it wouldn't change: not touched again in this print
           "since": 0,            # when `asked`, `seen` or `left` last changed
           "opened": False,       # the file's own speed has been turned down
           "alerted": 0}          # the temperature an alert went for, until the chamber has cooled

    def __init__(self, host, path=None):
        self.host = host
        self.path = path or os.path.join(DATA_DIR, "fan.json")
        self.at = dict(self.NEW)
        self.tries = 0
        self.paused = False       # the print has been paused since its last status here
        self.kinds, self.looked, self.looked_for = None, 0, None
        try:
            with open(self.path) as f:
                saved = json.load(f)
            self.at = {k: saved[k] for k in self.NEW}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("%s isn't readable (%s); starting afresh", self.path, exc)

    def _set(self, **changes):
        self.at.update(changes)
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.at, f)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("couldn't save %s (%s)", self.path, exc)

    def aim(self, d, job):
        """The chamber's target for this print, and when the print began. None if it has none."""
        which = rule(self.kinds) if job in ("printing", "paused") and self.looked_for == print_key(d) else None
        return (AIM[which], num(d.get("printStartTime")) or 0) if which else None

    async def _material(self, d, now):
        if self.looked_for != print_key(d):
            self.kinds, self.looked, self.looked_for = None, 0, print_key(d)
        if self.kinds is None and now - self.looked >= LOOKUP_SECS:
            self.looked = now
            try:
                self.kinds = await asyncio.to_thread(printing_now, self.host, d.get("printFileName"))
            except Exception as exc:
                log.warning("couldn't find out what's printing (%s)", exc)
            if self.kinds:
                log.info("printing with %s", " and ".join(sorted(self.kinds)))
        return self.kinds

    def _check(self, d, fan, paused, now):
        """Compares the fan with the speed asked for. Afterwards `asked` is None if it's to be asked again."""
        at = self.at
        same = abs(fan - at["asked"]) <= SAME
        if same:
            if not at["seen"]:
                self.tries = 0
                self._set(seen=True, since=now)
        elif paused and (fan <= SAME or not at["seen"]):
            self.tries = 0
            self._set(asked=None)
        elif not at["seen"]:
            if now - at["since"] < CONFIRM_SECS:
                return
            if self.tries < TRIES:
                self._set(asked=None)
            else:
                log.warning("the case fan didn't change to %d %%: leaving it for this print", at["asked"])
                self._set(left=True, since=now)
        elif not at["opened"] and fan > SAME and (num(d.get("layer")) or 0) <= 1:
            self._set(asked=None, opened=True)
        else:
            log.info("the case fan was changed to %d %%: leaving it for this print", fan)
            self._set(left=True, since=now)

    async def _over(self, d, send, now):
        """Turns the fan off after the print, if it's still at the speed asked for."""
        at, fan = self.at, num(d.get("caseFanPct"))
        if at["left"] or not at["asked"] or fan is None:
            return
        if abs(fan - at["asked"]) <= SAME:
            try:
                await send({"gcodeCmd": "M106 P1 S0"})
            except Exception as exc:
                log.warning("couldn't turn the case fan off (%s)", exc)
                return                                        # tried again with the next status
            log.info("the print is over: case fan off")
        self._set(left=True, since=now)

    async def on_status(self, d, job, send, notify, name, printer, settings, now=None, cooling=False):
        """Sets the fan with each status while printing, and in a pause that's `cooling` down (see pauses.py)."""
        now = time.time() if now is None else now
        if job in ("printing", "paused"):
            await self._material(d, now)
        if not settings["on"]:
            if self.at["job"]:
                self._set(**self.NEW)             # switched back on, it takes the fan over again
            return
        cooling = cooling and job == "paused"
        if job in ("paused", "processing") and not cooling:
            self.paused = True
        if job in ("completed", "stopped"):
            await self._over(d, send, now)
        if job != "printing" and not cooling:
            return
        key = print_key(d)
        if key != self.at["job"]:
            self._set(**{**self.NEW, "job": key})
            self.tries, self.paused = 0, False
        chamber, fan = num(d.get("boxTemp")), num(d.get("caseFanPct"))
        if chamber is None or fan is None:
            return
        which = rule(self.kinds)
        if not which:
            return
        paused, self.paused = self.paused, False
        at = self.at
        if not at["left"] and at["asked"] is not None:
            self._check(d, fan, paused, now)

        if not at["left"]:
            level = step(chamber, [settings[which + s] for s in ("_low", "_mid", "")], at["step"])
            speed = [0, settings["speed_low"], settings["speed_mid"], settings["speed_high"]][level]
            if at["asked"] is None and abs(fan - speed) <= SAME:
                self._set(step=level, asked=speed, seen=True, since=now)
            elif speed != at["asked"]:
                try:
                    await send({"gcodeCmd": f"M106 P1 S{round(speed * 255 / 100)}"})
                except Exception as exc:
                    log.warning("couldn't change the case fan (%s)", exc)
                    return                                    # tried again with the next status
                self.tries = self.tries + 1 if at["asked"] is None else 1
                self._set(step=level, asked=speed, seen=False, since=now)
                log.info("chamber at %g °C: case fan to %d %% for %s", chamber, speed, name)
            elif level != at["step"]:
                self._set(step=level)

        if at["alerted"] and chamber <= at["alerted"] - REARM:
            self._set(alerted=0)
        hot = settings[which + "_alert"]
        if job == "printing" and chamber >= hot and not at["alerted"] and (at["left"] or at["seen"]) and now - at["since"] >= SETTLE_SECS:
            self._set(alerted=hot)
            fan_is = "with the case fan on full" if fan >= FULL else \
                     f"and the case fan is at {round(fan)} %" if fan > SAME else "and the case fan is off"
            do = "Take the lid off, but keep the door closed." if "petg" in self.kinds else \
                 "Open the door or take the lid off."
            await notify(f"{printer}: chamber at {round(chamber)} °C", f"{name} is printing {fan_is}. {do}", 4,
                         "thermometer")
