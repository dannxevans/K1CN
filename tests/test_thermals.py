"""The temperatures on the alerts page: read once from the printer's own history, then a point at a time."""
import urllib.error

from aiohttp.test_utils import TestClient, TestServer

import chamber
import server
import thermals


class Printer:
    def __init__(self):
        self.asked, self.bed, self.now = [], 70.0, 100_000.0

    def get(self, url):
        self.asked.append(url.rsplit("/", 1)[-1].split("?")[0])
        if url.endswith("temperature_store"):
            return {"extruder": {"temperatures": [250.04] * 600, "targets": [250.0] * 600},
                    "heater_bed": {"temperatures": [40.0] * 300 + [69.4] * 300, "targets": [0] * 600},
                    "temperature_fan main_board": {"temperatures": [70.5] * 600, "targets": [60.0] * 600},
                    "temperature_sensor chassis": {"temperatures": [41.7] * 600}}
        assert "temperature_fan%20main_board" in url
        return {"status": {"extruder": {"temperature": 250.17, "target": 250.0, "power": 0.448},
                           "heater_bed": {"temperature": 69.51, "target": self.bed, "power": 0.061},
                           "temperature_fan main_board": {"temperature": 70.46, "target": 60.0, "speed": 1.0},
                           "temperature_sensor chassis": {"temperature": 41.71}}}


def make():
    p = Printer()
    return p, thermals.Thermals("printer", get=p.get, clock=lambda: p.now)


def test_what_each_row_says():
    _, t = make()
    rows = [(s["name"], s["power"], s["actual"], s["target"]) for s in t.listing()["sensors"]]
    assert rows == [("Extruder", 45, 250.2, 250.0), ("Heater bed", 6, 69.5, 70.0),
                    ("Main board", 100, 70.5, 60.0), ("Case", None, 41.7, None)]


def test_ten_minutes_thinned_and_level():
    _, t = make()
    r = t.listing()
    assert r["seconds"][0] == -600 and r["seconds"][-1] == 0 and len(r["seconds"]) == 121
    assert all(len(s["temperatures"]) == len(s["targets"]) == 121 for s in r["sensors"])


def test_the_beds_target_is_filled_in_only_where_it_was_near_it():
    _, t = make()
    bed = t.listing()["sensors"][1]
    assert bed["targets"][0] is None and bed["targets"][-2:] == [70.0, 70.0]


def test_the_long_history_is_read_once_and_two_pages_share_a_look():
    p, t = make()
    t.listing()
    t.listing()
    assert p.asked == ["query", "temperature_store"]
    for _ in range(200):
        p.now += 5
        r = t.listing()
    assert p.asked.count("temperature_store") == 1
    assert len(r["seconds"]) == 121 and r["seconds"][0] == -600


def test_history_is_read_again_after_nobody_looked():
    p, t = make()
    t.listing()
    p.now += 120
    assert len(t.listing()["seconds"]) == 121
    assert p.asked.count("temperature_store") == 2


def test_the_cases_target_starts_with_the_print():
    p, t = make()
    case = t.listing((40, p.now - 300))["sensors"][3]
    assert case["target"] == 40 and case["targets"][:60] == [None] * 60 and set(case["targets"][60:]) == {40}
    p.now += 5
    case = t.listing()["sensors"][3]                       # the print is over
    assert case["target"] is None and case["targets"][-2:] == [40, None]


def test_heater_off():
    p, t = make()
    p.bed = 0.0
    bed = t.listing()["sensors"][1]
    assert bed["target"] is None and set(bed["targets"]) == {None}


async def test_route_and_a_printer_thats_off():
    class W:
        _, thermals = make()
        fan = chamber.Fan("printer")

        @staticmethod
        def status():
            return {}, "idle"
    async with TestClient(TestServer(server.make_app(type("P", (), {"devices": None})(), "K1C", W))) as c:
        r = await c.get("/thermals")
        assert r.status == 200 and len((await r.json())["sensors"]) == 4

        def off(url):
            raise urllib.error.URLError("no route")
        W.thermals = thermals.Thermals("printer", get=off)
        assert (await c.get("/thermals")).status == 502
