"""Why a print paused, carrying on after a sensor blip, and cooling down when a pause is left."""
import asyncio
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PRINTER_HOST", "127.0.0.1")
os.environ["NTFY_TOPIC"] = ""

import alerts  # noqa: E402
import chamber  # noqa: E402
import notifier  # noqa: E402
import pauses  # noqa: E402

FILE = "/usr/data/printer_data/gcodes/Bottom Lower Divider.gcode"


def line(at, what):
    return f"[INFO] 2026-12-30 {at} [root] {what}\n"


def sensor(at, state):
    return line(at, f"[filament_switch_sensor:_button_handler:118] ------------------zszzzzzzz _button_handler :: "
                    f"state:{state}")


def lost(at):
    return line(at, "[filament_switch_sensor:note_filament_present:89] Filament Sensor filament_sensor: runout event "
                    "detected, Time 131789.55")


def exited(at="02:54:17,546", position=10405325):
    return line(at, f"[virtual_sdcard:work_handler:460] Exiting SD card print (position {position})")


def asked(at, what="pause"):
    return line(at, "[webhooks:process_received:241] webhooks: Received request "
                    f"[b'{{\"id\": 1, \"method\": \"pause_resume/{what}\", \"params\": {{}}}}', b'']")


# The K1C's own lines from 30 December 2026
BLIP = lost("02:54:16,616") + sensor("02:54:16,618", 0) + sensor("02:54:16,625", 1) + exited()
STATS = line("02:54:20,000", "Stats 131793.0: gcodein=0") + "max_accel: 2000.0\n"


# --------------------------------------------------------------- the log -----
@pytest.mark.parametrize("text, reason", [
    (BLIP + STATS, "blip"),
    (lost("02:54:16,616") + sensor("02:54:16,618", 0) + sensor("02:54:17,500", 1) + exited(), "blip"),
    (lost("02:54:16,000") + sensor("02:54:16,000", 0) + sensor("02:54:17,400", 1) + exited(), "sensor"),
    (lost("02:54:16,616") + sensor("02:54:16,618", 0) + exited() + STATS, "sensor"),
    (BLIP + lost("02:54:19,000") + sensor("02:54:19,001", 0) + sensor("02:54:19,009", 1), "sensor"),
    (BLIP + sensor("02:54:19,001", 0), "sensor"),
    (asked("02:54:16,900") + exited(), "asked"),
    (asked("02:54:16,000") + BLIP, "asked"),
    (BLIP + asked("02:54:19,000"), "asked"),
    (asked("02:50:00,000") + BLIP, "blip"),
    (asked("02:54:01,000", "resume") + exited(), None),
    (lost("02:54:01,000") + sensor("02:54:01,001", 0) + sensor("02:54:01,009", 1) + exited(), None),
    (exited() + STATS, None),
])
def test_why(text, reason):
    assert pauses.why(text) == (reason, 10405325)


@pytest.mark.parametrize("text", [
    "", "nonsense\n", STATS,
    BLIP + line("02:55:30,000", "Stats"),                                       # an earlier pause
    BLIP + line("02:54:30,000", "[x] Starting SD card print (position 10405325)"),
    lost("02:54:16,616") + sensor("02:54:16,618", 0),                           # not paused yet
])
def test_no_pause_at_the_end_of_the_log(text):
    assert pauses.why(text) == (None, None)


