"""The alerts page: turning alerts on and off, how sure the AI must be, and Danny's own alerts."""
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from test_ai import Sent, frame, looked, watcher

import alerts
import notifier
import push as apple
import server

ALL = {"paused", "runout", "error", "completed", "stopped"}


def make(tmp_path, **kw):
    return alerts.Alerts(ALL, path=str(tmp_path / "alerts.json"), **kw)


def watching(monkeypatch, tmp_path):
    w, sent = watcher(monkeypatch, tmp_path)
    w.alerts = make(tmp_path)
    return w, sent


# ---------------------------------------------------------- built-in ones -----
def test_follows_the_settings_until_the_page_changes_something(tmp_path):
    a = make(tmp_path, warn_at=0.4)
    assert a.on("paused") and a.on("ai_early") and not a.on("started")
    assert a.ai == {"warn": 40, "sure": 65, "times": 2, "minutes": 10}
    assert not make(tmp_path, ai_watch=False).on("ai_early")
    a.change({"id": "paused", "on": False})
    a.change_ai({"warn": 70, "sure": 75})
    again = make(tmp_path, warn_at=0.4)
    assert not again.on("paused") and again.on("runout")
    assert again.ai == {"warn": 70, "sure": 75, "times": 2, "minutes": 10}


async def test_an_alert_turned_off_is_not_sent(monkeypatch, tmp_path):
    w, sent = watching(monkeypatch, tmp_path)
    await w.handle(frame(1))
    w.alerts.change({"id": "paused", "on": False})
    await w.handle(frame(5))
    assert sent == []
    w.alerts.change({"id": "resumed", "on": True})
    await w.handle(frame(1))
    assert [s[0] for s in sent] == ["K1C resumed"]


async def test_urgent_changes_only_what_the_page_says(monkeypatch, tmp_path):
    w, sent = watching(monkeypatch, tmp_path)
    await w.handle(frame(1))
    await w.handle(frame(1, 505))                # a message: never urgent unless the page says so
    assert sent[-1][2] == 3
    w.alerts.change({"id": "paused", "urgent": False})
    await w.handle(frame(5))
    await looked(w)
    assert sent[-1][0] == "K1C paused: swap filament" and sent[-1][2] == 3


async def test_ai_limits_apply_to_the_next_score(monkeypatch, tmp_path):
    w, sent = watching(monkeypatch, tmp_path)
    await w.handle(frame(1))
    w.alerts.change_ai({"warn": 70, "sure": 80, "times": 3})
    await w.ai_scores([0.65, 0.66, 0.72, 0.72])
    assert sent == []
    await w.ai_scores([0.72])
    assert [s[0] for s in sent] == ["K1C: Creality AI suspects a problem"]


@pytest.mark.parametrize("body", [{"warn": 0}, {"warn": 90}, {"sure": 40}, {"times": 1.5}, {"minutes": "x"},
                                  {"minutes": float("nan")}])
def test_bad_ai_limits_change_nothing(tmp_path, body):
    a = make(tmp_path)
    with pytest.raises(ValueError):
        a.change_ai(body)
    assert a.ai == {"warn": 60, "sure": 65, "times": 2, "minutes": 10}


def test_a_broken_file_still_starts(tmp_path):
    (tmp_path / "alerts.json").write_text('{"alerts": {"paused": {"on": false}}, "own": [{"kind": "nope"}]}')
    a = make(tmp_path)
    assert not a.on("paused") and a.own == []
    (tmp_path / "alerts.json").write_text("not json")
    assert make(tmp_path).on("paused")


# --------------------------------------------------------------- own ones -----
async def run(a, sent, job="printing", now=0, **d):
    await a.on_status({**frame(1), **d}, job, sent, "Spacers", "K1C", now=now)


def add(a, kind, value, **kw):
    a.put_own({"kind": kind, "value": value, **kw})
    return a.own[-1]["id"]


async def test_progress_goes_once_as_it_is_reached(tmp_path):
    a, sent = make(tmp_path), Sent()
    add(a, "progress", 50, name="Half way", urgent=True)
    for p in (48, 49, 50, 51):
        await run(a, sent, printProgress=p)
    assert sent == [("K1C: Half way", "Spacers is on layer 380 of 580.", 5)]
    await run(a, sent, printProgress=10, printStartTime=1797490000)       # the next print
    await run(a, sent, printProgress=52, printStartTime=1797490000)
    assert len(sent) == 2


