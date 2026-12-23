"""Access to the Vestel EVC04 (E.ON vBox) over Modbus TCP."""
from dataclasses import dataclass

from .modbus import HOLDING, INPUT, Client, ModbusError, uint

UNIT = 255
REG_FAILSAFE_CURRENT = 2000
REG_CHARGING_CURRENT = 5004
REG_ALIVE = 6000

STATES = ("Available", "Preparing", "Charging", "Paused by wallbox",
          "Paused by car", "Finishing", "Reserved", "Unavailable", "Faulted")


@dataclass(frozen=True)
class WallboxData:
    state: str
    connected: bool
    currents: tuple     # A per phase
    power: float        # W
    session_wh: int
    max_current: int    # A, limit of the wallbox itself
    setpoint: int       # A, register 5004


class Wallbox:
    def __init__(self, host, port=502):
        self.host, self.port = host, port
        self.client = None
        self.failsafe_checked = False

    def close(self):
        if self.client:
            self.client.close()
        self.client = None
        self.failsafe_checked = False

    def _guard(self, action):
        try:
            if self.client is None:
                self.client = Client(self.host, self.port, UNIT)
            return action()
        except (OSError, ModbusError):
            self.close()
            raise

    def read(self):
        reused = self.client is not None
        try:
            return self._guard(self._read)
        except ConnectionError:
            # Without alive signal (dry run) the wallbox drops the connection
            # every 20 s. Reading again on a new connection is harmless.
            if not reused:
                raise
            return self._guard(self._read)

    def _read(self):
        def value(address, count=1, function=INPUT):
            return uint(self.client.read(address, count, function))

        state = value(1000)
        return WallboxData(
            state=STATES[state] if state < len(STATES) else str(state),
            connected=value(1004) >= 2,
            currents=tuple(value(reg) / 1000 for reg in (1008, 1010, 1012)),
            power=float(value(1020, 2)),
            session_wh=value(1502, 2),
            max_current=value(1104),
            setpoint=value(REG_CHARGING_CURRENT, function=HOLDING),
        )

    def apply(self, current, failsafe):
        """Write setpoint and alive signal. Return True if the setpoint changed."""
        if not (current == 0 or 6 <= current <= 32) or not 0 <= failsafe <= 32:
            raise ValueError(f"invalid current {current} or failsafe {failsafe}")
        return self._guard(lambda: self._apply(current, failsafe))

    def _apply(self, current, failsafe):
        if not self.failsafe_checked:
            if self.client.read(REG_FAILSAFE_CURRENT, 1)[0] != failsafe:
                self.client.write(REG_FAILSAFE_CURRENT, failsafe)
            self.failsafe_checked = True
        changed = self.client.read(REG_CHARGING_CURRENT, 1)[0] != current
        if changed:
            self.client.write(REG_CHARGING_CURRENT, current)
        self.client.write(REG_ALIVE, 1)
        return changed
