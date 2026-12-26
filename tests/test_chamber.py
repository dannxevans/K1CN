"""The case fan for a warm chamber: when it comes on, when it's left alone, and its settings."""
import json

import pytest

from test_ai import Sent
from test_alerts import client, make  # noqa: F401

import chamber

ON = {"gcodeCmd": "M106 P1 S255"}


class Print:
    """A print the fan is watching, one status at a time."""
    def __init__(self, tmp_path, monkeypatch, *kinds):
        self.path = str(tmp_path / "fan.json")
        self.settings = make(tmp_path).fan
        self.d = {"printFileName": "/x/Box.gcode", "printStartTime": 5, "caseFanPct": 0}
        self.kinds, self.lookups = set(kinds), 0
        self.commands, self.sent, self.clock, self.offline = [], Sent(), 1000.0, False
        monkeypatch.setattr(chamber, "printing_now", self.lookup)
        self.fan = chamber.Fan("printer", self.path)

    def lookup(self, host, file):
        self.lookups += 1
        return self.kinds or None

    async def send(self, params):
        if self.offline:
            raise ConnectionError("not connected to the printer")
        self.commands.append(params)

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


# ---------------------------------------------------------- coming on -----
@pytest.mark.parametrize("kind, warm", [("pla", 35), ("petg", 40)])
async def test_comes_on_over_its_temperature(printing, kind, warm):
    p = printing(kind)
    await p.status(warm)
    assert p.commands == []
    await p.status(warm + 1)
    assert p.commands == [ON]
    await p.status(warm + 1, 100)
    await p.status(warm - 10)
    await p.status(warm + 3)
    assert p.commands == [ON] and p.sent == [] and p.lookups == 1


async def test_a_print_with_both_follows_pla(printing):
    p = printing("pla", "petg")
    await p.status(36)
    assert p.commands == [ON]


@pytest.mark.parametrize("kinds", [("other",), ("pla", "other"), ()])
async def test_anything_else_is_left_alone(printing, kinds):
    p = printing(*kinds)
    for _ in range(50):
        await p.status(60)
    assert p.commands == [] and p.sent == []


async def test_only_while_printing_and_switched_on(printing):
    p = printing("pla")
    for job in ("paused", "processing", "idle", "completed", "stopped", "error"):
        await p.status(50, job=job)
    p.settings = {**p.settings, "on": False}
    await p.status(50)
    assert p.commands == []


async def test_already_on_full_needs_nothing(printing):
    p = printing("pla")
    await p.status(38, 100)
    assert p.commands == []


async def test_turned_down_it_stays_down_for_that_print_only(printing):
    p = printing("pla")
    await p.status(36)
    await p.status(36, 100)
    await p.status(36, 40)
    for _ in range(10):
        await p.status(38)
    assert p.commands == [ON]
    p.fan = chamber.Fan("printer", p.path)          # nor does a restart turn it back up
    await p.status(38)
    assert p.commands == [ON]
    p.d["printStartTime"] = 6
    await p.status(38)
    assert p.commands == [ON, ON]


async def test_turned_down_once_the_chamber_has_cooled(printing):
    p = printing("pla")
    await p.status(36)
    await p.status(33, 100)
    await p.status(33, 0)
    await p.status(37, after=600)
    assert p.commands == [ON]


async def test_off_after_a_pause_comes_back_on(printing):
    p = printing("petg")
    await p.status(42)
    await p.status(42, 100)
    await p.status(42, 0, job="paused")
    await p.status(42, job="processing")
    assert p.commands == [ON]
    await p.status(42)
    assert p.commands == [ON, ON]
    await p.status(42, 100)
    await p.status(42, 0)
    await p.status(42)
    assert p.commands == [ON, ON]


async def test_turned_down_before_a_pause_stays_down(printing):
    p = printing("petg")
    await p.status(42)
    await p.status(42, 100)
    await p.status(42, 0)
    await p.status(42, job="paused")
    await p.status(42)
    assert p.commands == [ON]


async def test_asks_again_if_the_printer_does_nothing(printing):
    p = printing("pla")
    p.offline = True
    await p.status(36)
    p.offline = False
    for _ in range(40):
        await p.status(36)
    assert p.commands == [ON] * chamber.TRIES


async def test_looks_again_for_the_filament_after_a_minute(printing):
    p = printing()
    for _ in range(6):
        await p.status(36)
    assert p.lookups == 1
    p.kinds = {"pla"}
    await p.status(36, after=60)
    assert p.lookups == 2 and p.commands == [ON]


# --------------------------------------------------------- still too warm -----
@pytest.mark.parametrize("kind, hot, do", [
    ("pla", 40, "Open the door or take the lid off."),
    ("petg", 45, "Take the lid off, but keep the door closed.")])
async def test_alerts_once_if_the_fan_is_not_enough(printing, kind, hot, do):
    p = printing(kind)
    await p.status(hot - 1)
    await p.status(hot - 1, 100)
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
    assert len(p.sent) == 2


async def test_the_fan_gets_time_to_work_first(printing):
    p = printing("pla")
    await p.status(44)
    await p.status(44, 100)
    await p.status(43, after=200)
    assert p.sent == []
    await p.status(42, after=200)
    assert len(p.sent) == 1


async def test_alert_says_the_fan_is_down(printing):
    p = printing("pla")
    await p.status(36, 100)
    await p.status(36, 20)
    await p.status(41, after=600)
    assert "the case fan is at 20 %" in p.sent[0][1]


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
def test_settings_are_kept(tmp_path):
    a = make(tmp_path)
    assert a.listing()["fan"] == {"on": True, "pla": 35, "pla_alert": 40, "petg": 40, "petg_alert": 45}
    a.apply({"fan": {"on": False, "pla": 33}})
    assert make(tmp_path).fan == {"on": False, "pla": 33, "pla_alert": 40, "petg": 40, "petg_alert": 45}


@pytest.mark.parametrize("change", [{"pla": 40}, {"petg_alert": 40}, {"pla": 10}, {"petg": "warm"}, {"on": "yes"}])
def test_refused_settings_change_nothing(tmp_path, change):
    a = make(tmp_path)
    before = dict(a.fan)
    with pytest.raises(ValueError):
        a.apply({"fan": change, "alerts": [{"id": "started", "on": True}]})
    assert a.fan == before and not a.on("started") and not (tmp_path / "alerts.json").exists()


async def test_page_changes_it(client):  # noqa: F811
    r = await client.post("/alerts/fan", json={"petg": "38"})
    assert (await r.json())["fan"]["petg"] == 38
    r = await client.post("/alerts/save", json={"fan": {"pla": 34, "pla_alert": 39}})
    assert (await r.json())["fan"]["pla_alert"] == 39
    r = await client.post("/alerts/fan", json={"pla": 39})
    assert r.status == 400 and "higher" in (await r.json())["error"]
