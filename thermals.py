"""The temperatures on the alerts page: what's hot now, and the last ten minutes.

It only reads. Moonraker keeps ten minutes of history, but that's a big answer for a printer that's busy printing, so
it's read once when the page is opened; after that each look adds the current readings to what's already here."""
import json
import threading
import time
import urllib.parse
import urllib.request
from collections import deque

EVERY = 5            # seconds between points
KEEP = 600           # seconds of history
GAP = 30             # with nobody looking for this long, read the printer's own history again

CASE = "temperature_sensor chassis"
# Moonraker's name for it, the page's, and where its power is
SENSORS = [("extruder", "Extruder", "power"), ("heater_bed", "Heater bed", "power"),
           ("temperature_fan main_board", "Main board", "speed"), (CASE, "Case", None)]


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r).get("result") or {}


def _tidy(v):
    return round(v, 1) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class Thermals:
    def __init__(self, host, get=_get, clock=time.time):
        self.base = f"http://{host}:7125"
        self.get, self.clock = get, clock
        self.points = deque()          # (time, {sensor: (temperature, target)}), oldest first
        self.rows, self.read_at = [], 0
        self.lock = threading.Lock()   # two pages open at once share one look at the printer

    def _now(self, aim):
        """The current readings, by sensor: temperature, target, power 0-1. The printer has no target for the case."""
        names = "&".join(urllib.parse.quote(name) for name, _, _ in SENSORS)
        status = self.get(f"{self.base}/printer/objects/query?{names}").get("status") or {}
        return {name: (_tidy(s.get("temperature")), aim and aim[0] if name == CASE else _tidy(s.get("target")) or None, s.get(power) if power else None)
                for name, _, power in SENSORS if (s := status.get(name))}

    def _history(self, at, now, aim):
        """What Moonraker kept, one reading a second, thinned to one every EVERY seconds."""
        store = self.get(f"{self.base}/server/temperature_store")
        points = {}
        for name, (_, target, _) in now.items():
            kept = store.get(name) or {}
            temps, targets = kept.get("temperatures") or [], kept.get("targets") or []
            for ago in range(EVERY, min(len(temps), KEEP) + 1, EVERY):
                temp = _tidy(temps[-ago])
                was = _tidy(targets[-ago]) if len(targets) >= ago else None
                if name == CASE and aim and at - ago >= aim[1]:
                    was = target
                # The K1C keeps 0 for the bed's target: near today's target, that's what it was heating to
                elif name != CASE and not was and target and temp is not None and abs(temp - target) <= 5:
                    was = target
                points.setdefault(at - ago, {})[name] = (temp, was or None)
        return deque(sorted(points.items()))

    def listing(self, aim=None):
        """`aim` is the case's target and when it began, from chamber.py."""
        with self.lock:
            at = self.clock()
            if not self.rows or not 0 <= at - self.read_at < EVERY - 1:
                now = self._now(aim)
                if not self.points or not 0 <= at - self.points[-1][0] < GAP:
                    self.points = self._history(at, now, aim)
                self.points.append((at, {name: v[:2] for name, v in now.items()}))
                while self.points[0][0] < at - KEEP:
                    self.points.popleft()
                self.rows = [(name, label, now[name]) for name, label, _ in SENSORS if name in now]
                self.read_at = at
            return {"seconds": [round(t - self.read_at) for t, _ in self.points], "at": round(self.read_at),
                    "sensors": [{"name": label, "actual": temp, "target": target,
                                 "power": None if power is None else round(power * 100),
                                 "temperatures": [p.get(name, (None, None))[0] for _, p in self.points],
                                 "targets": [p.get(name, (None, None))[1] for _, p in self.points]}
                                for name, label, (temp, target, power) in self.rows]}
