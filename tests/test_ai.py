"""Creality AI: its codes in the status, and early warnings from its log, with the scores from the print that
failed on 17 December 2026."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PRINTER_HOST", "127.0.0.1")
os.environ["NTFY_TOPIC"] = ""

import ai  # noqa: E402
import notifier  # noqa: E402
import push as apple  # noqa: E402

FILE = "/usr/data/printer_data/gcodes/Spacers x4_PETG_9h19m38s.gcode"
# What the AI scored from its first suspicion at 05:25 to the pause at 05:45, about 40 s apart
FAILED = [0.44, 0.57, 0.42, 0.50, 0.31, 0.47, 0.60, 0.47, 0.56, 0.66, 0.68, 0.66, 0.58, 0.47, 0.48, 0.56,
          0.63, 0.72, 0.84, 0.65, 0.84, 0.84, 0.83]


def frame(state=1, err=0, **extra):
    return {"state": state, "printFileName": FILE, "printProgress": 67, "printLeftTime": 9000, "layer": 380,
            "TotalLayer": 580, "printStartTime": 1797462000, "err": {"errcode": err, "key": err}, **extra}


# ------------------------------------------------------------ status -----
def test_ai_pause_is_paused_not_an_error():
    assert notifier.job_state(frame(5, 101)) == "paused"
    assert notifier.job_state(frame(5, 104)) == "paused"


def test_ai_warning_keeps_printing():
    assert notifier.job_state(frame(1, 500)) == "printing"
    assert notifier.job_state(frame(1, 505)) == "printing"


def test_other_codes_are_still_errors():
    assert notifier.job_state(frame(1, 2564)) == "error"
    assert notifier.job_state({**frame(5), "err": 2111}) == "error"


def test_live_activity_says_why_it_paused():
    state = apple.content_state(frame(5, 101), "paused")
    assert state["status"] == "paused"
    assert state["message"] == "Creality AI: possible failed print"
    assert apple.content_state(frame(1, 2564), "error")["message"] == "Error 2564"


# ------------------------------------------------------------ alerts -----
class Sent(list):
    async def __call__(self, title, body, priority=3, tags="", ntfy_only=False):
        self.append((title, body, priority))


def watcher(monkeypatch, tmp_path):
    sent = Sent()
    monkeypatch.setattr(notifier, "notify", sent)
    monkeypatch.setattr(notifier, "PUSH", None)
    w = notifier.Watcher()
    w.rules = notifier.layer_rules.Rules(str(tmp_path / "rules.json"))
    return w, sent


async def test_ai_pause_sends_one_alert_saying_why(monkeypatch, tmp_path):
    w, sent = watcher(monkeypatch, tmp_path)
    await w.handle(frame(1))
    await w.handle(frame(5, 101))
    assert len(sent) == 1
    title, body, priority = sent[0]
    assert title == "K1C paused: possible failed print"
    assert "spaghetti" in body and "layer 380 of 580" in body and "Resume or Stop" in body
    assert priority == 5
    await w.handle(frame(5, 101))
    assert len(sent) == 1


async def test_ai_warning_while_printing(monkeypatch, tmp_path):
    w, sent = watcher(monkeypatch, tmp_path)
    await w.handle(frame(1))
    await w.handle(frame(1, 500))
    assert [s[0] for s in sent] == ["K1C: possible failed print"]


async def test_a_colour_change_pause_still_says_swap_filament(monkeypatch, tmp_path):
    w, sent = watcher(monkeypatch, tmp_path)
    await w.handle(frame(1))
    await w.handle(frame(5))
    assert sent[0][0] == "K1C paused: swap filament"


# ------------------------------------------------------- early warning -----
def test_the_failed_print_warns_at_its_first_suspicion_then_once_more():
    w = ai.Warnings()
    alerts = [(i, w.check("job", [s], now=i * 40)) for i, s in enumerate(FAILED)]
    alerts = [(i, a) for i, a in alerts if a]
    assert alerts == [(0, (1, 0.44)), (9, (2, 0.66))]       # 05:25 and about 05:31


def test_a_lone_low_score_is_left_alone():
    # The successful prints before it had one stray suspicion each, hours apart
    w = ai.Warnings()
    assert w.check("job", [0.29], now=0) is None
    assert w.check("job", [0.26], now=3 * 3600) is None


def test_two_low_scores_close_together_warn():
    w = ai.Warnings()
    assert w.check("job", [0.30], now=0) is None
    assert w.check("job", [0.33], now=80) == (1, 0.33)


def test_a_new_print_starts_again():
    w = ai.Warnings()
    assert w.check("a", [0.7], now=0) == (2, 0.7)
    assert w.check("a", [0.9], now=40) is None
    assert w.check("b", [0.5], now=80) == (1, 0.5)


async def test_watcher_sends_early_warnings_only_while_printing(monkeypatch, tmp_path):
    w, sent = watcher(monkeypatch, tmp_path)
    await w.handle(frame(1))
    await w.ai_scores([0.44])
    assert sent[-1][0] == "K1C: Creality AI suspects a problem"
    assert "44 %" in sent[-1][1] and "layer 380 of 580" in sent[-1][1]
    await w.handle(frame(5))
    await w.ai_scores([0.9])
    assert len(sent) == 2          # the pause alert, and no early warning while paused


# ------------------------------------------------------------- log -----
LINE = b"[2026/12/17-05:25:26.727378] [INFO ] [AI_DetectStateManager] [ai_engine_app.cpp](391) - " \
       b"AIPrintingDet completed, and the target is detected, score = %s\n"
OTHER = b"[2026/12/17-05:25:27.022781] [INFO ] [memory_monitor.cpp](54) - memory consumption:12828 KB\n"


class Printer:
    def __init__(self, text=b""):
        self.text, self.asked = text, []

    def fetch(self, start):
        self.asked.append(start)
        return self.text[start:], len(self.text)


def test_log_starts_at_the_end_then_reads_only_new_lines():
    p = Printer(LINE % b"0.29" + OTHER)
    reader = ai.Log("printer", p.fetch)
    assert reader.read() == []                     # an old suspicion from an earlier print
    p.text += OTHER + LINE % b"0.44"
    assert reader.read() == [0.44]
    assert reader.read() == []
    assert p.asked[-1] == len(p.text)


def test_log_waits_for_a_line_to_finish():
    p = Printer(OTHER)
    reader = ai.Log("printer", p.fetch)
    reader.read()
    line = LINE % b"0.57"
    p.text += line[:60]
    assert reader.read() == []
    p.text += line[60:]
    assert reader.read() == [0.57]


def test_log_starts_again_when_the_printer_starts_a_new_file():
    p = Printer(OTHER * 50)
    reader = ai.Log("printer", p.fetch)
    reader.read()
    p.text = LINE % b"0.61"
    assert reader.read() == [0.61]
