"""Read-only probe for the wallbox and the Fronius inverter.

It only calls the read function of the Modbus client. Stop the service first:
the wallbox accepts one Modbus connection at a time.

Usage: python3 -m evc04.probe --fronius HOST --wallbox HOST
"""
import argparse

from .modbus import (HOLDING, INPUT, Client, ModbusError, f32, read_block, scaled,
                     sunspec_blocks, text, uint)


def show(name, value, unit=""):
    print(f"  {name:<26} {'n/a' if value is None else value} {unit}".rstrip())


def probe_wallbox(host, port):
    print(f"\n== Wallbox {host}:{port} unit 255 ==")
    fields = [
        ("Brand", 190, 10, INPUT, "str", ""),
        ("Model", 210, 5, INPUT, "str", ""),
        ("Firmware", 230, 50, INPUT, "str", ""),
        ("Chargepoint power", 400, 2, INPUT, "int", "W"),
        ("Number of phases (1=3p)", 404, 1, INPUT, "int", ""),
        ("Phase switch (405)", 405, 1, HOLDING, "int", ""),
        ("Chargepoint state", 1000, 1, INPUT, "int", ""),
        ("Charging state", 1001, 1, INPUT, "int", ""),
        ("Equipment state", 1002, 1, INPUT, "int", ""),
        ("Cable state", 1004, 1, INPUT, "int", ""),
        ("Current L1", 1008, 1, INPUT, "int", "mA"),
        ("Current L2", 1010, 1, INPUT, "int", "mA"),
        ("Current L3", 1012, 1, INPUT, "int", "mA"),
        ("Voltage L1", 1014, 1, INPUT, "int", "V"),
        ("Voltage L2", 1016, 1, INPUT, "int", "V"),
        ("Voltage L3", 1018, 1, INPUT, "int", "V"),
        ("Active power", 1020, 2, INPUT, "int", "W"),
        ("Meter reading", 1036, 2, INPUT, "int", "x 0.1 kWh"),
        ("Session max current", 1100, 1, INPUT, "int", "A"),
        ("EVSE min current", 1102, 1, INPUT, "int", "A"),
        ("EVSE max current", 1104, 1, INPUT, "int", "A"),
        ("Cable max current", 1106, 1, INPUT, "int", "A"),
        ("Failsafe current (2000)", 2000, 1, HOLDING, "int", "A"),
        ("Failsafe timeout (2002)", 2002, 1, HOLDING, "int", "s"),
        ("Charging current (5004)", 5004, 1, HOLDING, "int", "A"),
        ("Alive (6000)", 6000, 1, HOLDING, "int", ""),
    ]
    with Client(host, port, 255) as client:
        for name, address, count, function, kind, unit in fields:
            try:
                regs = client.read(address, count, function)
            except ModbusError as err:
                show(name, f"not readable ({err})")
                continue
            value = text(regs) if kind == "str" else uint(regs)
            show(name, value, unit)


def show_model(model, regs):
    if model == 1:
        show("Manufacturer", text(regs[2:18]))
        show("Device", text(regs[18:34]))
        show("Version", text(regs[42:50]))
    elif model in (101, 102, 103):
        show("AC power", scaled(regs[14], regs[15], True), "W")
    elif model in (111, 112, 113):
        show("AC power", f32(regs, 22), "W")
    elif model in (201, 202, 203):
        for i, phase in enumerate("ABC"):
            show(f"Current {phase}", scaled(regs[3 + i], regs[6], True), "A")
            show(f"Voltage {phase}", scaled(regs[8 + i], regs[15], True), "V")
            show(f"Power {phase}", scaled(regs[19 + i], regs[22], True), "W")
        show("Power total", scaled(regs[18], regs[22], True), "W (+ = import)")
    elif model in (211, 212, 213):
        for i, phase in enumerate("ABC"):
            show(f"Current {phase}", f32(regs, 4 + 2 * i), "A")
            show(f"Voltage {phase}", f32(regs, 12 + 2 * i), "V")
            show(f"Power {phase}", f32(regs, 30 + 2 * i), "W")
        show("Power total", f32(regs, 28), "W (+ = import)")
    elif model == 124:
        states = {1: "OFF", 2: "EMPTY", 3: "DISCHARGING", 4: "CHARGING",
                  5: "FULL", 6: "HOLDING", 7: "TESTING"}
        show("WChaMax", scaled(regs[2], regs[18]), "W")
        show("StorCtl_Mod", regs[5])
        show("Minimum reserve", scaled(regs[7], regs[21]), "%")
        show("State of charge", scaled(regs[8], regs[22]), "%")
        show("Battery status", states.get(regs[11], regs[11]))
    elif model == 160:
        for i in range(regs[8]):
            m = regs[10 + 20 * i:30 + 20 * i]
            if len(m) < 20:
                break
            show(f"Input {m[0]} '{text(m[1:9])}'", scaled(m[11], regs[4]), "W DC")


def probe_fronius(host, port, meter_unit):
    for label, unit in (("inverter", 1), ("smart meter", meter_unit)):
        print(f"\n== Fronius {label} {host}:{port} unit {unit} ==")
        try:
            with Client(host, port, unit) as client:
                for model, address, length in sunspec_blocks(client):
                    regs = read_block(client, address, length + 2)
                    print(f" Model {model} at register {address + 1}, length {length}")
                    show_model(model, regs)
        except (OSError, ModbusError) as err:
            print(f"  FAILED: {err}")


def main():
    parser = argparse.ArgumentParser(description="Read-only Modbus TCP probe")
    parser.add_argument("--fronius", help="inverter host or IP")
    parser.add_argument("--fronius-port", type=int, default=502)
    parser.add_argument("--meter-unit", type=int, default=200)
    parser.add_argument("--wallbox", help="wallbox host or IP")
    parser.add_argument("--wallbox-port", type=int, default=502)
    args = parser.parse_args()
    if not (args.fronius or args.wallbox):
        parser.error("give --fronius and/or --wallbox")
    if args.fronius:
        probe_fronius(args.fronius, args.fronius_port, args.meter_unit)
    if args.wallbox:
        try:
            probe_wallbox(args.wallbox, args.wallbox_port)
        except OSError as err:
            print(f"  FAILED: {err}")


if __name__ == "__main__":
    main()
