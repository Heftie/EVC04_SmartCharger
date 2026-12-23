import unittest

from evc04.controller import Controller, Settings, grid_limit
from evc04.fronius import SiteData
from evc04.wallbox import WallboxData

VOLTS = (230.0, 230.0, 230.0)


class House:
    """Simulated house: the car draws exactly the commanded current."""

    def __init__(self, mode="now", **settings):
        self.ctl = Controller(Settings(**settings))
        self.mode, self.now, self.amps = mode, 1000.0, 0
        self.load = [2.0, 2.0, 2.0]   # A per phase, without wallbox
        self.pv, self.soc, self.full = 0.0, 50.0, False
        self.battery_covers = False   # battery discharges to keep grid at zero

    def site(self):
        car = self.amps * 690
        grid = sum(self.load) * 230 + car - self.pv
        battery = 0.0
        if self.battery_covers and grid > 0:
            battery, grid = grid, 0.0
        per_phase = (self.pv + battery) / 690
        currents = tuple(amps + self.amps - per_phase for amps in self.load)
        return SiteData(currents, VOLTS, grid, battery, self.pv, self.soc, self.full)

    def run(self, seconds, step=2.0):
        trace = []
        for _ in range(int(seconds / step)):
            box = WallboxData("Charging", True, (float(self.amps),) * 3,
                              self.amps * 690.0, 0, 16, self.amps)
            self.amps = self.ctl.step(self.now, self.mode, self.site(), box)
            self.now += step
            trace.append(self.amps)
        return trace


class GridLimit(unittest.TestCase):
    def test_measured_house(self):
        self.assertEqual(grid_limit(Settings(), (20.196, 1.601, 0.808), (0.054, 0.018, 0.018)), 13)

    def test_uses_smallest_wallbox_current(self):
        self.assertEqual(grid_limit(Settings(), (30.0, 10.0, 10.0), (16.0, 0.0, 0.0)), 4)


class ChargeNow(unittest.TestCase):
    def test_full_current_with_low_load(self):
        self.assertEqual(House().run(2), [16])

    def test_reduces_at_once_and_raises_slowly(self):
        house = House()
        house.run(60)
        house.load[0] = 24.0
        self.assertEqual(house.run(2), [10])
        house.load[0] = 2.0
        trace = house.run(40)
        self.assertEqual(trace[:7], [10] * 7)
        self.assertEqual(trace[-1], 16)

    def test_never_exceeds_limit_after_reaction(self):
        house = House()
        for load in (5, 20, 27, 12, 28, 19, 33, 8):
            house.load[1] = float(load)
            house.run(8)  # overload delay plus reaction
            for _ in range(30):
                house.run(2)
                self.assertLessEqual(house.load[1] + house.amps, 35 if house.amps else 99)

    def test_overload_goes_to_minimum_then_pauses(self):
        house = House()
        house.run(20)
        house.load[2] = 31.0
        self.assertEqual(house.run(8), [6, 6, 6, 0])

    def test_large_overload_pauses_at_once(self):
        house = House()
        house.run(20)
        house.load[2] = 40.0
        self.assertEqual(house.run(2), [0])

    def test_resumes_after_minimum_pause(self):
        house = House()
        house.run(20)
        house.load[2] = 40.0
        house.run(2)
        house.load[2] = 2.0
        self.assertEqual(set(house.run(176)), {0})
        self.assertGreater(house.run(10)[-1], 0)

    def lagging(self, house, box_amps, meter_amps):
        """One cycle in which wallbox and meter disagree about the car."""
        box = WallboxData("Charging", True, (float(box_amps),) * 3, box_amps * 690.0, 0, 16, 0)
        house.amps = meter_amps
        house.ctl.step(house.now, "now", house.site(), box)
        house.now += 2
        house.amps = house.ctl.current
        return house.amps

    def test_lagging_wallbox_value_does_not_pause(self):
        house = House()
        house.load[0] = 26.0
        self.assertEqual(house.run(2), [8])
        self.assertEqual(self.lagging(house, 0, 8), 8)
        self.assertEqual(set(house.run(20)), {8})

    def test_lower_limit_is_applied_when_confirmed(self):
        house = House()
        house.load[0] = 20.0
        house.run(2)
        self.assertEqual(self.lagging(house, 4, 10), 14)
        self.assertEqual(self.lagging(house, 4, 10), 8)

    def test_overload_is_not_delayed_by_confirmation(self):
        house = House()
        house.load[0] = 20.0
        house.run(20)
        house.load[0] = 25.0
        self.assertEqual(house.run(2), [9])

    def test_lost_data_pauses(self):
        house = House()
        house.run(20)
        self.assertEqual(house.ctl.no_data(house.now), 0)
        self.assertEqual(house.ctl.current, 0)


