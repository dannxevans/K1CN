"""Auto AI Management: stopping a print Creality AI is sure has failed, between set hours."""
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PRINTER_HOST", "127.0.0.1")
os.environ["NTFY_TOPIC"] = ""

import ai  # noqa: E402
import alerts  # noqa: E402
import notifier  # noqa: E402
import overnight  # noqa: E402
import push as apple  # noqa: E402
import server  # noqa: E402

FILE = "/usr/data/printer_data/gcodes/Spacer + Screws_PETG_6h.gcode"
TOKEN = "ab" * 32
ALL_DAY = {"on": True, "from": "00:00", "to": "00:00"}


def frame(state=1, err=0, start=1798500000, **extra):
    return {"state": state, "printFileName": FILE, "printProgress": 20, "printLeftTime": 9000, "layer": 38,
            "TotalLayer": 580, "printStartTime": start, "err": {"errcode": err, "key": err}, **extra}


class Setup:
    def __init__(self, monkeypatch, path):
        self.sent, self.commands, self.answers = [], [], True
        monkeypatch.setattr(notifier, "notify", self.notify)
        monkeypatch.setattr(notifier, "PUSH", None)
        monkeypatch.setattr(overnight, "LOOK_SECS", 0.001)
        monkeypatch.setattr(overnight, "CONFIRM_SECS", 0.03)
        self.w = notifier.Watcher()
        self.w.rules = notifier.layer_rules.Rules(str(path / "rules.json"))
        self.w.alerts = alerts.Alerts({"stopped", "error", "paused"}, path=str(path / "alerts.json"))
        self.w.overnight = overnight.Overnight(str(path / "overnight.json"))
        self.w.send = self.send

    async def notify(self, title, body, priority=3, tags="", ntfy_only=False):
        self.sent.append((title, body, priority))

    async def send(self, params):
        self.commands.append(params)
        if self.answers:
            await self.w.handle(frame(4))

    def titles(self):
        return [t for t, _, _ in self.sent]


@pytest.fixture
def s(monkeypatch, tmp_path):
    return Setup(monkeypatch, tmp_path)


# ------------------------------------------------------------- hours -----
def at(text, zone="Europe/London"):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(zone)).timestamp()


def test_hours_go_over_midnight():
    night = {"from": "22:00", "to": "07:00", "zone": "Europe/London"}
    for text, inside in (("21:59", False), ("22:00", True), ("23:59", True), ("00:00", True), ("06:59", True),
                         ("07:00", False), ("12:00", False)):
        assert overnight.in_hours(night, at("2026-12-29 " + text)) is inside, text
    day = {**night, "from": "09:00", "to": "17:00"}
    assert overnight.in_hours(day, at("2026-12-29 12:00")) and not overnight.in_hours(day, at("2026-12-29 02:00"))
    assert overnight.in_hours({**night, "to": "22:00"}, at("2026-12-29 12:00"))


def test_hours_follow_the_clocks_going_forward():
    night = {"from": "22:00", "to": "07:00", "zone": "Europe/London"}
    assert overnight.in_hours(night, at("2026-07-01 06:30")) and not overnight.in_hours(night, at("2026-07-01 07:30"))
    assert overnight.in_hours({**night, "zone": "Not/There"}) in (True, False)      # falls back, doesn't fail


# ------------------------------------------------------------ the stop -----
async def test_off_unless_turned_on(s):
    await s.w.handle(frame())
    await s.w.ai_scores([0.95])
    assert s.commands == []


async def test_stops_once_and_says_why(s):
    s.w.alerts.change_overnight(ALL_DAY)
    await s.w.handle(frame())
    await s.w.ai_scores([0.40, 0.74])
    assert s.commands == []
    await s.w.ai_scores([0.80, 0.50])
    assert s.commands == [{"stop": 1}]
    assert s.titles() == ["K1C: the AI stopped the print"]        # and not "print stopped" as well
    assert "80 % sure Spacer + Screws_PETG_6h at layer 38 of 580" in s.sent[0][1]
    await s.w.ai_scores([0.90])
    assert len(s.commands) == 1


