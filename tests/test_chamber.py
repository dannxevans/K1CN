"""The case fan for a warm chamber: when it comes on, when it's left alone, and its settings."""
import json

import pytest

from test_ai import Sent
from test_alerts import client, make  # noqa: F401

import chamber


def speeds(*percents):
    return [{"gcodeCmd": f"M106 P1 S{ {0: 0, 20: 51, 30: 76, 50: 128, 100: 255}[p] }"} for p in percents]


class Print:
    """A print the fan is watching, one status at a time."""
    def __init__(self, tmp_path, monkeypatch, *kinds):
        self.path = str(tmp_path / "fan.json")
        self.settings = make(tmp_path).fan
        self.d = {"printFileName": "/x/Box.gcode", "printStartTime": 5, "caseFanPct": 0, "layer": 9}
        self.kinds, self.lookups = set(kinds), 0
        self.commands, self.sent, self.clock, self.offline, self.obeys = [], Sent(), 1000.0, False, True
        monkeypatch.setattr(chamber, "printing_now", self.lookup)
        self.fan = chamber.Fan("printer", self.path)

    def lookup(self, host, file):
        self.lookups += 1
        return self.kinds or None

    async def send(self, params):
        if self.offline:
            raise ConnectionError("not connected to the printer")
        self.commands.append(params)
        if self.obeys:
            self.d["caseFanPct"] = round(int(params["gcodeCmd"].split("S")[1]) / 2.55)

    async def status(self, temp, fan=None, job="printing", after=10):
        self.clock += after
        self.d["boxTemp"] = temp
        if fan is not None:
            self.d["caseFanPct"] = fan
        await self.fan.on_status(self.d, job, self.send, self.sent, "Box", "K1C", self.settings, self.clock)


@pytest.fixture
def printing(tmp_path, monkeypatch):
    return lambda *kinds: Print(tmp_path, monkeypatch, *kinds)


# ------------------------------------------------------------ filament -----
@pytest.mark.parametrize("types, used, found", [
    ("PLA;PLA;PETG", "0.00, 0.00, 2837.13", {"petg"}),       # as the K1C lists them: every slot, used or not
    ("PETG;PETG", "5537.23, 0.00", {"petg"}),
    ("PLA", "100.0", {"pla"}),
    ("PLA+;Hyper PLA;PLA-CF", "1, 1, 1", {"pla"}),
    ("PLA;PETG", "10, 10", {"pla", "petg"}),
    ("PLA;PETG", None, {"pla", "petg"}),                      # no lengths: it could be either
    ("PLA;TPU", "10, 10", {"pla", "other"}),
    ("ABS", "10", {"other"}), ("ASA", "10", {"other"}), ("PET", "10", {"other"}),
    (None, None, set()),
])
def test_what_a_file_prints_with(types, used, found):
    assert chamber.kinds({"filament_type": types, "filament_color_used": used}) == found


# ------------------------------------------------------------- speeds -----
@pytest.mark.parametrize("kind, low, mid, high", [("pla", 33, 38, 40), ("petg", 38, 44, 46)])
async def test_faster_as_it_warms_and_slower_as_it_cools(printing, kind, low, mid, high):
    p = printing(kind)
    steps = [(low - 1, 0), (low, 20), (mid - 1, 20), (mid, 50), (high - 1, 50), (high, 100),
             (high - 1, 100), (high - 2, 50), (mid - 1, 50), (mid - 2, 20), (low - 1, 20), (low - 2, 0)]
    for temp, percent in steps:
        await p.status(temp)
        assert p.d["caseFanPct"] == percent, temp
    assert p.commands == speeds(20, 50, 100, 50, 20, 0)      # and nothing was sent twice
    assert p.lookups == 1 and p.sent == []


async def test_straight_to_the_step_it_needs(printing):
    p = printing("pla")
    await p.status(41)
    await p.status(30)
    assert p.commands == speeds(100, 0)


async def test_no_chatter_around_a_step(printing):
    p = printing("petg")
    for _ in range(20):
        await p.status(44)
        await p.status(43)
    assert p.commands == speeds(50)


async def test_a_print_with_both_follows_pla(printing):
    p = printing("pla", "petg")
    await p.status(34)
    assert p.commands == speeds(20)


@pytest.mark.parametrize("kinds", [("other",), ("pla", "other"), ()])
async def test_anything_else_is_left_alone(printing, kinds):
    p = printing(*kinds)
    for _ in range(50):
        await p.status(60, 100)
    await p.status(60, job="completed")
    assert p.commands == [] and p.sent == []


async def test_only_while_printing_and_switched_on(printing):
    p = printing("pla")
    for job in ("paused", "processing", "idle", "completed", "stopped", "error"):
        await p.status(50, job=job)
    p.settings = {**p.settings, "on": False}
    await p.status(50)
    assert p.commands == []


async def test_new_settings_apply_to_the_print_that_is_running(printing):
    p = printing("petg")
    await p.status(40)
    p.settings = {**p.settings, "speed_low": 30}
    await p.status(40)
    await p.status(40)
    p.settings = {**p.settings, "petg_low": 43}
    await p.status(40)
    assert p.commands == speeds(20, 30, 0)


