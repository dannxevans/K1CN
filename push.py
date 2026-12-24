"""Apple push for the TDX app: alerts, and the print's Live Activity on the Lock Screen.

TDX registers each iPhone with this notifier (POST /register). Alerts go to every registered
iPhone through APNs; the Live Activity is started by push when a print starts, kept up to date
while it runs, and ended when it finishes, stops or fails.
"""
import base64
import glob
import json
import logging
import math
import os
import re
import time

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

import ai

log = logging.getLogger("k1c-notify")

DATA_DIR = os.environ.get("DATA_DIR", "/data")
APNS_TOPIC = os.environ.get("APNS_TOPIC", "uk.redwhitesky.tdx")
HOSTS = {"production": "https://api.push.apple.com", "sandbox": "https://api.sandbox.push.apple.com"}
TOKEN = re.compile(r"^[0-9a-f]{32,400}$")
# Apple's answers that mean the token will never work again
GONE = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic", "ExpiredToken"}
UPDATE_SECS = 60           # routine Live Activity updates at most this often (it shows minutes left)
CATCH_UP_SECS = 180        # and one at high priority at least this often: iOS can hold low-priority ones for
                           # many minutes while the iPhone is locked, leaving the Lock Screen layers behind
ACTIVE = ("printing", "preparing", "paused")
FINISHED = ("completed", "stopped", "error")


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ APNs -----
class APNs:
    """Sends to Apple over HTTP/2 with a token (.p8 key) signed by this team."""

    def __init__(self, key_pem, key_id, team_id):
        self.key = serialization.load_pem_private_key(key_pem, None)
        self.key_id, self.team_id = key_id, team_id
        self._jwt, self._jwt_at = None, 0
        self.client = httpx.AsyncClient(http2=True, timeout=15)

    @classmethod
    def from_env(cls):
        """The key from APNS_KEY_FILE, or the AuthKey_XXXXXXXXXX.p8 dropped in the data folder.
        Returns None, with the reason logged, when push isn't set up."""
        path = os.environ.get("APNS_KEY_FILE") or next(iter(sorted(glob.glob(os.path.join(DATA_DIR, "AuthKey_*.p8")))), None)
        team_id = os.environ.get("APNS_TEAM_ID", "").strip()
        if not path:
            log.info("Apple push off: no AuthKey_*.p8 in %s (TDX alerts need one)", DATA_DIR)
            return None
        key_id = os.environ.get("APNS_KEY_ID", "").strip()
        if not key_id:
            m = re.search(r"AuthKey_([A-Z0-9]+)\.p8$", path)
            key_id = m.group(1) if m else ""
        if not key_id or not team_id:
            log.warning("Apple push off: set APNS_TEAM_ID%s", " and APNS_KEY_ID" if not key_id else "")
            return None
        try:
            with open(path, "rb") as f:
                apns = cls(f.read(), key_id, team_id)
        except Exception as exc:
            log.warning("Apple push off: can't read the key %s (%s)", path, exc.__class__.__name__)
            return None
        log.info("Apple push on: key %s, team %s, app %s", key_id, team_id, APNS_TOPIC)
        return apns

    def token(self, refresh=False):
        """Apple accepts a token for an hour and refuses new ones more than every 20 minutes."""
        now = int(time.time())
        if refresh or not self._jwt or now - self._jwt_at > 2400:
            header = _b64(json.dumps({"alg": "ES256", "kid": self.key_id}).encode())
            claims = _b64(json.dumps({"iss": self.team_id, "iat": now}).encode())
            signed = f"{header}.{claims}".encode()
            r, s = decode_dss_signature(self.key.sign(signed, ec.ECDSA(hashes.SHA256())))
            self._jwt = f"{header}.{claims}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
            self._jwt_at = now
        return self._jwt

    async def send(self, token, environment, topic, payload, push_type="alert", priority=10):
        """None when Apple took it, otherwise its reason, such as "BadDeviceToken"."""
        body = json.dumps(payload, separators=(",", ":"))
        reason = None
        for attempt in range(2):
            try:
                r = await self.client.post(
                    f"{HOSTS[environment]}/3/device/{token}", content=body,
                    headers={"authorization": f"bearer {self.token(refresh=attempt > 0)}",
                             "apns-topic": topic, "apns-push-type": push_type,
                             "apns-priority": str(priority)})
            except httpx.HTTPError as exc:
                reason = f"network ({exc.__class__.__name__})"
                continue
            if r.status_code == 200:
                return None
            try:
                reason = r.json().get("reason") or str(r.status_code)
            except ValueError:
                reason = str(r.status_code)
            if reason not in ("ExpiredProviderToken", "TooManyProviderTokenUpdates"):
                break
        return reason


