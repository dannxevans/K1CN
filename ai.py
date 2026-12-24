"""Creality AI on the K1C: what its codes mean, and early warnings from its own log.

The printer's camera AI looks at the print about every 40 seconds. Only when it is fairly sure a print has failed
does it pause and put a code in the status (`err`, see CODES). Its earlier suspicions go nowhere but its own log,
solusp.log, which Moonraker serves on port 7125. `Log` reads just the lines added since the last read (the printer
honours a Range request from a byte onwards), and `Warnings` turns the AI's scores into at most two alerts a print.

On 17 December 2026 a failed print showed why: the AI first suspected it at 05:25 (44 %), climbed to 84 % and
paused it at 05:45 with code 101. In the three days before, the successful prints had one stray suspicion each,
at 26 to 36 %.
"""
import logging
import re
import time
import urllib.error
import urllib.request

log = logging.getLogger("k1c-notify")

# Code: (what the printer does, a short line, the sentence for an alert). From Creality's K1 error code table.
PAUSE, WARN, INFO = "pause", "warn", "info"
CODES = {
    101: (PAUSE, "possible failed print", "Creality AI saw what looks like spaghetti and paused the print."),
    103: (PAUSE, "first layer problem", "The LiDAR scan found a problem with the first layer and paused the print."),
    104: (PAUSE, "something on the bed", "The camera saw something on the bed and paused the print."),
    500: (WARN, "possible failed print", "Creality AI saw what looks like spaghetti. The print is carrying on."),
    503: (WARN, "first layer problem", "The LiDAR scan found a problem with the first layer. The print is carrying on."),
    504: (INFO, "no flow check", "This file doesn't support the LiDAR flow check."),
    505: (INFO, "LiDAR not responding", "The AI LiDAR isn't responding. Check its cable."),
    506: (INFO, "LiDAR calibration failed", "The AI LiDAR couldn't calibrate."),
    507: (INFO, "LiDAR alignment failed", "The AI LiDAR couldn't line itself up."),
}


def kind(code):
    """PAUSE, WARN or INFO for one of Creality AI's codes; None for any other code (a real printer error)."""
    entry = CODES.get(int(code or 0))
    return entry[0] if entry else None


def short(code):
    """"Creality AI: possible failed print", for the Live Activity."""
    entry = CODES.get(int(code or 0))
    return f"Creality AI: {entry[1]}" if entry else None


def sentence(code):
    entry = CODES.get(int(code or 0))
    return entry[2] if entry else None


# ------------------------------------------------------------ the log -----
SCORE = re.compile(rb"target is detected, score = ([0-9.]+)")


def scores(text):
    """The AI's scores (0 to 1) in a stretch of solusp.log, oldest first."""
    found = []
    for m in SCORE.finditer(text):
        try:
            found.append(float(m.group(1)))
        except ValueError:
            pass
    return found


class Log:
    """Reads what the AI has written to its log since the last read.

    The first read only notes where the log ends, so old suspicions from earlier prints never raise an alert.
    When the file gets shorter the printer has started a new one, and it is read from the top."""

    def __init__(self, host, fetch=None):
        self.url = f"http://{host}:7125/server/files/logs/solusp.log"
        self.fetch = fetch or self._fetch
        self.offset = None
        self.rest = b""          # a line the printer was still writing at the last read

    def _fetch(self, start):
        """(bytes from `start`, the file's size). Nothing new comes back as a 416 with the size."""
        req = urllib.request.Request(self.url, headers={"Range": f"bytes={start}-"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read()
                size = _total(r.headers.get("Content-Range")) or start + len(body)
                if r.status == 200:          # the printer ignored the range: it sent all of it
                    body = body[start:] if start <= len(body) else b""
                return body, size
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                return b"", _total(exc.headers.get("Content-Range")) or 0
            raise

    def read(self):
        """The scores written since the last read."""
        if self.offset is None:
            _, size = self.fetch(0)
            self.offset = size
            return []
        body, size = self.fetch(self.offset)
        if size < self.offset:              # a new log file
            self.offset, self.rest = 0, b""
            body, size = self.fetch(0)
        self.offset += len(body)
        text = self.rest + body
        cut = text.rfind(b"\n") + 1
        self.rest = text[cut:][-4096:]
        return scores(text[:cut])


def _total(content_range):
    """9980163 from "bytes 0-0/9980163" or "bytes */9980163"."""
    try:
        return int((content_range or "").rsplit("/", 1)[1])
    except (IndexError, ValueError):
        return None


# ------------------------------------------------------------ alerts -----
class Warnings:
    """Turns the AI's scores during a print into at most two alerts before it would pause.

    Nothing is sent until `times` scores of `warn_at` or more come within `window` seconds (two in ten minutes,
    unless changed on the web page). Lower ones never count, however
    many there are, and neither does a lone high one: good prints have them too. From then on a score of `sure_at`
    or more sends the stronger alert, straight away if it's the one that made up the number."""

    def __init__(self, warn_at=0.60, sure_at=0.65, times=2, window=600):
        self.set(warn_at, sure_at, times, window)
        self.job = None
        self.recent = []         # when scores of `warn_at` or more came, in the last `window`
        self.level = 0           # alerts sent for this print: 0, 1 or 2

    def set(self, warn_at, sure_at, times, window):
        self.warn_at, self.sure_at, self.times, self.window = warn_at, sure_at, times, window

    def check(self, job, found, now=None):
        """Scores for print `job` ("file@start") → None, or (level, score) for an alert to send."""
        now = time.time() if now is None else now
        if job != self.job:
            self.job, self.recent, self.level = job, [], 0
        alert = None
        for score in found:
            if score < self.warn_at:
                continue
            self.recent = [t for t in self.recent if now - t < self.window] + [now]
            level = 2 if score >= self.sure_at else 1
            if level > self.level and (self.level or len(self.recent) >= self.times):
                self.level, alert = level, (level, score)
        return alert
