"""Store charging sessions (period and energy) in a small SQLite database."""
import sqlite3
import threading
from contextlib import closing

CHARGING_W = 500      # W, above standby consumption
MAX_PAUSE_S = 3600    # a longer pause starts a new session
SAVE_INTERVAL_S = 60  # limits writes to the SD card


class SessionLog:
    """Derive sessions from the energy counter of the wallbox.

    The counter keeps running while this service is down, so a restart during
    charging loses no energy.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.loaded = False
        self.session = None   # open session: id, start, end, wh, base
        self.counter = None   # latest counter value in Wh
        self.saved = 0.0

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.execute("CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY, "
                   "start REAL NOT NULL, end REAL NOT NULL, wh INTEGER NOT NULL, "
                   "base INTEGER NOT NULL, open INTEGER NOT NULL)")
        return db

    def _load(self):
        with closing(self._connect()) as db:
            row = db.execute("SELECT id, start, end, wh, base FROM sessions "
                             "WHERE open = 1 ORDER BY id DESC").fetchone()
        if row:
            self.session = dict(zip(("id", "start", "end", "wh", "base"), row))
            self.counter = self.session["base"] + self.session["wh"]
        self.loaded = True

    def _save(self, now, still_open=True):
        s = self.session
        with closing(self._connect()) as db, db:
            if not still_open and s["wh"] == 0:
                db.execute("DELETE FROM sessions WHERE id = ?", (s["id"],))
            elif s["id"] is None:
                s["id"] = db.execute(
                    "INSERT INTO sessions (start, end, wh, base, open) VALUES (?, ?, ?, ?, ?)",
                    (s["start"], s["end"], s["wh"], s["base"], still_open)).lastrowid
            else:
                db.execute("UPDATE sessions SET end = ?, wh = ?, open = ? WHERE id = ?",
                           (s["end"], s["wh"], still_open, s["id"]))
        self.saved = now

    def _close(self, now):
        self._save(now, still_open=False)
        self.session = None

    def update(self, now, connected, power, counter):
        """Process one wallbox reading. `now` is wall clock time in seconds."""
        with self.lock:
            if not self.loaded:
                self._load()
            charging = connected and power >= CHARGING_W
            restarted = self.counter is not None and counter < self.counter
            s = self.session
            if s:
                if not restarted and now - s["end"] <= MAX_PAUSE_S:
                    s["wh"] = counter - s["base"]
                    if charging:
                        s["end"] = now
                if restarted or not connected or now - s["end"] > MAX_PAUSE_S:
                    self._close(now)
                elif now - self.saved >= SAVE_INTERVAL_S and charging:
                    self._save(now)
            if charging and self.session is None:
                base = counter if self.counter is None or restarted else self.counter
                self.session = {"id": None, "start": now, "end": now,
                                "wh": counter - base, "base": base}
                self._save(now)
            self.counter = counter

    def list(self, limit=1000):
        """Return the latest sessions, newest first."""
        with self.lock, closing(self._connect()) as db:
            rows = db.execute("SELECT id, start, end, wh, open FROM sessions "
                              "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            result = []
            for number, start, end, wh, is_open in rows:
                if self.session and number == self.session["id"]:
                    end, wh = self.session["end"], self.session["wh"]
                result.append({"start": start, "end": end, "wh": wh, "open": bool(is_open)})
            return result

    def flush(self):
        """Save the open session before the service stops."""
        with self.lock:
            if self.session:
                self._save(self.session["end"])
