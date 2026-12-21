"""How often the Live Activity is updated, and at which Apple push priority."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PRINTER_HOST", "127.0.0.1")

import push  # noqa: E402

TOKEN = "ab" * 32


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


def make(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(push.time, "time", clock)
    p = push.Push(apns=object(), devices=None, printer_name="K1C")
    sent = []

    async def send(token, dev, payload, push_type="alert", priority=10):
        sent.append(priority)

    p._send = send
    return p, clock, sent


def state(layer, status="printing"):
    return {"status": status, "progress": layer / 100, "layer": layer}


def test_routine_updates_go_high_priority_every_few_minutes(monkeypatch):
    p, clock, sent = make(monkeypatch)
    dev = {}
    for minute in range(10):
        asyncio.run(p._update(dev, TOKEN, state(minute + 1)))
        clock.now += 60
    # The first is high; then low each minute, with a high one once CATCH_UP_SECS has passed since the last.
    assert sent == [10, 5, 5, 10, 5, 5, 10, 5, 5, 10]


def test_a_new_status_is_always_high_priority(monkeypatch):
    p, clock, sent = make(monkeypatch)
    asyncio.run(p._update({}, TOKEN, state(1)))
    clock.now += 60
    asyncio.run(p._update({}, TOKEN, state(1, "paused")))
    assert sent == [10, 10]


def test_nothing_new_sends_nothing(monkeypatch):
    p, clock, sent = make(monkeypatch)
    asyncio.run(p._update({}, TOKEN, state(1)))
    clock.now += 600
    asyncio.run(p._update({}, TOKEN, state(1)))
    assert sent == [10]