# ------------------------------------------------------- reading the printer -----
class Moonraker(BaseHTTPRequestHandler):
    files, ranges, whole = {}, [], False

    def do_GET(self):
        body, asked = self.files[self.path], self.headers["Range"]
        self.ranges.append(asked)
        if self.whole:
            self.send_response(200)
        else:
            start, end = asked.removeprefix("bytes=").split("-")
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
            body = body[int(start):int(end) + 1]
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def moonraker():
    Moonraker.files, Moonraker.ranges, Moonraker.whole = {}, [], False
    server = HTTPServer(("127.0.0.1", 0), Moonraker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    printer = pauses.Printer("127.0.0.1")
    printer.files = f"http://127.0.0.1:{server.server_port}/server/files"
    yield printer
    server.shutdown()


def test_only_the_end_of_the_log_is_asked_for(moonraker, monkeypatch):
    monkeypatch.setattr(pauses, "LOG_BYTES", 500)
    Moonraker.files["/server/files/logs/klippy.log"] = b"x" * 5000 + BLIP.encode()
    size = 5000 + len(BLIP)
    assert moonraker.end_of_log() == ("x" * 5000 + BLIP)[-500:]
    assert Moonraker.ranges == ["bytes=0-0", f"bytes={size - 500}-{size - 1}"]


def test_a_whole_file_is_refused(moonraker):
    Moonraker.files["/server/files/logs/klippy.log"] = b"x" * 5000
    Moonraker.whole = True
    with pytest.raises(OSError):
        moonraker.end_of_log()


@pytest.mark.parametrize("before, paused", [
    ("G1 X1 Y1 E1\nPAUSE\n", True),
    ("G1 X1 Y1 E1\nPAUSE ; swap\n;LAYER:5\n\n", True),
    ("G1 X1 Y1 E1\nM600\n", True),
    ("PAUSE\nG1 X1 Y1 E1\nG1 X2 Y1 E1\nG1 X3 Y1 E1\n", False),
    ("; machine_pause_gcode = PAUSE\nG1 X1 Y1 E1\n", False),
])
def test_whether_the_file_paused(moonraker, before, paused):
    text = "G1 X0\n" * 1000 + before
    Moonraker.files["/server/files/gcodes/Bottom%20Lower%20Divider.gcode"] = (text + "G1 X9 Y9 E1\n" * 1000).encode()
    assert moonraker.file_pauses(FILE, len(text)) is paused


# ---------------------------------------------------------------- blips -----
def frame(state=1, err=0, **extra):
    return {"state": state, "printFileName": FILE, "printProgress": 80, "printLeftTime": 2000, "layer": 62,
            "TotalLayer": 75, "printStartTime": 1798500000, "err": {"errcode": err, "key": err},
            "materialDetector1": 0, "targetNozzleTemp": 250 if state == 1 else 140, "targetBedTemp0": 70,
            "modelFanPct": 40, "caseFanPct": 20, "auxiliaryFanPct": 0, "boxTemp": 39, **extra}


class Printer:
    def __init__(self):
        self.log, self.file, self.reads = BLIP + STATS, False, 0

    def end_of_log(self):
        self.reads += 1
        if isinstance(self.log, Exception):
            raise self.log
        return self.log

    def file_pauses(self, file, position):
        return self.file


class Setup:
    def __init__(self, monkeypatch, path):
        self.sent, self.commands, self.answers = [], [], True
        monkeypatch.setattr(notifier, "notify", self.notify)
        monkeypatch.setattr(notifier, "PUSH", None)
        monkeypatch.setattr(notifier, "RUNOUT_BLIP_SECS", 0.01)
        for name, secs in {"LOOK_SECS": 0.01, "WAIT_SECS": 0.03, "STEP_SECS": 0.002, "CONFIRM_SECS": 0.03,
                           "HEAT_SECS": 0.2}.items():
            monkeypatch.setattr(pauses, name, secs)
        self.w = notifier.Watcher()
        self.w.rules = notifier.layer_rules.Rules(str(path / "rules.json"))
        self.w.alerts = alerts.Alerts({"error", "paused", "runout", "resumed"}, path=str(path / "alerts.json"))
        self.w.alerts.change({"id": "resumed", "on": True})
        self.w.alerts.change_pauses({"resume": True})
        self.w.fan = chamber.Fan("127.0.0.1", str(path / "fan.json"))
        self.w.pauses.printer = self.printer = Printer()
        self.w.send = self.send

    async def notify(self, title, body, priority=3, tags="", ntfy_only=False):
        self.sent.append((title, body, priority))

    async def send(self, params):
        self.commands.append(params)
        if self.answers and params == {"pause": 0}:
            await self.w.handle(frame(8))
            asyncio.get_running_loop().call_later(0.02, lambda: asyncio.ensure_future(self.w.handle(frame(1))))

    async def pause(self, *frames):
        await self.w.handle(frame(1))
        for f in frames or [frame(5)]:
            await self.w.handle(f)
        await self.settle()

    async def settle(self):
        while self.w.pauses.tasks:
            await asyncio.gather(*self.w.pauses.tasks)
        await asyncio.sleep(0.03)

    def titles(self):
        return [t for t, _, _ in self.sent]


@pytest.fixture
def s(monkeypatch, tmp_path):
    return Setup(monkeypatch, tmp_path)


async def test_a_blip_carries_on_with_one_quiet_alert(s):
    await s.pause()
    assert s.commands == [{"pause": 0}]
    assert s.sent == [("K1C carried on after a sensor blip",
                       "Bottom Lower Divider paused at layer 62 for about a minute.", 2)]
    assert s.w.last == "printing"


async def test_a_blip_seen_in_the_status_wakes_nobody(s):
    await s.pause(frame(1, 116, materialDetector1=1), frame(5, 116, materialDetector1=1), frame(5, 200))
    assert s.titles() == ["K1C carried on after a sensor blip"] and s.commands == [{"pause": 0}]


async def test_resuming_by_hand_later_says_resumed(s):
    await s.pause()
    s.printer.log = asked("02:54:16,900") + exited()
    await s.pause()
    await s.w.handle(frame(1))
    assert s.titles() == ["K1C carried on after a sensor blip", "K1C paused", "K1C resumed"]


async def test_the_third_blip_stays_paused(s):
    for _ in range(3):
        await s.pause()
    assert s.commands == [{"pause": 0}] * 2
    assert s.sent[-1] == ("K1C paused: check the filament",
                          "The sensor has blipped 3 times in 10 minutes. The filament may be catching.", 5)


async def test_blips_far_apart_all_carry_on(s, monkeypatch):
    monkeypatch.setattr(pauses, "WINDOW_SECS", 0.05)
    for _ in range(3):
        await s.pause()
    assert s.commands == [{"pause": 0}] * 3


async def test_off_it_only_says_why(s):
    s.w.alerts.change_pauses({"resume": False})
    await s.pause()
    assert s.commands == []
    assert s.sent == [("K1C paused", "Bottom Lower Divider paused at layer 62 after a sensor blip.", 5)]


@pytest.mark.parametrize("log", [asked("02:54:16,900") + exited(), exited(), "", OSError("no"),
                                 lost("02:54:16,000") + sensor("02:54:16,000", 0) + sensor("02:54:17,400", 1) + exited()])
async def test_anything_else_stays_paused(s, log):
    s.printer.log = log
    await s.pause()
    assert s.commands == [] and s.sent == [("K1C paused", "Bottom Lower Divider paused at layer 62.", 5)]


async def test_the_files_own_pause_is_a_swap_even_with_a_blip(s):
    s.printer.file = True
    await s.pause()
    assert s.commands == [] and s.titles() == ["K1C paused: swap filament"]


async def test_a_real_runout_stays_paused(s):
    s.printer.log = lost("02:54:16,616") + sensor("02:54:16,618", 0) + exited()
    await s.pause(frame(5, materialDetector1=1))
    assert s.commands == [] and s.titles() == ["K1C: filament ran out"]


async def test_an_ai_pause_stays_paused(s):
    await s.pause(frame(5, 101))
    assert s.commands == [] and s.titles() == ["K1C paused: possible failed print"]


async def test_an_ai_pause_whose_code_comes_later_stays_paused(s):
    await s.pause(frame(5), {"err": {"errcode": 101, "key": 101}})
    assert s.commands == [] and s.titles() == ["K1C paused: possible failed print"]


async def test_a_rules_pause_stays_paused(s, monkeypatch):
    monkeypatch.setattr(s.w.rules, "pause_was_ours", lambda: 62)
    await s.pause()
    assert s.commands == [] and s.titles() == ["K1C paused at layer 62"] and s.printer.reads == 0


async def during_the_wait(s, change):
    await s.w.handle(frame(1))
    await s.w.handle(frame(5))
    await asyncio.sleep(0.022)
    await change()
    await s.settle()


async def test_filament_lost_during_the_wait_stays_paused(s):
    await during_the_wait(s, lambda: s.w.handle({"materialDetector1": 1}))
    assert s.commands == [] and "K1C carried on after a sensor blip" not in s.titles() and s.sent


async def test_another_blip_during_the_wait_stays_paused(s):
    async def change():
        s.printer.log = BLIP + lost("02:54:25,000") + sensor("02:54:25,001", 0) + sensor("02:54:25,009", 1)
    await during_the_wait(s, change)
    assert s.commands == [] and s.titles() == ["K1C paused"]


async def test_stopped_or_resumed_by_hand_during_the_wait(s):
    await during_the_wait(s, lambda: s.w.handle(frame(4)))
    assert s.commands == []


async def test_switched_off_during_the_wait_stays_paused(s):
    async def change():
        s.w.alerts.change_pauses({"resume": False})
    await during_the_wait(s, change)
    assert s.commands == [] and s.titles() == ["K1C paused"]


async def test_a_printer_that_wont_resume_is_urgent(s):
    s.answers = False
    await s.pause()
    assert s.commands == [{"pause": 0}] * 2
    assert s.titles() == ["K1C hasn't carried on"] and s.sent[0][2] == 5
    assert not s.w.pauses.is_ours(s.w.data)


async def test_already_paused_on_connecting_is_left(s):
    await s.w.handle(frame(5))
    await s.settle()
    assert s.commands == [] and s.sent == []


async def test_a_sensor_error_without_a_pause_still_alerts(s):
    await s.pause(frame(1, 116))
    assert s.titles() == ["K1C: error 116"]


# ------------------------------------------------------------ cooling down -----
class Cooling:
    def __init__(self):
        self.c, self.sent, self.commands = pauses.CoolDown(), [], []

    async def send(self, params):
        self.commands.append(params)

    async def notify(self, title, body, priority=3, tags=""):
        self.sent.append((title, body, priority))

    async def at(self, now, d, on=True):
        await self.c.on_status(d, notifier.job_state(d), self.send, self.notify, "Bottom Lower Divider", "K1C", on, now)


OFF = dict(modelFanPct=0, targetNozzleTemp=0, auxiliaryFanPct=0)
ALL_OFF = [{"nozzleTempControl": 0}, {"gcodeCmd": "M106 P0 S0"}]


async def test_cools_once_after_fifteen_minutes_and_never_the_bed():
    c = Cooling()
    await c.at(0, frame(1))
    await c.at(10, frame(5))
    await c.at(909, frame(5))
    assert c.commands == []
    await c.at(911, frame(5))
    assert c.commands == ALL_OFF
    await c.at(912, frame(5, **OFF))
    assert c.sent == [("K1C still paused", "Bottom Lower Divider has been paused at layer 62 for 15 minutes. "
                                           "The nozzle and part fan are now off, and the bed is still on.", 5)]
    await c.at(2000, frame(5, **{**OFF, "targetNozzleTemp": 240}))         # heated by hand: left alone
    await c.at(9000, frame(5, **{**OFF, "targetNozzleTemp": 240}))
    assert c.commands == ALL_OFF and len(c.sent) == 1
    assert not any("bed" in str(p).lower() for p in c.commands)


async def test_off_nothing_happens():
    c = Cooling()
    await c.at(0, frame(5), on=False)
    await c.at(5000, frame(5), on=False)
    assert c.commands == [] and c.sent == []


async def test_a_filament_change_starts_the_wait_again():
    c = Cooling()
    await c.at(0, frame(5))
    await c.at(800, frame(5, targetNozzleTemp=240))
    await c.at(1000, frame(5, targetNozzleTemp=240, materialDetector1=1))
    await c.at(1899, frame(5, targetNozzleTemp=240, materialDetector1=1))
    assert c.commands == []
    await c.at(1901, frame(5, targetNozzleTemp=240, materialDetector1=1))
    assert c.commands == ALL_OFF


async def test_says_what_the_printer_wouldnt_turn_off():
    c = Cooling()
    await c.at(0, frame(5))
    await c.at(900, frame(5))
    for now in range(905, 960, 5):
        await c.at(now, frame(5, targetNozzleTemp=0))
    assert c.commands == ALL_OFF + [{"gcodeCmd": "M106 P0 S0"}] * 2
    assert c.sent[0][1].endswith("The nozzle is now off, and the bed is still on. "
                                 "The part fan is still on: the printer didn't turn it off.")


async def cooled(c):
    await c.at(0, frame(1))
    await c.at(1, frame(5))
    await c.at(902, frame(5))
    await c.at(903, frame(5, **OFF))
    c.commands.clear()


async def test_carrying_on_puts_the_fan_back():
    c = Cooling()
    await cooled(c)
    await c.at(1000, frame(8, **OFF))
    assert c.commands == []
    await c.at(1060, frame(1, modelFanPct=0))
    await c.at(1061, frame(1))
    await c.at(1062, frame(1, modelFanPct=0))             # the file's own change
    assert c.commands == [{"gcodeCmd": "M106 P0 S102"}]


async def test_a_nozzle_the_printer_leaves_off_is_heated():
    c = Cooling()
    await cooled(c)
    await c.at(1060, frame(1, targetNozzleTemp=0))
    assert c.commands == []
    await c.at(1064, frame(1, targetNozzleTemp=0))
    await c.at(1070, frame(1, targetNozzleTemp=0))
    assert c.commands == [{"nozzleTempControl": 250}]


async def test_stopping_puts_nothing_back():
    c = Cooling()
    await cooled(c)
    await c.at(1000, frame(8, **OFF))
    await c.at(1001, frame(4, **OFF))
    await c.at(1100, {**frame(1, **OFF), "printStartTime": 1798600000})
    assert c.commands == []


async def test_the_case_fan_slows_in_a_long_pause(tmp_path):
    fan, commands, sent = chamber.Fan("127.0.0.1", str(tmp_path / "fan.json")), [], []

    async def send(params):
        commands.append(params["gcodeCmd"])

    async def notify(*args):
        sent.append(args)

    async def at(now, state, cooling, **extra):
        d = frame(state, **extra)
        fan.looked_for, fan.kinds = chamber.print_key(d), {"petg"}
        await fan.on_status(d, notifier.job_state(d), send, notify, "x", "K1C", {**alerts.FAN, "on": True}, now, cooling)

    await at(0, 1, False, boxTemp=47, caseFanPct=0)
    await at(1, 1, False, boxTemp=47, caseFanPct=100)
    await at(2, 5, False, boxTemp=30, caseFanPct=100)
    assert commands == ["M106 P1 S255"]                    # not before the pause has gone on
    for now in (900, 901, 902):
        await at(now, 5, True, boxTemp=30, caseFanPct=100 if now < 902 else 0)
    assert commands == ["M106 P1 S255", "M106 P1 S0"]
    await at(950, 5, True, boxTemp=60, caseFanPct=0)
    assert commands[-1] == "M106 P1 S255"
    await at(1400, 5, True, boxTemp=60, caseFanPct=100)
    await at(1900, 5, True, boxTemp=60, caseFanPct=100)
    assert sent == [] and not fan.at["left"]


# --------------------------------------------------------------- settings -----
def test_settings_are_kept_and_checked(tmp_path):
    path = str(tmp_path / "alerts.json")
    a = alerts.Alerts(set(), path=path)
    assert a.listing()["pauses"] == {"resume": False, "cool": False}
    a.apply({"pauses": {"resume": True}})
    a.change_pauses({"cool": True})
    assert alerts.Alerts(set(), path=path).pauses == {"resume": True, "cool": True}
    with pytest.raises(ValueError):
        a.apply({"pauses": {"resume": "yes", "cool": False}})
    assert a.pauses == {"resume": True, "cool": True}
