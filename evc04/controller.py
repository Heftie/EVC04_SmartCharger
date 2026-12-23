"""Charging decisions. Pure logic: no I/O, the caller passes the time."""
import math
from collections import deque
from dataclasses import dataclass

MODES = ("off", "pv", "now")
MIN_CURRENT = 6  # A, lowest charging current allowed by IEC 61851
NEVER = -math.inf


@dataclass(frozen=True)
class Settings:
    max_grid_current_a: float = 35.0
    margin_a: float = 1.0
    max_charge_current_a: int = 16
    soc_start: float = 99.0
    soc_stop: float = 97.0
    start_delay_s: float = 180.0
    stop_delay_s: float = 300.0
    min_run_s: float = 600.0
    min_pause_s: float = 180.0
    increase_delay_s: float = 15.0
    overload_delay_s: float = 5.0
    smoothing_s: float = 20.0

    def __post_init__(self):
        if not 0 < self.max_grid_current_a <= 63:
            raise ValueError("max_grid_current_a must be above 0 and at most 63")
        if not 0 <= self.margin_a < self.max_grid_current_a:
            raise ValueError("margin_a must be 0 or more and below max_grid_current_a")
        if not MIN_CURRENT <= self.max_charge_current_a <= 32:
            raise ValueError("max_charge_current_a must be 6 to 32")
        if not 0 <= self.soc_stop <= self.soc_start <= 100:
            raise ValueError("need 0 <= soc_stop <= soc_start <= 100")
        for name in ("start_delay_s", "stop_delay_s", "min_run_s", "min_pause_s",
                     "increase_delay_s", "overload_delay_s", "smoothing_s"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must not be negative")


def grid_limit(settings, grid_currents, wallbox_currents):
    """Highest charging current that keeps every phase below the grid limit.

    The wiring order between meter and wallbox is unknown, so the smallest
    wallbox current is used. This is exact for a three-phase car and on the
    safe side for any other.
    """
    own = min(wallbox_currents)
    allowed = settings.max_grid_current_a - settings.margin_a
    return math.floor(allowed - max(grid_currents) + own)


class Controller:
    def __init__(self, settings, test_surplus_w=None):
        self.cfg = settings
        # Simulated surplus with a full battery. The grid limit stays real.
        self.test_surplus_w = test_surplus_w
        self.mode = "off"
        self.current = 0
        self.reason = "Starting"
        self.battery_ready = False
        self.surplus = None    # smoothed W
        self.limit = None      # A
        self._last_time = None
        self._dip = None       # unconfirmed lower limit in A
        self._reset(0)

    def _reset(self, current):
        self.current = current
        self._started = self._paused = NEVER
        self._want_since = self._low_since = self._overload_since = None
        self._history = deque()

    def _pause(self, now, reason):
        if self.current:
            self._paused = now
        self.current = 0
        self._want_since = self._low_since = self._overload_since = None
        self._history.clear()
        self.reason = reason
        return 0

    def _observe(self, now, site, box):
        self.limit = self._confirmed_limit(site, box)
        # Battery discharge is not surplus: without this term the house battery
        # would feed the car while the meter shows zero.
        surplus = box.power - site.grid_power - max(site.battery_power, 0.0)
        if self.surplus is None or self.cfg.smoothing_s == 0:
            self.surplus = surplus
        else:
            weight = 1 - math.exp(-(now - self._last_time) / self.cfg.smoothing_s)
            self.surplus += weight * (surplus - self.surplus)
        self._last_time = now
        if site.battery_full or site.soc >= self.cfg.soc_start:
            self.battery_ready = True
        elif site.soc < self.cfg.soc_stop:
            self.battery_ready = False
        if self.test_surplus_w is not None:
            self.surplus, self.battery_ready = float(self.test_surplus_w), True

    def _confirmed_limit(self, site, box):
        """Ignore a lower limit for one cycle while the grid current is fine.

        When the car ramps up, the meter can show the new current before the
        wallbox does. The difference then looks like additional house load. A
        real overload shows up in the meter and is handled at once.
        """
        limit = grid_limit(self.cfg, site.grid_currents, box.currents)
        allowed = self.cfg.max_grid_current_a - self.cfg.margin_a
        if limit >= self.current or max(site.grid_currents) > allowed:
            self._dip = None
            return limit
        if self._dip is None:
            self._dip = limit
            return self.current
        limit, self._dip = max(limit, self._dip), limit
        return limit

    def no_data(self, now):
        """Site data is too old: the grid limit cannot be guaranteed."""
        self.surplus = self.limit = self._dip = None
        return self._pause(now, "Paused: no current data from Fronius")

    def step(self, now, mode, site, box):
        """Return the charging current in A, 0 means paused."""
        self._observe(now, site, box)
        maximum = min(self.cfg.max_charge_current_a, box.max_current)
        volts = sum(site.grid_voltages)
        enough = self.battery_ready and self.surplus >= MIN_CURRENT * volts

        if mode != self.mode:
            self.mode = mode
            # A mode change is a user request, so earlier timers do not apply.
            self._reset(0 if mode == "pv" and not enough else self.current)
        if mode == "off":
            return self._pause(now, "Off")
        if maximum < MIN_CURRENT:
            return self._pause(now, "Paused: wallbox allows less than 6 A")

        if mode == "pv":
            target = min(max(math.floor(self.surplus / volts), MIN_CURRENT), maximum)
        else:
            target = maximum
        if self.current:
            return self._run(now, target, enough)
        return self._wait(now, target, enough)

    def _wait(self, now, target, enough):
        if self.limit < MIN_CURRENT:
            self._want_since = None
            self.reason = "Paused: house load leaves less than 6 A"
            return 0
        if self.mode == "pv" and not enough:
            self._want_since = None
            self.reason = ("Waiting for PV surplus" if self.battery_ready
                           else "Waiting for full house battery")
            return 0
        if self._want_since is None:
            self._want_since = now
        delay = self.cfg.start_delay_s if self.mode == "pv" else 0
        ready_at = max(self._want_since + delay, self._paused + self.cfg.min_pause_s)
        if now < ready_at:
            self.reason = f"Starting in {math.ceil(ready_at - now)} s"
            return 0
        self._started = now
        self.current = min(target, self.limit)
        self._describe(target)
        return self.current

    def _run(self, now, target, enough):
        if self.limit < MIN_CURRENT:
            if self._overload_since is None:
                self._overload_since = now
            # At a small overload go to 6 A first: the meter lags by a second.
            if self.limit <= 0 or now - self._overload_since >= self.cfg.overload_delay_s:
                return self._pause(now, "Paused: house load leaves less than 6 A")
        else:
            self._overload_since = None

        if self.mode == "pv" and not enough:
            if self._low_since is None:
                self._low_since = now
            if (now - self._low_since >= self.cfg.stop_delay_s
                    and now - self._started >= self.cfg.min_run_s):
                return self._pause(now, "Paused: not enough PV surplus")
        else:
            self._low_since = None

        allowed = max(min(target, self.limit), MIN_CURRENT)
        self._history.append((now, allowed))
        if allowed < self.current:
            self.current = allowed
        elif now - self._history[0][0] >= self.cfg.increase_delay_s:
            # Raise only to a value that was allowed during the whole window.
            self.current = max(self.current, min(a for _, a in self._history))
        while self._history and now - self._history[0][0] >= self.cfg.increase_delay_s:
            self._history.popleft()
        self._describe(target)
        return self.current

    def _describe(self, target):
        if self.limit < target:
            self.reason = "Charging, limited by grid current"
        elif self.mode == "pv" and self._low_since is not None:
            self.reason = "Charging at minimum, surplus is low"
        else:
            self.reason = "Charging with PV surplus" if self.mode == "pv" else "Charging"