async def test_exactly_sure_enough_counts(s):
    s.w.alerts.change_overnight({**ALL_DAY, "sure": 80})
    await s.w.handle(frame())
    await s.w.ai_scores([0.79])
    assert s.commands == []
    await s.w.ai_scores([0.80])
    assert s.commands == [{"stop": 1}]


async def test_leaves_it_outside_the_hours(s, monkeypatch):
    s.w.alerts.change_overnight({"on": True, "zone": "Europe/London"})
    await s.w.handle(frame())
    monkeypatch.setattr(overnight.time, "time", lambda: at("2026-12-29 14:00"))
    await s.w.ai_scores([0.95])
    assert s.commands == []
    monkeypatch.setattr(overnight.time, "time", lambda: at("2026-12-30 01:12"))
    await s.w.ai_scores([0.95])
    assert s.commands == [{"stop": 1}]


async def test_a_printer_that_wont_stop_is_asked_again_then_reported_once(s):
    s.answers = False
    s.w.alerts.change_overnight(ALL_DAY)
    await s.w.handle(frame())
    await s.w.ai_scores([0.80])
    assert len(s.commands) == 3 and s.titles() == ["K1C hasn't stopped"] and s.sent[0][2] == 5
    await s.w.ai_scores([0.80])
    assert len(s.commands) == 6 and len(s.sent) == 1
    await s.w.handle(frame(4))
    assert s.titles()[1:] == ["K1C: print stopped"]                      # by hand


async def test_not_connected(s):
    async def send(params):
        raise ConnectionError("not connected to the printer")
    s.w.send = send
    s.w.alerts.change_overnight(ALL_DAY)
    await s.w.handle(frame())
    await s.w.ai_scores([0.80])
    assert s.titles() == ["K1C hasn't stopped"]


async def test_the_next_print_of_the_same_file_stopped_by_hand_says_so(s):
    s.w.alerts.change_overnight(ALL_DAY)
    await s.w.handle(frame())
    await s.w.ai_scores([0.80])
    await s.w.handle(frame(start=1798510000))
    await s.w.handle(frame(4, start=1798510000))
    assert s.titles()[-1] == "K1C: print stopped"


# ------------------------------------------------------------- one print -----
async def test_one_print_goes_its_own_way(s, tmp_path):
    w = s.w
    w.alerts.change_overnight(ALL_DAY)
    await w.handle(frame())
    w.overnight.choose({"file": FILE, "choice": "off"}, *w.status())
    assert overnight.Overnight(str(tmp_path / "overnight.json")).choice_for(w.data) == "off"      # after a restart
    await w.ai_scores([0.95])
    assert s.commands == []
    await w.handle(frame(start=1798510000))                              # printed again: back to the setting
    assert w.overnight.choice_for(w.data) == "default"
    w.alerts.change_overnight({"on": False})
    await w.ai_scores([0.95])
    assert s.commands == []
    w.overnight.choose({"file": FILE, "choice": "stop"}, *w.status())
    await w.ai_scores([0.95])
    assert s.commands == [{"stop": 1}]


async def test_a_choice_made_before_the_start_time_is_known_is_kept(s):
    await s.w.handle(frame(start=0))
    s.w.overnight.choose({"file": FILE, "choice": "off"}, *s.w.status())
    await s.w.handle(frame())
    assert s.w.overnight.choice_for(s.w.data) == "off"
    assert s.w.overnight.choice_for(frame(start=1798510000)) == "default"


# -------------------------------------------------------------- the log -----
class Printer:
    def __init__(self):
        self.log = b""

    def fetch(self, start):
        return self.log[start:], len(self.log)

    def score(self, v):
        self.log += b"[x] target is detected, score = %.6f\n" % v


@pytest.fixture
def look(s):
    printer = Printer()
    reader = ai.Log("x", printer.fetch)
    s.w.alerts.change_overnight(ALL_DAY)
    s.w.alerts.change({"id": "ai_early", "on": False})
    following = [None]

    async def go():
        following[0] = await notifier.read_ai(s.w, reader, following[0])
    go.printer = printer
    return go


