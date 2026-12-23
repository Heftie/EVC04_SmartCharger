"""Store charging sessions (period and energy) in a small SQLite database."""
import csv
import io
import sqlite3
import threading
import time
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
        db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, "
                   "name TEXT NOT NULL UNIQUE COLLATE NOCASE, "
                   "is_default INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1)")
        if "user_id" not in [row[1] for row in db.execute("PRAGMA table_info(sessions)")]:
            db.execute("ALTER TABLE sessions ADD COLUMN user_id INTEGER REFERENCES users(id)")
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
                    "INSERT INTO sessions (start, end, wh, base, open, user_id) VALUES "
                    "(?, ?, ?, ?, ?, (SELECT id FROM users WHERE is_default = 1))",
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

    def list(self, limit=5000, begin=0, end=1e11, user="all"):
        """Return sessions that start in the period, newest first.

        `user` is "all", None for sessions without user, or a user id.
        """
        where, values = "start >= ? AND start < ?", [begin, end]
        if user != "all":
            where += " AND user_id IS ?"
            values.append(user)
        with self.lock, closing(self._connect()) as db:
            rows = db.execute("SELECT id, start, end, wh, open, user_id FROM sessions "
                              f"WHERE {where} ORDER BY id DESC LIMIT ?",
                              (*values, limit)).fetchall()
            result = []
            for number, start, end, wh, is_open, user in rows:
                if self.session and number == self.session["id"]:
                    end, wh = self.session["end"], self.session["wh"]
                result.append({"id": number, "start": start, "end": end, "wh": wh,
                               "open": bool(is_open), "user": user})
            return result

    def csv(self, german, **selection):
        """Return the selected sessions, oldest first, ready for a spreadsheet."""
        names = {user["id"]: user["name"] for user in self.users()}
        head, states, date, separator = (
            (("Nutzer", "Beginn", "Ende", "Dauer (min)", "Energie (kWh)", "Status"),
             ("beendet", "läuft"), "%d.%m.%Y %H:%M", ";") if german else
            (("User", "Start", "End", "Duration (min)", "Energy (kWh)", "Status"),
             ("finished", "current"), "%Y-%m-%d %H:%M", ","))
        file = io.StringIO()
        writer = csv.writer(file, delimiter=separator)
        writer.writerow(head)
        for s in reversed(self.list(limit=-1, **selection)):
            name = names.get(s["user"], "")
            if name[:1] in ("=", "+", "-", "@"):
                name = "'" + name  # spreadsheets would run it as a formula
            energy = f"{s['wh'] / 1000:.3f}"
            writer.writerow((name, *(time.strftime(date, time.localtime(s[key]))
                                     for key in ("start", "end")),
                             round((s["end"] - s["start"]) / 60),
                             energy.replace(".", ",") if german else energy,
                             states[s["open"]]))
        return "\ufeff" + file.getvalue()  # the mark makes Excel read UTF-8

    def users(self):
        """Return all users. Removed users stay for their old sessions."""
        with self.lock, closing(self._connect()) as db:
            rows = db.execute("SELECT id, name, is_default, active FROM users "
                              "ORDER BY name COLLATE NOCASE").fetchall()
        return [{"id": number, "name": name, "default": bool(default), "active": bool(active)}
                for number, name, default, active in rows]

    def add_user(self, name):
        """Add a user, or bring back a removed one. The first becomes default."""
        name = " ".join(name.split())
        if not 1 <= len(name) <= 40 or not name.isprintable():
            raise ValueError("invalid name")
        with self.lock, closing(self._connect()) as db, db:
            row = db.execute("SELECT id, active FROM users WHERE name = ?", (name,)).fetchone()
            if row and row[1]:
                raise ValueError("name already exists")
            if row:
                db.execute("UPDATE users SET active = 1, name = ? WHERE id = ?", (name, row[0]))
            else:
                db.execute("INSERT INTO users (name) VALUES (?)", (name,))
            db.execute("UPDATE users SET is_default = 1 WHERE name = ? AND NOT EXISTS "
                       "(SELECT 1 FROM users WHERE is_default = 1)", (name,))

    @staticmethod
    def _check_user(db, user):
        if not db.execute("SELECT 1 FROM users WHERE id = ? AND active = 1", (user,)).fetchone():
            raise ValueError("unknown user")

    def remove_user(self, user):
        with self.lock, closing(self._connect()) as db, db:
            self._check_user(db, user)
            db.execute("UPDATE users SET active = 0, is_default = 0 WHERE id = ?", (user,))

    def set_default_user(self, user):
        """Select the user of new sessions, None for no user."""
        with self.lock, closing(self._connect()) as db, db:
            if user is not None:
                self._check_user(db, user)
            db.execute("UPDATE users SET is_default = (id IS ?)", (user,))

    def assign(self, session, user):
        """Assign a session to a user, None for no user."""
        with self.lock, closing(self._connect()) as db, db:
            if user is not None:
                self._check_user(db, user)
            if not db.execute("UPDATE sessions SET user_id = ? WHERE id = ?",
                              (user, session)).rowcount:
                raise ValueError("unknown session")

    def flush(self):
        """Save the open session before the service stops."""
        with self.lock:
            if self.session:
                self._save(self.session["end"])
