"""Control loop: read devices, decide, write to the wallbox."""
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections import deque

from .controller import MODES, Controller
from .fronius import Fronius
from .modbus import ModbusError
from .sessions import SessionLog
from .wallbox import Wallbox

log = logging.getLogger("evc04")


class RecentLog(logging.Handler):
    """Keep the latest log lines for the web page."""

    def __init__(self, size=200):
        super().__init__()
        self.lines = deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    def emit(self, record):
        self.lines.append(self.format(record))


class State:
    """Mode and session secret, kept across restarts."""

    def __init__(self, path):
        self.path = path
        self.mode, self.secret = "off", secrets.token_hex(32)
        try:
            with open(path, encoding="utf-8") as file:
                data = json.load(file)
            if data["mode"] in MODES and len(data["secret"]) == 64:
                self.mode, self.secret = data["mode"], data["secret"]
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError):
            log.warning("State file is unusable, starting in mode off")
        self.save()

    def save(self):
        temporary = f"{self.path}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"mode": self.mode, "secret": self.secret}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.path)


class Service:
    def __init__(self, config, state, fronius=None, wallbox=None, sessions=None):
        self.config, self.state = config, state
        self.fronius = fronius or Fronius(config.fronius_host, config.fronius_port,
                                          config.meter_unit)
        self.wallbox = wallbox or Wallbox(config.wallbox_host, config.wallbox_port)
        self.sessions = sessions or SessionLog(
            os.path.join(os.path.dirname(state.path), "sessions.db"))
        self.controller = Controller(config.control, config.test_surplus_w)
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = False
        self.failed = {}
        self.last_site = None  # time of the latest valid site data
        self.started = None
        self.last_logged = None
        self.status = {"mode": state.mode, "dry_run": config.dry_run, "reason": "Starting"}

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError("unknown mode")
        with self.lock:
            self.state.mode = mode
            self.state.save()
            self.status = {**self.status, "mode": mode}
        log.info("Mode set to %s", mode)
        self.wake.set()

    def get_status(self):
        with self.lock:
            return self.status

    def _try(self, name, action):
        """Run a device action. Log only when its result changes."""
        try:
            result = action()
        except (OSError, ModbusError, sqlite3.Error) as err:
            if name not in self.failed:
                log.warning("%s not available: %s", name, err)
            self.failed[name] = str(err)
            return None
        if self.failed.pop(name, None) is not None:
            log.info("%s available again", name)
        return result

    def cycle(self, now):
        with self.lock:
            mode = self.state.mode
        if self.started is None:
            self.started = now
        ctl = self.controller
        # Wallbox first: the meter value must not be older than its current.
        box = self._try("Wallbox", self.wallbox.read)
        site = self._try("Fronius", self.fronius.read)
        if site:
            self.last_site = now
        age = now - (self.last_site if self.last_site is not None else self.started)

        if site and box:
            ctl.step(now, mode, site, box)
        elif age > self.config.stale_after_s:
            ctl.no_data(now)
        elif mode == "off":
            ctl.current, ctl.reason = 0, "Off"
        # Otherwise keep the latest decision for a few seconds.

        if box and not self.config.dry_run:
            self._try("Wallbox control", lambda: self.wallbox.apply(
                ctl.current, self.config.failsafe_current_a))
        if box:
            self._try("Session log", lambda: self.sessions.update(
                time.time(), box.connected, box.power, box.session_wh))
        self._log_decision()
        self._publish(mode, site, box)

    def _log_decision(self):
        ctl = self.controller
        reason = "Starting soon" if ctl.reason.startswith("Starting in") else ctl.reason
        if (ctl.current, reason) != self.last_logged:
            self.last_logged = (ctl.current, reason)
            log.info("%s%d A: %s (grid limit %s A, surplus %s W)",
                     "[dry run] " if self.config.dry_run else "", ctl.current, reason,
                     ctl.limit, None if ctl.surplus is None else round(ctl.surplus))

    def _publish(self, mode, site, box):
        ctl = self.controller
        status = {
            "dry_run": self.config.dry_run,
            "test_surplus_w": self.config.test_surplus_w,
            "time": time.time(),
            "target_a": ctl.current,
            "reason": ctl.reason,
            "limit_a": ctl.limit,
            "surplus_w": ctl.surplus,
            "max_grid_a": self.config.control.max_grid_current_a,
            "errors": [f"{name}: {err}" for name, err in self.failed.items()],
            "site": site and {
                "currents": site.grid_currents, "power": site.grid_power,
                "battery_power": site.battery_power, "pv_power": site.pv_power,
                "soc": site.soc,
            },
            "wallbox": box and {
                "state": box.state, "connected": box.connected, "power": box.power,
                "currents": box.currents, "session_wh": box.session_wh,
                "setpoint": box.setpoint,
            },
        }
        with self.lock:
            # The mode may have changed since this cycle started.
            self.status = {**status, "mode": self.state.mode}

    def stop(self, *_):
        self.stopping = True
        self.wake.set()

    def run(self):
        log.info("Started, mode %s%s", self.state.mode,
                 ", dry run: nothing is written to the wallbox"
                 if self.config.dry_run else "")
        if self.config.test_surplus_w is not None:
            log.warning("TEST: PV mode uses a simulated surplus of %s W",
                        self.config.test_surplus_w)
        while not self.stopping:
            begin = time.monotonic()
            self.wake.clear()
            self.cycle(begin)
            if not self.stopping:
                self.wake.wait(max(0.2, self.config.interval_s - (time.monotonic() - begin)))
        self._try("Session log", self.sessions.flush)
        self.wallbox.close()
        self.fronius.close()
        log.info("Stopped")
