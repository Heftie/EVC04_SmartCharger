import os
import tempfile
import unittest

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
        self.assertEqual(session, {"start": start + 10, "end": end, "wh": 10800, "open": True})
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


if __name__ == "__main__":
    unittest.main()