async def test_nothing_for_a_mark_already_past(tmp_path):
    a, sent = make(tmp_path), Sent()
    add(a, "progress", 50)
    add(a, "layer", 2)
    add(a, "minutes_left", 200)
    for p in (67, 68):
        await run(a, sent, printProgress=p)        # layer 380, 150 min left: the notifier has just restarted
    assert sent == []


async def test_layer_and_time_left(tmp_path):
    a, sent = make(tmp_path), Sent()
    add(a, "layer", 2)
    add(a, "minutes_left", 30)
    await run(a, sent, layer=1, printProgress=1, printLeftTime=0)          # not worked out yet
    await run(a, sent, layer=1, printProgress=1, printLeftTime=3600)
    await run(a, sent, layer=2, printProgress=1, printLeftTime=3500)
    assert [s[0] for s in sent] == ["K1C: layer 2"]
    await run(a, sent, layer=9, printProgress=50, printLeftTime=1790)
    assert [s[0] for s in sent] == ["K1C: layer 2", "K1C: 30 min left"]


async def test_still_paused_goes_once_a_pause(tmp_path):
    a, sent = make(tmp_path), Sent()
    add(a, "paused_for", 15)
    for t in (0, 600, 890):
        await run(a, sent, "paused", now=t)
    assert sent == []
    await run(a, sent, "paused", now=900)
    await run(a, sent, "paused", now=2000)
    assert [s[0] for s in sent] == ["K1C: still paused after 15 min"]
    await run(a, sent, "printing", now=2100)
    await run(a, sent, "paused", now=2200)
    await run(a, sent, "paused", now=3100)
    assert len(sent) == 2


async def test_chamber_does_not_flutter(tmp_path):
    a, sent = make(tmp_path), Sent()
    add(a, "chamber_above", 45)
    for c in (44, 45, 46, 45, 46, 44, 47):
        await run(a, sent, boxTemp=c)
    assert [s[0] for s in sent] == ["K1C: chamber at 46 °C"]
    await run(a, sent, boxTemp=42)
    await run(a, sent, boxTemp=46)
    assert len(sent) == 2


async def test_bed_cooled_only_after_a_print(tmp_path):
    a, sent = make(tmp_path), Sent()
    add(a, "bed_below", 35)
    await run(a, sent, "idle", bedTemp0="22.0")
    await run(a, sent, bedTemp0="30.0")            # warming up
    await run(a, sent, "completed", bedTemp0="75.0")
    await run(a, sent, "idle", bedTemp0="36.0")
    assert sent == []
    await run(a, sent, "idle", bedTemp0="35.0")
    await run(a, sent, "idle", bedTemp0="30.0")
    assert [s[0] for s in sent] == ["K1C: bed down to 35 °C"]
    add(a, "bed_below", 40)                        # added with the bed already cold
    await run(a, sent, "idle", bedTemp0="30.0")
    assert len(sent) == 1


async def test_turned_off_then_on_does_not_send_late(tmp_path):
    a, sent = make(tmp_path), Sent()
    i = add(a, "progress", 50)
    await run(a, sent, printProgress=40)
    a.put_own({"id": i, "kind": "progress", "value": 50, "on": False})
    await run(a, sent, printProgress=60)
    a.put_own({"id": i, "kind": "progress", "value": 50, "on": True})
    await run(a, sent, printProgress=61)
    assert sent == []


async def test_own_alerts_reach_the_watcher(monkeypatch, tmp_path):
    w, sent = watching(monkeypatch, tmp_path)
    add(w.alerts, "progress", 68)
    await w.handle(frame(1))
    await w.handle(frame(1, printProgress=68))
    assert [s[0] for s in sent] == ["K1C: 68 % done"]


def test_own_alerts_are_checked_and_kept(tmp_path):
    a = make(tmp_path)
    i = add(a, "progress", "80", name="  Nearly\n there ")
    assert make(tmp_path).own == [{"id": i, "kind": "progress", "value": 80, "name": "Nearly there",
                                   "urgent": False, "on": True}]
    for bad in ({"kind": "progress", "value": 80}, {"kind": "progress", "value": 100}, {"kind": "x", "value": 1},
                {"kind": [], "value": 1}, {"kind": "layer", "value": None}, {"id": "gone", "kind": "layer", "value": 3},
                {"kind": "layer", "value": 3, "on": "yes"}):
        with pytest.raises(ValueError):
            a.put_own(bad)
    a.remove_own(i)
    assert make(tmp_path).own == []


