import os
import sqlite3
import tempfile
import unittest
from contextlib import closing

from evc04.sessions import SessionLog


class Sessions(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "sessions.db")
        self.log = SessionLog(self.path)
        self.now, self.counter = 1_800_000_000.0, 39955

    def run_for(self, seconds, power, connected=True):
        for _ in range(seconds // 10):
            self.now += 10
            self.counter += power // 360
            self.log.update(self.now, connected, power, self.counter)

    def energies(self):
        return [s["wh"] for s in self.log.list()]

    def test_energy_and_period(self):
        self.run_for(100, 0)
        start = self.now
        self.run_for(3600, 10800)
        end = self.now
        self.run_for(100, 0)
        session, = self.log.list()
        self.assertEqual(session, {"id": 1, "start": start + 10, "end": end, "wh": 10800,
                                   "open": True, "user": None})
        self.run_for(10, 0, connected=False)
        self.assertFalse(self.log.list()[0]["open"])

    def test_short_pause_continues_long_pause_splits(self):
        self.run_for(600, 7200)
        self.run_for(1800, 0)
        self.run_for(600, 7200)
        self.assertEqual(len(self.energies()), 1)
        self.run_for(4000, 0)
        self.run_for(600, 7200)
        self.assertEqual(self.energies(), [1200, 2380])

    def test_restart_keeps_session_and_energy(self):
        self.run_for(600, 7200)
        self.log.flush()
        self.now += 300
        self.counter += 600
        self.log = SessionLog(self.path)
        self.run_for(600, 7200)
        self.assertEqual(self.energies(), [1180 + 600 + 1200])

    def test_crash_loses_no_energy(self):
        self.run_for(600, 7200)
        self.log = SessionLog(self.path)
        self.run_for(10, 7200)
        self.assertEqual(self.energies(), [1200])

    def test_new_plug_in_resets_counter(self):
        self.run_for(600, 7200)
        self.counter = 0
        self.run_for(600, 7200)
        self.assertEqual(self.energies(), [1180, 1180])

    def test_standby_and_empty_sessions_are_not_listed(self):
        self.run_for(1000, 5)
        self.run_for(10, 600)
        self.log.session["wh"] = 0
        self.log.session["base"] = self.counter
        self.run_for(10, 0, connected=False)
        self.assertEqual(self.energies(), [])


    def test_users(self):
        self.log.add_user("  Anna ")
        self.log.add_user("Ben")
        with self.assertRaisesRegex(ValueError, "exists"):
            self.log.add_user("anna")
        for name in ("", "  ", "x" * 41, "a\0b"):
            with self.assertRaises(ValueError):
                self.log.add_user(name)
        anna, ben = self.log.users()
        self.assertEqual((anna["name"], anna["default"], ben["default"]), ("Anna", True, False))
        self.run_for(600, 7200)
        self.assertEqual(self.log.list()[0]["user"], anna["id"])
        self.log.assign(1, ben["id"])
        self.run_for(600, 7200)  # later saves keep the assignment
        self.assertEqual(self.log.list()[0]["user"], ben["id"])
        self.log.remove_user(ben["id"])
        self.assertEqual(self.log.list()[0]["user"], ben["id"])
        for action in (lambda: self.log.assign(1, ben["id"]), lambda: self.log.assign(9, None),
                       lambda: self.log.set_default_user(ben["id"])):
            with self.assertRaises(ValueError):
                action()
        self.log.add_user("Ben")
        self.log.set_default_user(ben["id"])
        self.assertEqual([u["default"] for u in self.log.users()], [False, True])
        self.log.set_default_user(None)
        self.assertEqual([u["default"] for u in self.log.users()], [False, False])

    def test_csv(self):
        self.log.add_user("=Anna")
        self.log.add_user("Ben")
        self.run_for(600, 7200)
        first = self.now
        self.run_for(10, 0, connected=False)
        self.log.set_default_user(2)
        self.run_for(1200, 7200)
        rows = self.log.csv(True).splitlines()
        self.assertEqual(rows[0], "\ufeffNutzer;Beginn;Ende;Dauer (min);Energie (kWh);Status")
        self.assertRegex(rows[1], r"^'=Anna;\d\d\.\d\d\.\d{4} \d\d:\d\d;.*;10;1,180;beendet$")
        self.assertRegex(rows[2], r"^Ben;.*;20;2,400;läuft$")
        self.assertRegex(self.log.csv(False).splitlines()[1], r",10,1\.180,finished$")
        self.assertEqual(len(self.log.csv(True, user=2).splitlines()), 2)
        self.assertEqual(len(self.log.csv(True, user=None).splitlines()), 1)
        self.assertEqual(len(self.log.csv(True, begin=first).splitlines()), 2)
        self.assertEqual(len(self.log.csv(True, end=first).splitlines()), 2)

    def test_old_database_is_extended(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, start REAL NOT NULL, "
                       "end REAL NOT NULL, wh INTEGER NOT NULL, base INTEGER NOT NULL, "
                       "open INTEGER NOT NULL)")
            db.execute("INSERT INTO sessions VALUES (1, 10, 20, 1361, 0, 0)")
        self.log.add_user("Anna")
        self.log.assign(1, 1)
        self.assertEqual(self.log.list(), [{"id": 1, "start": 10, "end": 20, "wh": 1361,
                                            "open": False, "user": 1}])


if __name__ == "__main__":
    unittest.main()
