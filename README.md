# EVC04 SmartCharger

Controls a Vestel EVC04 wallbox (E.ON Drive vBox) over Modbus TCP, using data
from a Fronius GEN24/Verto inverter and its smart meter.

- **PV:** charges only from surplus, after the house battery is full.
- **Charge now:** charges as fast as the grid limit allows, also from the grid
  and the house battery.
- **Off:** no charging.
- In every mode the charging current is reduced so that no phase imports more
  than 35 A (minus a margin).

Python 3.11 or newer, no other packages. Runs on a Raspberry Pi 3B.

> This software does not replace a circuit breaker. It reacts within seconds
> and depends on the network. The electrical installation must be safe without it.

## Requirements

- Wallbox: Modbus TCP enabled under "Local Load Management", OCPP off. Only one
  Modbus client can connect at a time.
- Fronius: Modbus TCP enabled under "Communication > Modbus", SunSpec Model Type
  `int + SF`. "Allow Control" is not needed.
- Fixed IP addresses for both devices.

## Testing on a computer

```sh
cp config.example.toml config.toml   # set the web password
python3 -m evc04
```

Open `http://localhost:8080`. PV mode can be tested without sun: set
`test_surplus_w = 7000` in `[service]` and, to wait less, `start_delay_s = 10`,
`stop_delay_s = 20`, `min_run_s = 30` and `min_pause_s = 10` in `[control]`.
The grid limit still uses real values. With `dry_run = false` the car then
charges from the grid or the house battery. Remove these settings afterwards.

Run only one instance at a time: stop it here before starting it on the Pi.

## Installation on the Raspberry Pi

Raspberry Pi OS Bookworm or newer. Run in the project folder:

```sh
sudo useradd --system --shell /usr/sbin/nologin evc04
sudo mkdir -p /opt/evc04-smartcharger /etc/evc04
sudo cp -r evc04 /opt/evc04-smartcharger/
sudo install -m 640 -g evc04 config.example.toml /etc/evc04/config.toml
sudo nano /etc/evc04/config.toml          # set addresses, web password and port = 80
sudo cp deploy/evc04.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now evc04
journalctl -u evc04 -f
```

Open `http://<raspberry-ip>` and log in. If the browser enforces HTTPS
(Firefox "HTTPS-Only Mode"), add an exception for this address. Use "Add to Home Screen"
(iOS Safari) or "Add to Home screen" (Android Chrome) to get an app icon.

The page uses plain HTTP. Do not forward the port to the internet; use a VPN
for access from outside.

The page is in German, with English as an option (DE/EN, saved per browser).
The log is always in English.

## Going live

The service starts with `dry_run = true` and writes nothing to the wallbox.
When the logged decisions look right, set `dry_run = false` and restart it.
It then writes only these registers:

| Register | Value |
|---|---|
| 2000 | Failsafe current, once per connection and only if different |
| 5004 | Charging current, 0 = pause |
| 6000 | Alive signal, every cycle |

Check these points with a charging car:

1. "Off" pauses and "Charge now" resumes charging.
2. After `sudo systemctl stop evc04` the wallbox falls back to 6 A within about
   30 s. **This also applies in modes Off and PV: without the service the car
   may charge at the failsafe current.**
3. Switch on large loads and check that the current drops.

## Behaviour

| Situation | Reaction |
|---|---|
| Grid current above the limit minus margin | Current is reduced in the next cycle (2 s) |
| Less current available, but grid current still fine | Current is reduced after a second reading (4 s) |
| House load falls | Current is raised after 15 s |
| Less than 6 A left | Pause after 5 s, at once if nothing is left |
| PV: battery at 99 % or full, surplus above about 4.1 kW for 3 min | Start |
| PV: battery below 97 % or surplus too low for 5 min | Pause, after at least 10 min of charging |
| No Fronius data for 10 s | Pause |

While PV mode bridges a cloud, the car charges at 6 A from the house battery or
the grid. All values can be changed in the `[control]` section.

## Charging sessions

The web page lists each charging session with period and energy, plus totals per
month. A session ends when the car is unplugged or after one hour without
charging. The period runs from the first to the last charging power and
includes shorter pauses. Energy comes from the counter of the wallbox.

Users can be added on the page. New sessions belong to the default user, and
each session can be assigned to another user at any time. Removed users keep
their old sessions.

"Overview and export" shows the totals per user for a period and downloads the
sessions as CSV. The German file uses semicolon and decimal comma for Excel. A
session counts for the day on which it starts.

Data is stored in `/var/lib/evc04/sessions.db` (SQLite). Copy this file as a
backup.

## Development

```sh
python3 -m unittest
python3 -m evc04.probe --fronius HOST --wallbox HOST   # read-only device dump
```

Stop the service before running the probe against the wallbox.