# --------------------------------------------------------------- iPhones -----
class Devices:
    """The iPhones TDX registered, kept in DATA_DIR/devices.json."""

    def __init__(self, path=None):
        self.path = path or os.path.join(DATA_DIR, "devices.json")
        try:
            with open(self.path) as f:
                self.all = json.load(f)
        except FileNotFoundError:
            self.all = {}
        except ValueError:
            log.warning("%s is unreadable; starting with no iPhones", self.path)
            self.all = {}

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.all, f, indent=2)
        os.replace(tmp, self.path)

    @staticmethod
    def check(body):
        """The registration TDX posts, checked. Raises ValueError with a reason TDX can show."""
        token = str(body.get("device_token", "")).lower()
        if not TOKEN.match(token):
            raise ValueError("That isn't an iPhone push token.")
        environment = body.get("environment", "production")
        if environment not in HOSTS:
            raise ValueError("environment must be sandbox or production.")
        topic = body.get("bundle_id") or APNS_TOPIC
        if topic != APNS_TOPIC:
            raise ValueError(f"This notifier sends to {APNS_TOPIC}, not {topic}.")
        return token, environment, topic

    def register(self, body):
        token, environment, topic = self.check(body)
        dev = self.all.setdefault(token, {})
        dev.update(environment=environment, topic=topic, name=str(body.get("name", ""))[:80],
                   updated=int(time.time()))
        start = str(body.get("live_activity_start_token") or "").lower()
        if TOKEN.match(start):
            dev["start_token"] = start
        activity = str(body.get("live_activity_token") or "").lower()
        if TOKEN.match(activity) and activity != dev.get("activity_token"):
            dev["activity_token"] = activity
            dev["activity_token_at"] = int(time.time())
        self.save()
        return token

    def remove(self, token):
        if self.all.pop(token, None) is not None:
            self.save()


# ------------------------------------------------------------------ push -----
def seconds_left(d):
    """Time left. The K1C's own printLeftTime comes from the slicer's estimate and ignores the speed setting (at
    125 % it said 62 min with 37 to go), so once a print is under way this leans on the pace so far, fully from
    a quarter of the way through. TDX works it out the same way (PrinterStatus.estimateLeft)."""
    printer = num(d.get("printLeftTime"))
    progress = num(d.get("printProgress"))
    if progress is None:
        progress = num(d.get("dProgress"))
    printing = num(d.get("printJobTime"))
    if progress is None or printing is None or not 2 < progress < 100 or printing < 600:
        return printer
    p = progress / 100
    pace = printing * (1 - p) / p
    if not printer or printer <= 0:
        return pace
    trust = min(p / 0.25, 1)
    return trust * pace + (1 - trust) * printer


def content_state(d, job, swapping=False):
    """The Live Activity's ContentState, with the same fields and rounding as TDX's PrintActivityAttributes.
    `swapping`: the filament was taken out for a colour change, so an empty sensor isn't a runout."""
    progress = num(d.get("printProgress"))
    if progress is None:
        progress = num(d.get("dProgress"))
    progress = min(max((progress or 0) / 100, 0), 1)
    state = {"status": "preparing" if job == "processing" else job, "progress": round(progress, 2)}
    layer, total = num(d.get("layer")), num(d.get("TotalLayer"))
    if layer is not None:
        state["layer"] = int(layer)
    if total and total > 0:
        state["totalLayers"] = int(total)
    started = num(d.get("printStartTime"))
    if started and started > 0:
        state["startedAt"] = started
    left = seconds_left(d)
    if job == "printing" and left and left > 0:
        state["endsAt"] = round((time.time() + left) / 60) * 60
    if job == "paused" and left and left > 0:
        state["secondsLeft"] = round(left / 60) * 60
    err = d.get("err")
    code = int(num(err.get("errcode") if isinstance(err, dict) else err) or 0)
    if num(d.get("materialDetector1")) == 1 and not swapping:
        state["message"] = "The filament has run out"
    elif ai.short(code):
        state["message"] = ai.short(code)
    elif job == "error":
        state["message"] = f"Error {code}"
    return state