async def test_works_with_early_warnings_off(s, look):
    look.printer.score(0.9)                  # from before
    await s.w.handle(frame())
    await look()
    await look()
    assert s.commands == []
    look.printer.score(0.8)
    await look()
    assert s.commands == [{"stop": 1}]


async def test_the_last_prints_scores_never_stop_the_next(s, look):
    await s.w.handle(frame())
    await look()
    look.printer.score(0.9)
    await s.w.handle(frame(4))
    await s.w.handle(frame(start=1798510000))
    await look()
    await look()
    assert s.commands == []


async def test_the_ai_pausing_it_first_still_stops_it(s, look):
    await s.w.handle(frame())
    await look()
    look.printer.score(0.84)
    await s.w.handle(frame(5, 101))
    await look()
    assert s.commands == [{"stop": 1}]


async def test_resuming_after_the_ai_paused_it_forgets_what_it_saw(s, look):
    await s.w.handle(frame())
    await look()
    look.printer.score(0.84)
    await s.w.handle(frame(5, 101))
    await s.w.handle(frame())
    await look()
    await look()
    assert s.commands == []


async def test_a_pause_of_your_own_is_left_alone(s, look):
    await s.w.handle(frame())
    await look()
    look.printer.score(0.84)
    await s.w.handle(frame(5))
    await look()
    assert s.commands == []


# ---------------------------------------------------------- settings, web -----
def test_settings_are_checked_and_kept(tmp_path):
    path = str(tmp_path / "alerts.json")
    a = alerts.Alerts(set(), path=path)
    assert a.listing()["overnight"] == {"on": False, "from": "22:00", "to": "07:00", "sure": 75, "zone": ""}
    a.apply({"overnight": {"on": True, "from": "23:30", "sure": 80, "zone": "Europe/London"}})
    for bad in ({"from": "24:00"}, {"to": "7:00"}, {"to": 7}, {"sure": 59}, {"sure": 96}, {"on": 1}, {"zone": "Moon"},
                {"to": "08:00", "sure": 10}):
        with pytest.raises(ValueError):
            a.apply({"overnight": bad})
    want = {"on": True, "from": "23:30", "to": "07:00", "sure": 80, "zone": "Europe/London"}
    assert a.overnight == want and alerts.Alerts(set(), path=path).overnight == want


def test_unreadable_settings_leave_it_off(tmp_path):
    path = tmp_path / "alerts.json"
    path.write_text(json.dumps({"overnight": {"on": True, "from": "late"}, "own": [
        {"id": "a", "kind": "layer", "value": 2, "name": "", "urgent": False, "on": True}]}))
    a = alerts.Alerts(set(), path=str(path))
    assert a.overnight["on"] is False and len(a.own) == 1


async def test_the_routes(s, tmp_path):
    devices = apple.Devices(str(tmp_path / "devices.json"))
    devices.register({"device_token": TOKEN, "environment": "sandbox", "name": "Test"})
    h = {"X-TDX-Device": TOKEN}
    async with TestClient(TestServer(server.make_app(apple.Push(None, devices, "K1C"), "K1C", s.w))) as c:
        assert (await c.get("/overnight")).status == 403
        assert (await c.post("/overnight", json={"file": FILE, "choice": "off"})).status == 403
        r = await c.post("/overnight", json={"file": FILE, "choice": "off"}, headers=h)
        assert r.status == 400 and "no print" in (await r.json())["error"]
        await s.w.handle(frame())
        r = await c.post("/overnight", json={"file": "other.gcode", "choice": "off"}, headers=h)
        assert r.status == 400
        r = await c.post("/overnight", json={"file": FILE, "choice": "pause"}, headers=h)
        assert r.status == 400
        r = await c.post("/overnight", json={"file": FILE, "choice": "stop"}, headers=h)
        assert await r.json() == {"file": FILE, "choice": "stop", "on": False, "from": "22:00", "to": "07:00",
                                  "sure": 75, "zone": ""}
        r = await c.post("/alerts/overnight", json={"on": True})
        assert (await r.json())["overnight"]["on"] is True
        assert (await c.post("/alerts/overnight", data='{"on": false}')).status == 415
