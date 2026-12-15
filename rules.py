"""Layer rules: what to do when the print reaches a layer, set from TDX.

  notify  at layer N             an alert when the print reaches layer N
  pause   at layer N             pauses the print as layer N starts
  speed   layers N to M, at P %  sets the print speed to P % for layers N to M, then puts back the speed it had

Rules belong to the print that was running when they were added. They go when it ends or another file starts, so
they never carry over to the next print. They're kept in DATA_DIR/rules.json, so a restart mid-print keeps them.

Layers are the printer's own numbers, the ones on its screen and in TDX ("layer 12 of 80").
"""
import json
import logging
import os
import time
import uuid

from push import DATA_DIR

log = logging.getLogger("k1c-notify")

KINDS = ("notify", "pause", "speed")
SPEED_RANGE = (30, 200)      # what the notifier accepts; TDX keeps PETG lower
PAUSE_CONFIRM_SECS = 60      # a pause the printer hasn't shown by then is reported as failed
RUNNING = ("printing", "paused")


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


class Rules:
    def __init__(self, path=None):
        self.path = path or os.path.join(DATA_DIR, "rules.json")
        self.file = None          # the print the rules are for (the printer's printFileName)
        self.rules = []
        self.paused_by_rule = None   # (layer, time) of the last pause a rule sent, for the paused alert's wording
        try:
            with open(self.path) as f:
                saved = json.load(f)
            self.file, self.rules = saved.get("file"), list(saved.get("rules") or [])
        except FileNotFoundError:
            pass
        except (ValueError, AttributeError):
            log.warning("%s is unreadable; starting with no layer rules", self.path)

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"file": self.file, "rules": self.rules}, f, indent=2)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ from TDX -----
    def listing(self, d, job):
        """What TDX shows: the print, where it is, and its rules."""
        file = d.get("printFileName") if job in RUNNING else None
        return {"file": file, "layer": _int(d.get("layer")) if file else None,
                "total": _int(d.get("TotalLayer")) if file else None,
                "speed": _int(d.get("curFeedratePct")) if file else None,
                "rules": self.rules if file and file == self.file else []}

    def add(self, body, d, job):
        """Adds a rule for the running print. Raises ValueError with a reason TDX can show."""
        file = d.get("printFileName")
        if job not in RUNNING or not file:
            raise ValueError("There's no print running.")
        if body.get("file") and body["file"] != file:
            raise ValueError("The printer has started a different print.")
        kind = body.get("kind")
        if kind not in KINDS:
            raise ValueError("A rule is notify, pause or speed.")
        layer, now, total = _int(body.get("layer")), _int(d.get("layer")) or 0, _int(d.get("TotalLayer"))
        if layer is None or layer < 1:
            raise ValueError("Choose a layer.")
        if layer <= now:
            raise ValueError(f"The print is already on layer {now}: choose a later one.")
        if total and layer > total:
            raise ValueError(f"The print only has {total} layers.")
        rule = {"id": uuid.uuid4().hex[:8], "kind": kind, "layer": layer, "state": "waiting",
                "added": int(time.time())}
        if kind == "speed":
            until, percent = _int(body.get("until")), _int(body.get("percent"))
            if until is None or until < layer:
                raise ValueError("The last layer can't be before the first.")
            if total and until > total:
                raise ValueError(f"The print only has {total} layers.")
            if percent is None or not SPEED_RANGE[0] <= percent <= SPEED_RANGE[1]:
                raise ValueError(f"Speed must be {SPEED_RANGE[0]} to {SPEED_RANGE[1]} %.")
            for other in self._for(file):
                if other["kind"] == "speed" and other["state"] in ("waiting", "active") \
                        and layer <= other["until"] and other["layer"] <= until:
                    raise ValueError(f"Layers {other['layer']} to {other['until']} already have a speed.")
            rule.update(until=until, percent=percent)
        elif any(o["kind"] == kind and o["layer"] == layer and o["state"] == "waiting" for o in self._for(file)):
            raise ValueError(f"There's already a {kind} at layer {layer}.")
        if self.file != file:
            self.file, self.rules = file, []
        self.rules.append(rule)
        self.rules.sort(key=lambda r: r["layer"])
        self.save()
        log.info("layer rule added for %s: %s", file, rule)
        return rule

    def remove(self, rule_id):
        """Takes a rule away. An active speed rule is left for `on_status` to undo, so the speed goes back."""
        for rule in self.rules:
            if rule["id"] == rule_id:
                if rule["kind"] == "speed" and rule["state"] == "active":
                    rule["state"] = "cancelling"
                else:
                    self.rules.remove(rule)
                self.save()
                log.info("layer rule removed: %s", rule)
                return True
        return False

    def _for(self, file):
        return self.rules if file and file == self.file else []

    # --------------------------------------------------------- the printer -----
    def pause_was_ours(self):
        """The layer of a pause a rule sent in the last few minutes, so the paused alert can say why."""
        if self.paused_by_rule and time.time() - self.paused_by_rule[1] < 300:
            return self.paused_by_rule[0]
        return None

    async def on_status(self, d, job, send, notify, name, printer):
        """Acts on the rules with each status the printer sends.

        `send(params)` sends one of the printer's `set` commands; `notify(title, body, priority)` alerts the iPhones."""
        file = d.get("printFileName")
        if not self.rules:
            return
        if file != self.file or job in ("completed", "stopped", "idle"):
            await self._finish(d, send)
            return
        if job not in RUNNING:
            return         # starting up, or an error the printer may clear: keep the rules, do nothing yet
        layer, total = _int(d.get("layer")), _int(d.get("TotalLayer"))
        if not layer:
            return
        changed = False
        for rule in list(self.rules):
            state = rule["state"]
            if rule["kind"] == "notify" and state == "waiting" and layer >= rule["layer"]:
                rule["state"], changed = "done", True
                of = f" of {total}" if total else ""
                await notify(f"{printer}: layer {layer}", f"{name} has reached layer {layer}{of}.", 4)
            elif rule["kind"] == "pause":
                changed |= await self._pause(rule, d, job, layer, send, notify, name, printer)
            elif rule["kind"] == "speed":
                changed |= await self._speed(rule, d, layer, send)
        if changed:
            self.save()

    async def _pause(self, rule, d, job, layer, send, notify, name, printer):
        state = rule["state"]
        if state == "waiting" and layer == rule["layer"]:
            if job == "paused":
                rule["state"] = "done"        # already paused, by hand or another rule
                return True
            try:
                await send({"pause": 1})
            except Exception as exc:
                log.warning("couldn't send the pause for layer %d (%s)", rule["layer"], exc)
                return False                  # tried again with the next status
            rule["state"], rule["sent"] = "sent", int(time.time())
            self.paused_by_rule = (rule["layer"], time.time())
            log.info("paused %s at layer %d", name, layer)
            return True
        if state == "waiting" and layer > rule["layer"]:
            # The notifier wasn't watching as the layer started (a restart or lost connection): don't pause late
            rule["state"] = "missed"
            await notify(f"{printer} didn't pause at layer {rule['layer']}",
                         f"{name} was already on layer {layer} when the notifier saw it, so it's still printing.", 4)
            return True
        if state == "sent":
            if job == "paused":
                rule["state"] = "done"
                return True
            if time.time() - rule.get("sent", 0) > PAUSE_CONFIRM_SECS:
                rule["state"] = "failed"
                await notify(f"{printer} didn't pause at layer {rule['layer']}",
                             f"The printer didn't take the pause, so {name} is still printing.", 4)
                return True
        return False

    async def _speed(self, rule, d, layer, send):
        state = rule["state"]
        if state == "waiting" and rule["layer"] <= layer <= rule["until"]:
            before = _int(d.get("curFeedratePct")) or 100
            try:
                await send({"setFeedratePct": rule["percent"]})
            except Exception as exc:
                log.warning("couldn't set the speed for layers %d-%d (%s)", rule["layer"], rule["until"], exc)
                return False
            rule["state"], rule["restore"] = "active", before
            log.info("speed %d %% from layer %d (was %d %%)", rule["percent"], layer, before)
            return True
        if state == "waiting" and layer > rule["until"]:
            rule["state"] = "missed"        # the whole range went by unseen
            return True
        if (state == "active" and layer > rule["until"]) or state == "cancelling":
            if await self._restore(rule, send):
                if state == "cancelling":
                    self.rules.remove(rule)
                else:
                    rule["state"] = "done"
                return True
        return False

    async def _restore(self, rule, send):
        try:
            await send({"setFeedratePct": rule.get("restore") or 100})
        except Exception as exc:
            log.warning("couldn't put the speed back (%s)", exc)
            return False
        log.info("speed back to %d %%", rule.get("restore") or 100)
        return True

    async def _finish(self, d, send):
        """The print ended or another started: put back any speed a rule changed, then forget the rules."""
        for rule in self.rules:
            if rule["kind"] == "speed" and rule["state"] in ("active", "cancelling"):
                await self._restore(rule, send)
        log.info("layer rules for %s cleared", self.file)
        self.file, self.rules, self.paused_by_rule = None, [], None
        self.save()