async def test_looks_again_for_the_filament_after_a_minute(printing):
    p = printing()
    for _ in range(6):
        await p.status(36)
    assert p.lookups == 1
    p.kinds = {"pla"}
    await p.status(36, after=60)
    assert p.lookups == 2 and p.commands == speeds(20)


# ------------------------------------------------ the file, and by hand -----
async def test_the_files_own_speed_is_turned_down(printing):
    p = printing("petg")
    await p.status(39, 0)
    p.d["layer"] = 0
    p.d["printStartTime"] = 6
    await p.status(30)
    await p.status(30)
    await p.status(30, 100)                   # M106 P1 S255 after START_PRINT
    await p.status(30)
    await p.status(30)
    assert p.commands == speeds(20, 0, 0)
    await p.status(30, 100)                   # a second time isn't the file
    await p.status(39)
    assert p.commands == speeds(20, 0, 0) and p.d["caseFanPct"] == 100


async def test_on_full_already_when_it_first_looks(printing):
    p = printing("petg")
    await p.status(41, 100)
    assert p.commands == speeds(20)


async def test_right_already_needs_nothing(printing):
    p = printing("petg")
    await p.status(41, 21)
    await p.status(41, 19)
    assert p.commands == []


@pytest.mark.parametrize("by_hand", [0, 40, 100])
async def test_changed_by_hand_it_stays_for_that_print_only(printing, by_hand):
    p = printing("petg")
    await p.status(39)
    await p.status(39)
    await p.status(39, by_hand)
    for temp in (30, 45, 47):
        await p.status(temp)
    p.fan = chamber.Fan("printer", p.path)          # nor does a restart touch it
    await p.status(47)
    await p.status(47, job="paused")
    await p.status(47)
    assert p.commands == speeds(20)
    p.d["printStartTime"] = 6
    await p.status(45)
    assert p.commands == speeds(20, 50)


async def test_a_restart_carries_on(printing):
    p = printing("petg")
    await p.status(44)
    await p.status(44)
    p.fan = chamber.Fan("printer", p.path)
    await p.status(43)
    assert p.commands == speeds(50)


async def test_a_file_from_the_one_speed_rule_starts_afresh(printing):
    p = printing("petg")
    with open(p.path, "w") as f:
        json.dump({"job": "Box@5", "state": "on", "since": 5, "alerted": 0}, f)
    p.fan = chamber.Fan("printer", p.path)
    await p.status(41, 100)
    assert p.commands == speeds(20)


async def test_switched_off_and_on_it_takes_over_again(printing):
    p = printing("petg")
    await p.status(39)
    await p.status(39, 70)
    p.settings = {**p.settings, "on": False}
    await p.status(39)
    p.settings = {**p.settings, "on": True}
    await p.status(39)
    assert p.commands == speeds(20, 20)


# ----------------------------------------------------------- after a pause -----
async def test_off_after_a_pause_comes_back_on(printing):
    p = printing("petg")
    await p.status(42)
    await p.status(42)
    await p.status(42, 0, job="paused")
    await p.status(42, job="processing")
    assert p.commands == speeds(20)
    await p.status(42)
    assert p.commands == speeds(20, 20)
    await p.status(42)
    await p.status(42, 0)
    await p.status(42)
    assert p.commands == speeds(20, 20)


async def test_cooled_during_a_pause_it_stays_off(printing):
    p = printing("petg")
    await p.status(42)
    await p.status(42)
    await p.status(30, 0, job="paused")
    await p.status(30)
    await p.status(42)
    assert p.commands == speeds(20, 20)


async def test_set_by_hand_during_a_pause_it_stays(printing):
    p = printing("petg")
    await p.status(42)
    await p.status(42)
    await p.status(42, 70, job="paused")
    for _ in range(5):
        await p.status(42)
    assert p.commands == speeds(20)


# --------------------------------------------------- the printer not answering -----
async def test_asks_again_if_the_printer_does_nothing(printing):
    p = printing("pla")
    p.offline = True
    await p.status(34)
    p.offline = p.obeys = False
    for _ in range(40):
        await p.status(34)
    assert p.commands == speeds(20) * chamber.TRIES


async def test_a_slow_answer_is_not_a_change_by_hand(printing):
    p = printing("pla")
    p.obeys = False
    await p.status(34)
    await p.status(34, 8)
    await p.status(34, 20)
    p.obeys = True
    await p.status(38)
    assert p.commands == speeds(20, 50)


# ------------------------------------------------------------ at the end -----
@pytest.mark.parametrize("job", ["completed", "stopped"])
async def test_off_once_the_print_is_over(printing, job):
    p = printing("petg")
    await p.status(39)
    await p.status(39)
    p.offline = True
    await p.status(39, job=job)
    p.offline = False
    for _ in range(3):
        await p.status(39, job=job)
    await p.status(39, 60, job=job)
    assert p.commands == speeds(20, 0)