class Push:
    def __init__(self, apns, devices, printer_name):
        self.apns, self.devices, self.printer = apns, devices, printer_name
        self.job_key = None        # the print the Live Activity is for: "file@start time"
        self.job_seen = 0          # when this notifier first saw that print
        self.ended = None          # the print whose Live Activity was last ended
        self.sent = {}             # activity token -> (content state, time) last sent
        self.loud = {}             # activity token -> time of the last high-priority update

    async def _send(self, token, dev, payload, push_type="alert", priority=10):
        reason = await self.apns.send(token, dev["environment"], dev["topic"], payload, push_type, priority)
        if reason:
            log.warning("Apple refused a %s push to %s: %s", push_type, dev.get("name") or token[:8], reason)
        return reason

    async def alert(self, title, body, priority=3, only=None):
        """An alert to every iPhone (or just `only`). Returns Apple's reason for the last failure, or None."""
        if not self.apns:
            return "Apple push isn't set up on the notifier."
        payload = {"aps": {"alert": {"title": title, "body": body}, "sound": "default",
                           "interruption-level": "time-sensitive" if priority >= 4 else "active"},
                   "tdx": "printer"}
        failed = None
        for token, dev in list(self.devices.all.items()):
            if only and token != only:
                continue
            reason = await self._send(token, dev, payload)
            if reason in GONE:
                log.info("forgetting %s: %s", dev.get("name") or token[:8], reason)
                self.devices.remove(token)
            if reason:
                failed = reason
        return failed

    async def activity(self, d, job, name, swapping=False):
        """Keeps every iPhone's Live Activity in step with the printer. Called with each status the printer sends."""
        if not self.apns or not self.devices.all:
            return
        if job in ACTIVE and d.get("printFileName"):
            started = num(d.get("printStartTime")) or 0
            key = f"{d.get('printFileName')}@{int(started)}"
            if key != self.job_key:
                self.job_key, self.job_seen, self.ended = key, time.time(), None
            # A token TDX registered since this print began belongs to its Live Activity
            since = started if 0 < started <= time.time() + 60 else self.job_seen
            state = content_state(d, job, swapping)
            for token, dev in list(self.devices.all.items()):
                activity = dev.get("activity_token")
                if activity and dev.get("activity_token_at", 0) >= since - 60:
                    await self._update(dev, activity, state)
                elif dev.get("start_token") and dev.get("activity_job") != key:
                    await self._start(token, dev, state, name, key)
        elif job in FINISHED and self.job_key and self.ended != self.job_key:
            self.ended = self.job_key
            state = content_state(d, job, swapping)
            since = self.job_seen
            started = num(d.get("printStartTime")) or 0
            if 0 < started <= time.time() + 60:
                since = started
            for dev in list(self.devices.all.values()):
                activity = dev.get("activity_token")
                if activity and dev.get("activity_token_at", 0) >= since - 60:
                    await self._end(dev, activity, state)

    async def _start(self, token, dev, state, name, key):
        now = int(time.time())
        aps = {"timestamp": now, "event": "start", "content-state": state,
               "attributes-type": "PrintActivityAttributes",
               "attributes": {"name": name, "printer": self.printer},
               "alert": {"title": f"{self.printer}: {name}", "body": "Printing"}}
        if state.get("endsAt"):
            aps["stale-date"] = int(state["endsAt"]) + 1800
        log.info("starting the Live Activity on %s", dev.get("name") or token[:8])
        reason = await self._send(dev["start_token"], dev, {"aps": aps}, "liveactivity", 10)
        if reason in GONE:
            dev.pop("start_token", None)
        if not (reason or "").startswith("network"):   # once per print; a network blip tries again
            dev["activity_job"] = key
        self.devices.save()

    async def _update(self, dev, activity, state):
        last = self.sent.get(activity)
        changed = last is None or last[0] != state
        urgent = last is None or last[0].get("status") != state["status"] or last[0].get("message") != state.get("message")
        if not changed or (not urgent and time.time() - last[1] < UPDATE_SECS):
            return
        aps = {"timestamp": int(time.time()), "event": "update", "content-state": state}
        if state.get("endsAt"):
            aps["stale-date"] = int(state["endsAt"]) + 1800
        loud = urgent or time.time() - self.loud.get(activity, 0) >= CATCH_UP_SECS
        reason = await self._send(activity, dev, {"aps": aps}, "liveactivity", 10 if loud else 5)
        if reason in GONE:
            dev.pop("activity_token", None)
            self.devices.save()
        elif not reason:
            self.sent[activity] = (state, time.time())
            if loud:
                self.loud[activity] = time.time()

    async def _end(self, dev, activity, state):
        now = int(time.time())
        aps = {"timestamp": now, "event": "end", "content-state": state, "dismissal-date": now + 2 * 3600}
        await self._send(activity, dev, {"aps": aps}, "liveactivity", 10)
        self.sent.pop(activity, None)
        self.loud.pop(activity, None)