def test_saves_every_change_or_none(tmp_path):
    a = make(tmp_path)
    one, two = add(a, "progress", 50), add(a, "progress", 60)
    three = add(a, "layer", 2)
    a.apply({"alerts": [{"id": "paused", "on": False}, {"id": "completed", "urgent": True}], "ai": {"warn": 62},
             "own": [{"id": one, "kind": "progress", "value": 60}, {"id": two, "kind": "progress", "value": 50},
                     {"kind": "layer", "value": 2, "name": "again"}], "remove": [three]})
    good = (tmp_path / "alerts.json").read_text()
    assert not a.on("paused") and a.urgent("completed") and a.ai["warn"] == 62
    assert [x["value"] for x in a.own] == [60, 50, 2] and a.own[2]["name"] == "again"
    listing = json.dumps(a.listing())
    for bad in ({"alerts": [{"id": "paused", "on": True}], "ai": {"warn": 90}},
                {"ai": {"warn": 61}, "own": [{"kind": "progress", "value": 50}]},
                {"remove": [one], "own": [{"id": "gone", "kind": "layer", "value": 9}]},
                {"alerts": [{"id": "paused", "on": True}, "x"]}, {"own": {"kind": "layer"}}, {"ai": [1]}):
        with pytest.raises(ValueError):
            a.apply(bad)
        assert json.dumps(a.listing()) == listing and (tmp_path / "alerts.json").read_text() == good


def test_ntfy_titles_can_hold_any_letter():
    assert notifier._header("K1C paused") == "K1C paused"
    assert notifier._header("K1C: 46 °C").isascii()


# --------------------------------------------------------------- the page -----
@pytest.fixture
async def client(monkeypatch, tmp_path):
    w, _ = watching(monkeypatch, tmp_path)
    push = apple.Push(None, apple.Devices(str(tmp_path / "devices.json")), "K1C")
    async with TestClient(TestServer(server.make_app(push, "K1C", w))) as c:
        yield c


async def test_page_and_its_changes(client):
    r = await client.get("/")
    assert r.status == 200 and "text/html" in r.headers["Content-Type"]
    now = await (await client.get("/alerts")).json()
    assert now["printer"] == "K1C" and not now["connected"] and len(now["alerts"]) == len(alerts.BUILT_IN)
    now = await (await client.post("/alerts", json={"id": "started", "on": True})).json()
    assert next(a for a in now["alerts"] if a["id"] == "started")["on"]
    assert now["live"] == {"chamber": None, "fan": None, "print": None}
    now = await (await client.post("/alerts/ai", json={"warn": 62})).json()
    assert now["ai"]["warn"] == 62
    now = await (await client.post("/alerts/own", json={"kind": "layer", "value": 2})).json()
    now = await (await client.post("/alerts/remove", json={"id": now["own"][0]["id"]})).json()
    assert now["own"] == []
    now = await (await client.post("/alerts/save", json={"alerts": [{"id": "started", "on": False}],
                                                         "own": [{"kind": "layer", "value": 4}]})).json()
    assert now["own"][0]["value"] == 4 and not next(a for a in now["alerts"] if a["id"] == "started")["on"]


def test_live_figures_for_the_page():
    d = {"printFileName": "/usr/data/printer_data/gcodes/Mould half A.gcode", "printProgress": 12, "layer": 30,
         "TotalLayer": 210, "printLeftTime": 7260, "boxTemp": 41.95, "caseFanPct": 20}
    assert server.live(d, "printing") == {"chamber": 42, "fan": 20, "print": {
        "file": "Mould half A", "progress": 12, "layer": 30, "layers": 210, "minutes_left": 121}}
    assert server.live(d, "completed") == {"chamber": 42, "fan": 20, "print": None}
    assert server.live({}, "paused")["print"]["minutes_left"] is None


async def test_refusals(client):
    r = await client.post("/alerts/ai", json={"warn": 90})
    assert r.status == 400 and "lower than the first" in (await r.json())["error"]
    assert (await client.post("/alerts", json={"id": "nope", "on": True})).status == 400
    assert (await client.post("/alerts/test", json={})).status == 503
    # What another website could send through a browser without asking first
    r = await client.post("/alerts", data=json.dumps({"id": "paused", "on": False}),
                          headers={"Content-Type": "text/plain"})
    assert r.status == 415