class PvMode(unittest.TestCase):
    def sunny(self):
        house = House("pv")
        house.soc, house.pv = 100.0, 9000.0
        return house

    def test_waits_for_battery(self):
        house = self.sunny()
        house.soc = 98.0
        self.assertEqual(set(house.run(1000)), {0})
        house.full = True
        self.assertGreater(house.run(300)[-1], 0)

    def test_starts_after_delay_and_does_not_import(self):
        house = self.sunny()
        self.assertEqual(set(house.run(180)), {0})
        house.run(300)
        # 9000 W - 1380 W house = 7620 W = 11.04 A
        self.assertEqual(house.amps, 11)
        self.assertLessEqual(house.site().grid_power, 0)

    def test_too_little_surplus(self):
        house = self.sunny()
        house.pv = 5000.0
        self.assertEqual(set(house.run(1000)), {0})

    def test_battery_discharge_is_not_surplus(self):
        house = self.sunny()
        house.battery_covers = True
        house.run(900)
        self.assertEqual(house.amps, 11)
        house.pv = 2000.0
        self.assertEqual(house.run(120)[-1], 6)
        self.assertEqual(house.run(300)[-1], 0)

    def test_short_cloud_does_not_stop(self):
        house = self.sunny()
        house.run(900)
        house.pv = 1000.0
        self.assertNotIn(0, house.run(200))
        house.pv = 9000.0
        self.assertNotIn(0, house.run(900))
        self.assertEqual(house.amps, 11)

    def test_minimum_run_time(self):
        house = self.sunny()
        house.run(200)
        house.pv = 0.0
        self.assertNotIn(0, house.run(500))
        self.assertEqual(house.run(120)[-1], 0)

    def test_stops_when_battery_drops(self):
        house = self.sunny()
        house.run(900)
        house.soc = 96.0
        self.assertEqual(house.run(320)[-1], 0)

    def test_grid_limit_applies(self):
        house = self.sunny()
        house.pv, house.load = 17000.0, [52.0, 0.0, 0.0]
        house.run(600)
        # The surplus of 5040 W would allow 7 A, phase L1 only 6 A.
        self.assertEqual(house.amps, 6)
        self.assertLessEqual(max(house.site().grid_currents), 34)


class SimulatedSurplus(unittest.TestCase):
    def test_starts_without_sun_but_keeps_grid_limit(self):
        house = House("pv")
        house.ctl.test_surplus_w = 7000
        house.run(300)
        self.assertEqual(house.amps, 10)
        house.load[0] = 26.0
        self.assertEqual(house.run(2), [8])


class ModeChange(unittest.TestCase):
    def test_off_stops_at_once(self):
        house = House()
        house.run(20)
        house.mode = "off"
        self.assertEqual(house.run(2), [0])
        house.mode = "now"
        self.assertEqual(house.run(2), [16])

    def test_now_to_pv_without_sun_stops_at_once(self):
        house = House()
        house.run(20)
        house.mode = "pv"
        self.assertEqual(house.run(2), [0])

    def test_now_to_pv_with_sun_continues(self):
        house = House()
        house.soc, house.pv = 100.0, 9000.0
        house.run(200)
        house.mode = "pv"
        self.assertNotIn(0, house.run(300))
        self.assertEqual(house.amps, 11)


if __name__ == "__main__":
    unittest.main()
