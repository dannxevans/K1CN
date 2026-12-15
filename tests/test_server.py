"""The layer rule endpoints TDX calls."""
import os
import sys

import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PRINTER_HOST", "127.0.0.1")

import push as apple  # noqa: E402
import rules as layer_rules  # noqa: E402
import server  # noqa: E402

TOKEN = "ab" * 32
FILE = "/usr/data/printer_data/gcodes/Cube.gcode"


class FakeWatcher:
    def __init__(self, path):
        self.rules = layer_rules.Rules(path)
        self.data = {"printFileName": FILE, "layer": 3, "TotalLayer": 40, "curFeedratePct": 100}

    def status(self):
        return self.data, "printing"


@pytest.fixture
async def client(tmp_path):
    devices = apple.Devices(str(tmp_path / "devices.json"))
    devices.register({"device_token": TOKEN, "environment": "sandbox", "name": "Test"})
    push = apple.Push(None, devices, "K1C")
    app = server.make_app(push, "K1C", FakeWatcher(str(tmp_path / "rules.json")))
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_rules_need_a_registered_iphone(client):
    assert (await client.get("/rules")).status == 403
    assert (await client.get("/rules", headers={"X-TDX-Device": "cd" * 32})).status == 403


async def test_add_list_remove(client):
    h = {"X-TDX-Device": TOKEN}
    r = await client.post("/rules", json={"file": FILE, "kind": "pause", "layer": 10}, headers=h)
    assert r.status == 200
    listing = await r.json()
    assert listing["layer"] == 3 and listing["total"] == 40 and listing["file"] == FILE
    rule = listing["rules"][0]
    assert rule["kind"] == "pause" and rule["state"] == "waiting"

    r = await client.post("/rules", json={"file": FILE, "kind": "pause", "layer": 2}, headers=h)
    assert r.status == 400 and "already on layer 3" in (await r.json())["error"]

    r = await client.post("/rules/remove", json={"id": rule["id"]}, headers=h)
    assert (await r.json())["rules"] == []


async def test_health_says_layer_rules_are_there(client):
    assert (await (await client.get("/health")).json())["layer_rules"] is True