@pytest.mark.parametrize("fan", [0, 80])
async def test_what_the_file_or_you_set_at_the_end_stays(printing, fan):
    p = printing("petg")
    await p.status(39)
    await p.status(39)
    await p.status(39, fan)                   # M106 P1 S0 before END_PRINT
    await p.status(39)
    await p.status(39, job="completed")
    assert p.commands == speeds(20)


# --------------------------------------------------------- still too warm -----
@pytest.mark.parametrize("kind, hot, do", [
    ("pla", 42, "Open the door or take the lid off."),
    ("petg", 48, "Take the lid off, but keep the door closed.")])
async def test_alerts_once_if_the_fan_is_not_enough(printing, kind, hot, do):
    p = printing(kind)
    await p.status(hot - 1)
    await p.status(hot - 1)
    await p.status(hot - 1, after=600)
    assert p.sent == []
    await p.status(hot)
    await p.status(hot + 2)
    assert p.sent == [(f"K1C: chamber at {hot} °C", f"Box is printing with the case fan on full. {do}", 4)]
    await p.status(hot - 1)
    await p.status(hot)
    assert len(p.sent) == 1
    await p.status(hot - chamber.REARM)
    await p.status(hot)
    await p.status(hot, after=600)
    assert len(p.sent) == 2


async def test_the_fan_gets_time_to_work_first(printing):
    p = printing("pla")
    await p.status(44)
    await p.status(44)
    await p.status(43, after=200)
    assert p.sent == []
    await p.status(42, after=200)
    assert len(p.sent) == 1


@pytest.mark.parametrize("by_hand, says", [(30, "the case fan is at 30 %"), (0, "the case fan is off")])
async def test_alert_says_what_the_fan_is_doing(printing, by_hand, says):
    p = printing("pla")
    await p.status(34)
    await p.status(34)
    await p.status(34, by_hand)
    await p.status(43, after=600)
    assert says in p.sent[0][1] and len(p.commands) == 1


# ----------------------------------------------------------- moonraker -----
def test_reads_the_running_job(monkeypatch):
    job = {"filename": "sub/Box.gcode", "status": "in_progress",
           "metadata": {"filament_type": "PETG;PETG", "filament_color_used": "9, 0"}}

    class Answer:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): return json.dumps({"result": {"jobs": [job]}}).encode()

    monkeypatch.setattr(chamber.urllib.request, "urlopen", lambda url, timeout: Answer())
    assert chamber.printing_now("p", "/usr/data/printer_data/gcodes/sub/Box.gcode") == {"petg"}
    assert chamber.printing_now("p", "/x/Other.gcode") is None
    job["status"] = "completed"
    assert chamber.printing_now("p", "/x/Box.gcode") is None


# ------------------------------------------------------------ settings -----
USUAL = {"on": True, "speed_low": 20, "speed_mid": 50, "speed_high": 100,
         "pla_low": 33, "pla_mid": 38, "pla": 40, "pla_alert": 42,
         "petg_low": 38, "petg_mid": 44, "petg": 46, "petg_alert": 48}


def test_settings_are_kept(tmp_path):
    a = make(tmp_path)
    assert a.listing()["fan"] == USUAL
    a.apply({"fan": {"on": False, "pla_low": 30, "speed_mid": 60}})
    assert make(tmp_path).fan == {**USUAL, "on": False, "pla_low": 30, "speed_mid": 60}


@pytest.mark.parametrize("change", [{"pla": 42}, {"petg_low": 44}, {"petg_alert": 46}, {"speed_mid": 20}, {"speed_low": 5},
                                    {"speed_high": 101}, {"pla_low": 10}, {"petg": "warm"}, {"on": "yes"}])
def test_refused_settings_change_nothing(tmp_path, change):
    a = make(tmp_path)
    with pytest.raises(ValueError):
        a.apply({"fan": change, "alerts": [{"id": "started", "on": True}]})
    assert a.fan == USUAL and not a.on("started") and not (tmp_path / "alerts.json").exists()


@pytest.mark.parametrize("saved, now", [
    ({"on": False, "petg": 43, "petg_alert": 48}, {"on": False}),            # 43 is below the new middle step
    ({"pla": 41, "pla_alert": 43}, {"pla": 41, "pla_alert": 43})])
def test_settings_from_the_one_speed_rule(tmp_path, saved, now):
    own = {"id": "a", "kind": "progress", "value": 50}
    (tmp_path / "alerts.json").write_text(json.dumps({"fan": saved, "own": [own]}))
    a = make(tmp_path)
    assert a.fan == {**USUAL, **now} and len(a.own) == 1


async def test_page_changes_it(client):  # noqa: F811
    r = await client.post("/alerts/fan", json={"petg": "45"})
    assert (await r.json())["fan"]["petg"] == 45
    r = await client.post("/alerts/save", json={"fan": {"pla": 42, "pla_alert": 44}})
    assert (await r.json())["fan"]["pla_alert"] == 44
    r = await client.post("/alerts/fan", json={"pla": 44})
    assert r.status == 400 and (await r.json())["error"] == "PLA's temperatures must each be higher than the one before."
