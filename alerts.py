"""Which alerts are sent, and Danny's own ones: what the notifier's web page and TDX change.

Only what was changed there is kept, in DATA_DIR/alerts.json. Anything not changed follows NOTIFY_ON, AI_WATCH,
AI_WARN_AT and AI_SURE_AT, and the page wins where both say something. Changes apply straight away.

Own alerts work on every print, unlike TDX's layer rules, and never send anything to the printer. The case fan's
settings, Auto AI Management's and those for a paused print are kept here too; chamber.py, overnight.py and pauses.py do
the work.
"""
import copy
import json
import logging
import math
import os
import re
import time
import uuid
from zoneinfo import available_timezones

from push import DATA_DIR, num, seconds_left

log = logging.getLogger("k1c-notify")

# id: (name on the page, group, urgent unless changed, the NOTIFY_ON word that turns it on)
BUILT_IN = {
    "paused": ("Paused", "print", True, "paused"),
    "runout": ("Filament ran out", "print", True, "runout"),
    "error": ("Printer error", "print", True, "error"),
    "stopped": ("Stopped", "print", True, "stopped"),
    "completed": ("Finished", "print", False, "completed"),
    "started": ("Started", "print", False, "started"),
    "resumed": ("Resumed", "print", False, "resumed"),
    "ai_paused": ("Paused by the AI", "ai", True, "paused"),
    "ai_warning": ("Warning from the AI", "ai", True, "error"),
    "ai_early": ("AI suspects a problem", "early", True, "error"),
}
# kind: (what it says on the page, unit, lowest, highest, suggested)
KINDS = {
    "progress": ("Progress reaches", "%", 1, 99, 50),
    "minutes_left": ("Time left gets to", "min", 1, 1440, 30),
    "layer": ("Print reaches layer", "", 1, 5000, 2),
    "paused_for": ("Still paused after", "min", 1, 720, 15),
    "chamber_above": ("Chamber goes over", "°C", 25, 80, 45),
    "bed_below": ("Print over and bed down to", "°C", 20, 90, 35),
}
AI_LIMITS = {"warn": (1, 99), "sure": (1, 99), "times": (1, 5), "minutes": (1, 60)}
# The case fan's three speeds (%), and for each filament the chamber temperature (°C) each one starts from, with the
# fastest under the filament's own name, and the one that's too warm even so
FAN = {"on": True, "speed_low": 20, "speed_mid": 50, "speed_high": 100,
       "pla_low": 33, "pla_mid": 38, "pla": 40, "pla_alert": 42,
       "petg_low": 38, "petg_mid": 44, "petg": 46, "petg_alert": 48}
# What has to go up from left to right, and the lowest and highest each can be
FAN_ROWS = {"The fan speed": (("speed_low", "speed_mid", "speed_high"), 10, 100),
            "PLA's temperature": (("pla_low", "pla_mid", "pla", "pla_alert"), 25, 70),
            "PETG's temperature": (("petg_low", "petg_mid", "petg", "petg_alert"), 25, 70)}
# Auto AI Management: the hours it works between, in time zone `zone` (whoever set them sends theirs; the
# machine's own until then), and how sure (%) Creality AI must be
OVERNIGHT = {"on": False, "from": "22:00", "to": "07:00", "sure": 75, "zone": ""}
OVERNIGHT_SURE = (60, 95)

# A paused print: resuming it after a sensor blip, and turning the nozzle and fans off when it's left (see pauses.py)
PAUSES = {"resume": False, "cool": False}
MOST = 30                  # own alerts
CHAMBER_REARM = 3          # degrees the chamber must drop before its alert can go again


def _whole(v, low, high, what):
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number.")
    if not math.isfinite(f) or f != int(f) or not low <= f <= high:
        raise ValueError(f"{what} must be a whole number from {low} to {high}.")
    return int(f)


def _flag(v):
    if not isinstance(v, bool):
        raise ValueError("On and urgent are true or false.")
    return v


def _clean(body):
    """One of Danny's own alerts, checked. Raises ValueError with a reason the page can show."""
    kind = body.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("Choose when to send it.")
    label, _, low, high, _ = KINDS[kind]
    return {"kind": kind, "value": _whole(body.get("value"), low, high, f"“{label}”"),
            "name": " ".join(str(body.get("name") or "").split())[:60],
            "urgent": _flag(body.get("urgent", False)), "on": _flag(body.get("on", True))}


