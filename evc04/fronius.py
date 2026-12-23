"""Read-only access to a Fronius GEN24/Verto inverter and its smart meter."""
import time
from dataclasses import dataclass

from .modbus import Client, ModbusError, read_block, scaled, sunspec_blocks, text

INVERTER_UNIT = 1
CHARGE_STATUS_FULL = 5


@dataclass(frozen=True)
class SiteData:
    grid_currents: tuple  # A per phase, positive = import
    grid_voltages: tuple  # V per phase
    grid_power: float     # W, positive = import
    battery_power: float  # W, positive = discharging
    pv_power: float       # W DC
    soc: float            # %
    battery_full: bool


def parse_meter(regs):
    """Return (signed currents, voltages, total power) from SunSpec model 203."""
    currents, voltages = [], []
    for i in range(3):
        amps = scaled(regs[3 + i], regs[6], True)
        volts = scaled(regs[8 + i], regs[15], True)
        watts = scaled(regs[19 + i], regs[22], True)
        if amps is None or volts is None or watts is None or volts < 100:
            raise ModbusError("incomplete smart meter data")
        # The sign of the current is not reliable, the sign of the power is.
        currents.append(-abs(amps) if watts < 0 else abs(amps))
        voltages.append(volts)
    power = scaled(regs[18], regs[22], True)
    if power is None:
        raise ModbusError("incomplete smart meter data")
    return tuple(currents), tuple(voltages), power


def parse_dc(regs):
    """Return (pv power, battery power) from SunSpec model 160."""
    pv = battery = 0.0
    found = set()
    for i in range(regs[8]):
        module = regs[10 + 20 * i:30 + 20 * i]
        if len(module) < 20:
            break
        # "Not implemented" occurs while an input is in standby.
        power = scaled(module[11], regs[4]) or 0.0
        name = text(module[1:9])
        if name.startswith("StDisCha"):
            battery += power
            found.add("discharge")
        elif name.startswith("StCha"):
            battery -= power
            found.add("charge")
        elif name.startswith("MPPT"):
            pv += power
    if len(found) != 2:
        raise ModbusError("battery inputs not found in SunSpec model 160")
    return pv, battery


def parse_storage(regs):
    """Return (state of charge, battery full) from SunSpec model 124."""
    soc = scaled(regs[8], regs[22])
    if soc is None:
        raise ModbusError("battery state of charge not available")
    return soc, regs[11] == CHARGE_STATUS_FULL


class Fronius:
    FROZEN_AFTER = 30.0

    def __init__(self, host, port=502, meter_unit=200):
        self.host, self.port, self.meter_unit = host, port, meter_unit
        self.client = None
        self.blocks = {}
        self.last_meter = None
        self.last_change = 0.0

    def close(self):
        if self.client:
            self.client.close()
        self.client = None

    def _connect(self):
        self.client = Client(self.host, self.port, INVERTER_UNIT)
        self.blocks = {}
        for unit, wanted in ((INVERTER_UNIT, (124, 160)), (self.meter_unit, (203,))):
            for model, address, length in sunspec_blocks(self.client, unit):
                if model in wanted:
                    self.blocks[model] = (unit, address, length + 2)
        missing = {124, 160, 203} - set(self.blocks)
        if missing:
            raise ModbusError(f"SunSpec models {sorted(missing)} missing, "
                              "set SunSpec Model Type to 'int + SF'")

    def _block(self, model):
        unit, address, count = self.blocks[model]
        regs = read_block(self.client, address, count, unit)
        if regs[0] != model:
            raise ModbusError(f"SunSpec model {model} moved")
        return regs

    def read(self):
        try:
            if self.client is None:
                self._connect()
            soc, full = parse_storage(self._block(124))
            pv, battery = parse_dc(self._block(160))
            meter_regs = self._block(203)
            currents, voltages, power = parse_meter(meter_regs)
        except (OSError, ModbusError):
            self.close()
            raise
        now = time.monotonic()
        if meter_regs != self.last_meter:
            self.last_meter, self.last_change = meter_regs, now
        elif now - self.last_change > self.FROZEN_AFTER:
            raise ModbusError("smart meter values are frozen")
        return SiteData(currents, voltages, power, battery, pv, soc, full)
