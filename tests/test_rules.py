"""Layer rules against made-up printer statuses: what they send to the printer and which alerts they raise."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PRINTER_HOST", "127.0.0.1")

import rules as layer_rules  # noqa: E402

FILE = "/usr/data/printer_data/gcodes/Cube.gcode"


class Printer:
    """Records what the rules send and notify."""

    def __init__(self):
        self.sent, self.alerts, self.fail = [], [], False

    async def send(self, params):
        if self.fail:
            raise ConnectionError("down")
        self.sent.append(params)

    async def notify(self, title, body, priority=3, *_):
        self.alerts.append((title, body, priority))


def status(layer, state="printing", file=FILE, total=40, speed=100):
    return {"printFileName": file, "layer": layer, "TotalLayer": total, "curFeedratePct": speed}, state


@pytest.fixture
def r(tmp_path):
    return layer_rules.Rules(str(tmp_path / "rules.json"))


def run(coro):
    return asyncio.run(coro)


async def feed(r, p, layer, state="printing", **kw):
    d, job = status(layer, state, **kw)
    await r.on_status(d, job, p.send, p.notify, "Cube", "K1C")


def add(r, kind, layer, at=1, **extra):
    d, job = status(at)
    return r.add({"kind": kind, "layer": layer, "file": FILE, **extra}, d, job)


def test_notify_fires_once_at_its_layer(r):
    p = Printer()
    add(r, "notify", 5)

    async def go():
        for layer in (3, 4, 5, 5, 6):
            await feed(r, p, layer)
    run(go())
    assert p.alerts == [("K1C: layer 5", "Cube has reached layer 5 of 40.", 4)]
    assert p.sent == []
    assert r.rules[0]["state"] == "done"


def test_pause_sends_pause_then_done_when_printer_pauses(r):
    p = Printer()
    add(r, "pause", 10)

    async def go():
        await feed(r, p, 9)
        await feed(r, p, 10)
        await feed(r, p, 10)                 # still printing: no second pause
        await feed(r, p, 10, "paused")
    run(go())
    assert p.sent == [{"pause": 1}]
    assert r.rules[0]["state"] == "done"
    assert r.pause_was_ours() == 10
    assert p.alerts == []                    # the notifier's paused alert says why, not the rule


def test_pause_is_not_sent_late(r):
    p = Printer()
    add(r, "pause", 10)
    run(feed(r, p, 12))                      # never saw layer 10
    assert p.sent == []
    assert r.rules[0]["state"] == "missed"
    assert "didn't pause at layer 10" in p.alerts[0][0]


def test_pause_skipped_when_already_paused(r):
    p = Printer()
    add(r, "pause", 10)
    run(feed(r, p, 10, "paused"))
    assert p.sent == [] and r.rules[0]["state"] == "done"


def test_pause_retried_when_send_fails(r):
    p = Printer()
    add(r, "pause", 10)
    p.fail = True
    run(feed(r, p, 10))
    assert r.rules[0]["state"] == "waiting"
    p.fail = False
    run(feed(r, p, 10))
    assert p.sent == [{"pause": 1}]


def test_pause_reported_when_printer_ignores_it(r, monkeypatch):
    p = Printer()
    add(r, "pause", 10)
    run(feed(r, p, 10))
    r.rules[0]["sent"] -= layer_rules.PAUSE_CONFIRM_SECS + 1
    run(feed(r, p, 10))
    assert r.rules[0]["state"] == "failed"
    assert "didn't pause" in p.alerts[0][0]


def test_speed_range_sets_then_restores(r):
    p = Printer()
    add(r, "speed", 12, until=15, percent=80)

    async def go():
        await feed(r, p, 11, speed=110)
        await feed(r, p, 12, speed=110)
        for layer in (13, 14, 15):
            await feed(r, p, layer, speed=80)
        await feed(r, p, 16, speed=80)
        await feed(r, p, 17, speed=110)
    run(go())
    assert p.sent == [{"setFeedratePct": 80}, {"setFeedratePct": 110}]
    assert r.rules[0]["state"] == "done"


def test_speed_applied_when_joining_mid_range(r):
    p = Printer()
    add(r, "speed", 12, until=15, percent=80)
    run(feed(r, p, 14))
    assert p.sent == [{"setFeedratePct": 80}]


def test_removing_active_speed_puts_speed_back(r):
    p = Printer()
    rule = add(r, "speed", 12, until=20, percent=80)
    run(feed(r, p, 12))
    r.remove(rule["id"])
    run(feed(r, p, 13, speed=80))
    assert p.sent == [{"setFeedratePct": 80}, {"setFeedratePct": 100}]
    assert r.rules == []


def test_print_ending_restores_speed_and_clears(r):
    p = Printer()
    add(r, "speed", 12, until=40, percent=80)
    add(r, "notify", 30, at=1)
    run(feed(r, p, 12))
    run(feed(r, p, 20, "stopped", speed=80))
    assert p.sent == [{"setFeedratePct": 80}, {"setFeedratePct": 100}]
    assert r.rules == [] and r.file is None


def test_new_file_clears_rules(r):
    p = Printer()
    add(r, "notify", 30)
    run(feed(r, p, 2, file="/usr/data/printer_data/gcodes/Other.gcode"))
    assert r.rules == [] and p.alerts == []


def test_brief_states_keep_rules(r):
    p = Printer()
    add(r, "notify", 30)
    run(feed(r, p, 5, "error"))
    run(feed(r, p, 5, "processing"))
    assert len(r.rules) == 1


def test_rules_survive_a_restart(tmp_path):
    path = str(tmp_path / "rules.json")
    first = layer_rules.Rules(path)
    add(first, "pause", 10)
    again = layer_rules.Rules(path)
    assert again.file == FILE and again.rules[0]["layer"] == 10


@pytest.mark.parametrize("body,at,reason", [
    ({"kind": "pause", "layer": 5}, 5, "already on layer 5"),
    ({"kind": "pause", "layer": 41}, 1, "only has 40 layers"),
    ({"kind": "jump", "layer": 5}, 1, "notify, pause or speed"),
    ({"kind": "speed", "layer": 5, "until": 4, "percent": 80}, 1, "can't be before"),
    ({"kind": "speed", "layer": 5, "until": 9, "percent": 300}, 1, "30 to 200"),
    ({"kind": "pause", "layer": 5, "file": "/other.gcode"}, 1, "different print"),
])
def test_add_refuses(r, body, at, reason):
    d, job = status(at)
    with pytest.raises(ValueError, match=reason):
        r.add(body, d, job)


def test_add_refuses_without_a_print(r):
    d, job = status(1, "idle", file=None)
    with pytest.raises(ValueError, match="no print running"):
        r.add({"kind": "notify", "layer": 5}, d, job)


def test_add_refuses_overlapping_speeds(r):
    add(r, "speed", 10, until=20, percent=80)
    with pytest.raises(ValueError, match="already have a speed"):
        add(r, "speed", 15, until=25, percent=90)
    add(r, "speed", 21, until=25, percent=90)


def test_listing_only_shows_this_prints_rules(r):
    add(r, "notify", 30)
    d, job = status(3)
    assert len(r.listing(d, job)["rules"]) == 1
    d, job = status(3, file="/other.gcode")
    assert r.listing(d, job)["rules"] == []
    d, job = status(3, "idle", file=None)
    assert r.listing(d, job)["file"] is None
