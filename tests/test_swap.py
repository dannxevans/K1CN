"""Filament taken out at a pause is a colour change; a sensor that empties by itself is a runout."""
import pytest

from test_ai import apple, frame, notifier, watcher


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0

    monkeypatch.setattr(notifier.time, "monotonic", lambda: Clock.now)
    return Clock


def titles(sent):
    return [title.split(": ")[-1] for title, _, _ in sent]


async def test_filament_taken_out_at_a_pause_is_not_a_runout(monkeypatch, tmp_path, clock):
    w, sent = watcher(monkeypatch, tmp_path)
    await w.handle(frame(1, materialDetector1=0))
    await w.handle(frame(5))
    clock.now += 60
    await w.handle({"materialDetector1": 1})
    await w.handle({"nozzleTemp": 240})
    assert w.swapping
    await w.handle({"materialDetector1": 0})
    await w.handle({"state": 1})
    assert titles(sent) == ["swap filament"]
    # The next one, mid-print, is a runout
    await w.handle({"materialDetector1": 1})
    assert titles(sent) == ["swap filament", "filament ran out"]


@pytest.mark.parametrize("frames", [
    [{"materialDetector1": 1}, {"state": 5}],
    [{"state": 5, "materialDetector1": 1}],
    [{"state": 5}, {"materialDetector1": 1}],
])
async def test_a_runout_still_alerts_in_any_order(monkeypatch, tmp_path, clock, frames):
    w, sent = watcher(monkeypatch, tmp_path)
    await w.handle(frame(1, materialDetector1=0))
    for f in frames:
        await w.handle(f)
        clock.now += 2
    clock.now += 300
    await w.handle({"nozzleTemp": 200})
    assert titles(sent).count("filament ran out") == 1
    assert not w.swapping


async def test_already_paused_on_connecting(monkeypatch, tmp_path, clock):
    w, sent = watcher(monkeypatch, tmp_path)
    await w.handle(frame(5, materialDetector1=0))
    await w.handle({"materialDetector1": 1})
    assert sent == [] and w.swapping


async def test_resumed_with_no_filament_is_a_runout(monkeypatch, tmp_path, clock):
    w, sent = watcher(monkeypatch, tmp_path)
    await w.handle(frame(1, materialDetector1=0))
    await w.handle(frame(5))
    clock.now += 60
    await w.handle({"materialDetector1": 1})
    await w.handle({"state": 1})
    assert "filament ran out" in titles(sent)


def test_live_activity_text():
    empty = frame(5, materialDetector1=1)
    assert apple.content_state(empty, "paused")["message"] == "The filament has run out"
    assert "message" not in apple.content_state(empty, "paused", swapping=True)