class Alerts:
    def __init__(self, notify_on, ai_watch=True, warn_at=0.60, sure_at=0.65, path=None):
        self.path = path or os.path.join(DATA_DIR, "alerts.json")
        self.default_on = {i: word in notify_on for i, (_, _, _, word) in BUILT_IN.items()}
        self.default_on["ai_early"] = self.default_on["ai_early"] and ai_watch
        self.changed = {}         # id -> {"on"?, "urgent"?}
        self.ai = {"warn": round(warn_at * 100), "sure": round(sure_at * 100), "times": 2, "minutes": 10}
        self.ai_changed = {}
        self.fan = dict(FAN)
        self.fan_changed = {}
        self.overnight = dict(OVERNIGHT)
        self.overnight_changed = {}
        self.pauses = dict(PAUSES)
        self.own = []
        self._load()
        # Where each own alert is with the print that's running
        self.job = None
        self.waiting = set()      # seen short of their mark in this print, so reaching it is news
        self.sent = set()
        self.paused_since = None
        self.was_printing = self.cooling = False

    def _load(self):
        try:
            with open(self.path) as f:
                saved = json.load(f)
            for i, change in (saved.get("alerts") or {}).items():
                if i in BUILT_IN:
                    self.changed[i] = {k: bool(change[k]) for k in ("on", "urgent") if k in change}
            for k, v in (saved.get("ai") or {}).items():
                if k in AI_LIMITS:
                    self.ai_changed[k] = _whole(v, *AI_LIMITS[k], k)
            self._load_fan(saved.get("fan") or {})
            self._load_overnight(saved.get("overnight") or {})
            self._load_pauses(saved.get("pauses") or {})
            for a in (saved.get("own") or [])[:MOST]:
                self.own.append({"id": str(a["id"]), **_clean(a)})
        except FileNotFoundError:
            pass
        except (ValueError, AttributeError, TypeError, KeyError) as exc:
            log.warning("%s isn't all readable (%s); the rest is as it was set up", self.path, exc)
        self.ai.update(self.ai_changed)

    def _load_fan(self, saved):
        try:
            self._change_fan(saved)
        except ValueError as exc:         # such as temperatures saved when the fan had only one speed
            log.warning("the case fan's saved settings don't fit (%s); using the usual ones", exc)
            self._change_fan({k: v for k, v in saved.items() if k == "on"})

    def _load_overnight(self, saved):
        try:
            self._change_overnight(saved)
        except ValueError as exc:
            log.warning("Auto AI Management's saved settings don't fit (%s); it's off", exc)

    def _load_pauses(self, saved):
        try:
            self._change_pauses(saved)
        except ValueError as exc:
            log.warning("the saved settings for paused prints don't fit (%s); they're off", exc)

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"alerts": self.changed, "ai": self.ai_changed, "fan": self.fan_changed,
                       "overnight": self.overnight_changed, "pauses": self.pauses, "own": self.own}, f, indent=2)
        os.replace(tmp, self.path)

    # ----------------------------------------------------- what the notifier asks -----
    def on(self, i):
        return self.changed.get(i, {}).get("on", self.default_on[i])

    def urgent(self, i):
        return self.changed.get(i, {}).get("urgent", BUILT_IN[i][2])

    def priority(self, i, usual):
        """The usual priority of an alert, moved to the other side of urgent (4 and up) if the page says so."""
        if "urgent" not in self.changed.get(i, {}) or self.urgent(i) == (usual >= 4):
            return usual
        return 5 if self.urgent(i) else 3

    # -------------------------------------------------------------- from the page -----
    def listing(self):
        return {"alerts": [{"id": i, "name": name, "group": group, "on": self.on(i), "urgent": self.urgent(i)}
                           for i, (name, group, _, _) in BUILT_IN.items()],
                "ai": self.ai, "fan": self.fan, "overnight": self.overnight, "pauses": self.pauses,
                "own": self.own,
                "kinds": [{"id": k, "label": label, "unit": unit, "min": low, "max": high, "value": value}
                          for k, (label, unit, low, high, value) in KINDS.items()]}

    def change(self, body):
        self.apply({"alerts": [body]})

    def change_ai(self, body):
        self.apply({"ai": body})

    def change_fan(self, body):
        self.apply({"fan": body})

    def change_overnight(self, body):
        self.apply({"overnight": body})

    def change_pauses(self, body):
        self.apply({"pauses": body})

    def put_own(self, body):
        self.apply({"own": [body]})

    def remove_own(self, i):
        self.apply({"remove": [i]})

    def apply(self, body):
        """Saves any number of changes at once, or none of them if one is refused:
        {"alerts": [{id, on?, urgent?}], "ai": {warn?, sure?, times?, minutes?},
         "fan": {any of FAN}, "overnight": {any of OVERNIGHT}, "pauses": {any of PAUSES},
         "own": [{id?, kind, value, name, urgent, on}],
         "remove": [id]}. "own" adds an alert, or changes the one with that id; anything not mentioned stays as it is."""
        parts = {k: body.get(k) or [] for k in ("alerts", "own", "remove")}
        ai, fan, overnight, pauses = (body.get(k) or {} for k in ("ai", "fan", "overnight", "pauses"))
        if not all(isinstance(v, dict) for v in (ai, fan, overnight, pauses)) \
                or not all(isinstance(v, list) for v in parts.values()) \
                or not all(isinstance(a, dict) for a in parts["alerts"] + parts["own"]):
            raise ValueError("That isn't a list of changes.")
        before = copy.deepcopy((self.changed, self.ai, self.ai_changed, self.fan, self.fan_changed,
                                self.overnight, self.overnight_changed, self.pauses, self.own, self.waiting, self.sent))
        try:
            for change in parts["alerts"]:
                self._change(change)
            if ai:
                self._change_ai(ai)
            if fan:
                self._change_fan(fan)
            if overnight:
                self._change_overnight(overnight)
            if pauses:
                self._change_pauses(pauses)
            for i in parts["remove"]:
                self.own = [a for a in self.own if a["id"] != i]
                self._forget(i)
            for alert in parts["own"]:
                self._put_own(alert)
            if parts["own"]:
                if len({(a["kind"], a["value"]) for a in self.own}) < len(self.own):
                    raise ValueError("You already have that alert.")
                if len(self.own) > MOST:
                    raise ValueError(f"That's the most it can hold: {MOST}.")
            try:
                self.save()
            except OSError as exc:
                raise ValueError(f"The notifier couldn't save that: {exc.strerror}.")
        except ValueError:
            (self.changed, self.ai, self.ai_changed, self.fan, self.fan_changed,
             self.overnight, self.overnight_changed, self.pauses, self.own, self.waiting, self.sent) = before
            raise
        log.info("alerts changed: %s", {k: v for k, v in {**parts, "ai": ai, "fan": fan,
                                                   "overnight": overnight, "pauses": pauses}.items() if v})

    def _change(self, body):
        i = body.get("id")
        if not isinstance(i, str) or i not in BUILT_IN:
            raise ValueError("There's no such alert.")
        self.changed[i] = {**self.changed.get(i, {}), **{k: _flag(body[k]) for k in ("on", "urgent") if k in body}}

    def _change_ai(self, body):
        names = {"warn": "The first score", "sure": "The stronger score", "times": "The number of times",
                 "minutes": "The minutes"}
        change = {k: _whole(body[k], *AI_LIMITS[k], names[k]) for k in AI_LIMITS if k in body}
        self.ai = {**self.ai, **change}
        if self.ai["sure"] < self.ai["warn"]:
            raise ValueError("The stronger alert can't be lower than the first.")
        self.ai_changed.update(change)

    def _change_fan(self, body):
        change = {"on": _flag(body["on"])} if "on" in body else {}
        for name, (keys, low, high) in FAN_ROWS.items():
            change.update({k: _whole(body[k], low, high, name) for k in keys if k in body})
        fan = {**self.fan, **change}
        for name, (keys, _, _) in FAN_ROWS.items():
            if any(fan[a] >= fan[b] for a, b in zip(keys, keys[1:])):
                raise ValueError(f"{name}s must each be higher than the one before.")
        self.fan = fan
        self.fan_changed.update(change)

    def _change_pauses(self, body):
        self.pauses = {**self.pauses, **{k: _flag(body[k]) for k in PAUSES if k in body}}

    def _change_overnight(self, body):
        change = {"on": _flag(body["on"])} if "on" in body else {}
        for k in ("from", "to"):
            if k in body:
                if not isinstance(body[k], str) or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", body[k]):
                    raise ValueError("The hours are times such as 22:00.")
                change[k] = body[k]
        if "sure" in body:
            change["sure"] = _whole(body["sure"], *OVERNIGHT_SURE, "The AI's certainty")
        if body.get("zone"):
            if not isinstance(body["zone"], str) or body["zone"] not in available_timezones():
                raise ValueError("The notifier doesn't know that time zone.")
            change["zone"] = body["zone"]
        self.overnight = {**self.overnight, **change}
        self.overnight_changed = {**self.overnight_changed, **change}

    def _put_own(self, body):
        alert, i = _clean(body), body.get("id")
        if not i:
            self.own.append({"id": uuid.uuid4().hex[:8], **alert})
            return
        at = next((n for n, a in enumerate(self.own) if a["id"] == i), None)
        if at is None:
            raise ValueError("That alert has been deleted.")
        before, self.own[at] = self.own[at], {"id": i, **alert}
        if any(before[k] != alert[k] for k in ("kind", "value", "on")):
            self._forget(i)

    def _forget(self, i):
        """An alert that's changed or gone starts afresh with the print that's running."""
        self.waiting = {w for w in self.waiting if w != i}
        self.sent = {s for s in self.sent if s != i}

    # --------------------------------------------------------------- the printer -----
    async def on_status(self, d, job, notify, name, printer, now=None):
        """Sends Danny's own alerts as the print reaches them, each once a print.

        Progress, layer and time left only count when this saw the print short of the mark first, so a restart or a
        new alert part-way through a print never sends one for something long past."""
        now = time.time() if now is None else now
        active = job in ("printing", "paused")
        if active:
            key = f"{d.get('printFileName')}@{int(num(d.get('printStartTime')) or 0)}"
            if key != self.job:
                self.job, self.waiting, self.sent = key, set(), set()
            self.was_printing, self.cooling = True, False
        elif self.was_printing and job in ("completed", "stopped", "idle"):
            self.was_printing, self.cooling = False, True
            self.waiting |= {a["id"] for a in self.own if a["kind"] == "bed_below" and a["on"]}
        if job != "paused":
            self.paused_since = None
            self.sent -= {a["id"] for a in self.own if a["kind"] == "paused_for"}
        elif self.paused_since is None:
            self.paused_since = now

        for a in list(self.own):
            if not a["on"]:
                continue
            text = self._due(a, d, active, now)
            if text:
                self.sent.add(a["id"])
                title, body = text
                await notify(f"{printer}: {a['name'] or title}", body.format(name=name),
                             5 if a["urgent"] else 3, "bell")

    def _due(self, a, d, active, now):
        """(title, message) when this alert should go now, otherwise None."""
        i, kind, mark = a["id"], a["kind"], a["value"]
        if kind == "bed_below":
            bed = num(d.get("bedTemp0"))
            if not self.cooling or bed is None or i in self.sent:
                return None
            if bed > mark:
                self.waiting.add(i)
            elif i in self.waiting:          # not for an alert added once the bed was cold
                return f"bed down to {round(bed)} °C", "{name} is over and the bed has cooled."
            return None
        if not active:
            return None
        if kind == "paused_for":
            if self.paused_since is not None and i not in self.sent and now - self.paused_since >= mark * 60:
                return f"still paused after {mark} min", "{name} is waiting for you."
            return None
        if kind == "chamber_above":
            chamber = num(d.get("boxTemp"))
            if chamber is None:
                return None
            if chamber <= mark - CHAMBER_REARM:
                self.sent.discard(i)
            if chamber > mark and i not in self.sent:
                return f"chamber at {round(chamber)} °C", f"It's over {mark} °C while {{name}} prints."
            return None

        layer, total = num(d.get("layer")), num(d.get("TotalLayer"))
        if kind == "progress":
            progress = num(d.get("printProgress"))
            value = num(d.get("dProgress")) if progress is None else progress
            reached = value is not None and value >= mark
            title = f"{mark} % done"
        elif kind == "layer":
            value, title = layer, f"layer {mark}"
            reached = value is not None and value >= mark
        else:
            left = seconds_left(d)
            value = left if left and left > 0 else None        # 0 or nothing: the printer hasn't worked it out
            reached = value is not None and value <= mark * 60
            title = f"{mark} min left"
        if value is None or i in self.sent:
            return None
        if not reached:
            self.waiting.add(i)
            return None
        if i not in self.waiting:
            return None
        at = f" of {int(total)}" if total else ""
        return title, "{name}" + (f" is on layer {int(layer)}{at}." if layer else " is printing.")
