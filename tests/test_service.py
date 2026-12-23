import http.client
import json
import os
import re
import socket
import socketserver
import struct
import tempfile
import threading
import unittest
from pathlib import Path

from evc04 import config
from evc04.fronius import Fronius, SiteData, parse_dc, parse_meter
from evc04.modbus import ModbusError
from evc04.service import RecentLog, Service, State
from evc04.wallbox import STATES, Wallbox
from evc04.web import Auth, make_server

PASSWORD = "correct horse"


def words(name, count):
    data = name.encode().ljust(2 * count, b"\0")
    return list(struct.unpack(f">{count}H", data))


def meter_block(currents=(2020, 160, 80), powers=(4518, 217, 114)):
    regs = [203, 105] + [0] * 105
    regs[3:7] = [*currents, 0xFFFE]
    regs[8:11], regs[15] = [2302, 2349, 2328], 0xFFFF
    regs[18:23] = [sum(powers) & 0xFFFF, *(p & 0xFFFF for p in powers), 0]
    return regs


def dc_block(power):
    regs = [160, 8 + 20 * len(power)] + [0] * 8
    regs[8] = len(power)
    for i, (name, watts) in enumerate(power.items()):
        regs += [i + 1, *words(name, 8), 0, 0, watts] + [0] * 8
    return regs


def storage_block(soc=1000, status=5):
    regs = [124, 24] + [0] * 24
    regs[8], regs[11], regs[22] = soc, status, 0xFFFF
    return regs


class FakeDevice(socketserver.ThreadingTCPServer):
    """Modbus TCP server with one register table per unit ID."""
    allow_reuse_address = daemon_threads = True

    def __init__(self, units):
        self.units, self.writes = units, []
        super().__init__(("127.0.0.1", 0), FakeHandler)
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()


class FakeHandler(socketserver.StreamRequestHandler):
    def handle(self):
        while len(header := self.rfile.read(7)) == 7:
            tid, _, length, unit = struct.unpack(">HHHB", header)
            pdu = self.rfile.read(length - 1)
            function, address, value = struct.unpack(">BHH", pdu)
            table = self.server.units[unit]
            if function == 6:
                table[address] = value
                self.server.writes.append((address, value))
            elif all(address + i in table for i in range(value)):
                pdu = struct.pack(f">BB{value}H", function, 2 * value,
                                  *(table[address + i] for i in range(value)))
            else:
                pdu = bytes((function | 0x80, 2))
            self.wfile.write(struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu)


def sunspec(*blocks):
    regs = words("SunS", 2) + [r for block in blocks for r in block] + [0xFFFF, 0]
    return {40000 + i: value for i, value in enumerate(regs)}


def wallbox_table():
    table = {i: 0 for i in (1000, 1004, 1008, 1010, 1012, 1020, 1021, 1502, 1503, 6000)}
    table.update({1000: 4, 1004: 3, 1104: 16, 2000: 32, 5004: 32})
    return table


def make_config(**extra):
    return config.Config("127.0.0.1", "127.0.0.1", PASSWORD, **extra)


class Parsing(unittest.TestCase):
    def test_export_makes_current_negative(self):
        currents, volts, power = parse_meter(meter_block(powers=(-4518, 217, 114)))
        self.assertEqual(currents, (-20.2, 1.6, 0.8))
        self.assertEqual(volts, (230.2, 234.9, 232.8))
        self.assertEqual(power, -4187)

    def test_missing_meter_value_is_an_error(self):
        with self.assertRaises(ModbusError):
            parse_meter(meter_block(currents=(0x8000, 1, 1)))

    def test_dc_inputs_by_name(self):
        block = dc_block({"MPPT 1": 3000, "MPPT 2": 2000, "MPPT 3": 0xFFFF,
                          "StCha 4": 0, "StDisCha 5": 700})
        self.assertEqual(parse_dc(block), (5000, 700))
        with self.assertRaises(ModbusError):
            parse_dc(dc_block({"MPPT 1": 1}))


class Translation(unittest.TestCase):
    def test_german_for_all_server_texts(self):
        folder = Path(__file__).parent.parent / "evc04"
        page = (folder / "static" / "index.html").read_text(encoding="utf-8")
        source = (folder / "controller.py").read_text(encoding="utf-8")
        texts = set(re.findall(r'(?<!")"((?:Off|Paused|Waiting|Charging|Starting)[^"{]*)"', source))
        self.assertGreater(len(texts), 10)
        for text in texts | set(STATES):
            variants = {text, text.replace("Charging", "Charging allowed", 1)}
            for variant in variants:
                self.assertTrue(f'"{variant}": "' in page, f"no German text for: {variant}")


class Configuration(unittest.TestCase):
    def test_example_is_valid_except_password(self):
        path = os.path.join(os.path.dirname(__file__), "..", "config.example.toml")
        with self.assertRaisesRegex(ValueError, "password"):
            config.load(path)
        with open(path, encoding="utf-8") as file, tempfile.NamedTemporaryFile("w") as copy:
            copy.write(file.read().replace("change-me", PASSWORD))
            copy.flush()
            self.assertTrue(config.load(copy.name).dry_run)

    def test_unknown_setting(self):
        with self.assertRaisesRegex(ValueError, "service.dryrun"):
            config.parse({"service": {"dryrun": False}})


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.box = FakeDevice({255: wallbox_table()})
        dc = dc_block({"MPPT 1": 0, "StCha 4": 0, "StDisCha 5": 0})
        self.inverter = FakeDevice({1: sunspec(dc, storage_block()),
                                    200: sunspec(meter_block())})
        self.folder = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.folder.name, "state.json")

    def tearDown(self):
        self.service.wallbox.close()
        self.service.fronius.close()
        for server in (self.box, self.inverter):
            server.shutdown()
            server.server_close()
        self.folder.cleanup()

    def start(self, **extra):
        self.service = Service(make_config(**extra), State(self.path),
                               Fronius("127.0.0.1", self.inverter.server_address[1]),
                               Wallbox("127.0.0.1", self.box.server_address[1]))
        return self.service

    def test_dry_run_writes_nothing(self):
        service = self.start()
        service.set_mode("now")
        service.cycle(100.0)
        self.assertEqual(service.get_status()["target_a"], 13)
        self.assertEqual(self.box.writes, [])

    def test_live_writes(self):
        service = self.start(dry_run=False)
        service.set_mode("now")
        service.cycle(100.0)
        self.assertEqual(self.box.writes, [(2000, 6), (5004, 13), (6000, 1)])
        service.cycle(102.0)
        self.assertEqual(self.box.writes[3:], [(6000, 1)])

    def test_fronius_loss_pauses_but_keeps_alive(self):
        service = self.start(dry_run=False)
        service.set_mode("now")
        service.cycle(100.0)
        self.inverter.units[200] = {}
        service.cycle(104.0)
        self.assertEqual(self.box.units[255][5004], 13)
        service.cycle(112.0)
        self.assertEqual(self.box.units[255][5004], 0)
        self.assertEqual(self.box.writes[-1], (6000, 1))

    def test_read_reconnects_once(self):
        service = self.start(dry_run=False)
        service.cycle(100.0)
        service.wallbox.client.sock.shutdown(socket.SHUT_RDWR)
        service.cycle(102.0)
        self.assertEqual(service.get_status()["errors"], [])
        self.assertEqual(self.box.writes[-1], (6000, 1))

    def test_broken_session_log_does_not_stop_control(self):
        service = self.start(dry_run=False)
        service.sessions.path = self.folder.name  # a folder is no database
        service.set_mode("now")
        service.cycle(100.0)
        self.assertEqual(self.box.units[255][5004], 13)
        self.assertIn("Session log", service.get_status()["errors"][0])

    def test_mode_survives_restart(self):
        self.start().set_mode("pv")
        self.assertEqual(State(self.path).mode, "pv")
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)


class Web(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        state = State(os.path.join(cls.folder.name, "state.json"))
        cls.service = Service(make_config(), state)
        cls.server = make_server("127.0.0.1", 0, cls.service,
                                 Auth(PASSWORD, state.secret), RecentLog())
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, args=(0.01,), daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.folder.cleanup()

    def call(self, method, path, body=None, cookie="", kind="application/json"):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        connection.request(method, path, None if body is None else json.dumps(body),
                           {"Cookie": cookie, "Content-Type": kind})
        response = connection.getresponse()
        response.read()
        connection.close()
        return response

    def test_login_and_mode(self):
        self.assertEqual(self.call("GET", "/").status, 200)
        self.assertEqual(self.call("GET", "/api/status").status, 401)
        self.assertEqual(self.call("GET", "/api/log").status, 401)
        self.assertEqual(self.call("GET", "/api/sessions").status, 401)
        self.assertEqual(self.call("POST", "/api/mode", {"mode": "now"}).status, 401)
        self.assertEqual(self.call("POST", "/api/login", {"password": "wrong"}).status, 401)
        response = self.call("POST", "/api/login", {"password": PASSWORD})
        cookie = response.getheader("Set-Cookie").split(";")[0]
        self.assertEqual(self.call("GET", "/api/status", cookie=cookie).status, 200)
        self.assertEqual(self.call("GET", "/api/sessions", cookie=cookie).status, 200)
        self.assertEqual(self.call("GET", "/api/sessions.csv").status, 401)
        response = self.call("GET", "/api/sessions.csv?from=0&to=9&user=none", cookie=cookie)
        self.assertEqual((response.status, response.getheader("Content-Type")),
                         (200, "text/csv; charset=utf-8"))
        self.assertEqual(self.call("GET", "/api/sessions.csv?user=x", cookie=cookie).status, 400)
        self.assertEqual(self.call("POST", "/api/mode", {"mode": "pv"}, cookie).status, 200)
        self.assertEqual(self.service.state.mode, "pv")
        self.assertEqual(self.call("POST", "/api/users/add", {"name": "Anna"}).status, 401)
        self.assertEqual(self.call("POST", "/api/users/add", {"name": "Anna"}, cookie).status, 200)
        self.assertEqual(self.call("POST", "/api/users/default", {"user": None}, cookie).status, 200)
        for path, body in (("/api/users/add", {"name": "Anna"}), ("/api/users/add", {}),
                           ("/api/users/remove", {"user": True}),
                           ("/api/users/remove", {"user": 99}),
                           ("/api/sessions/user", {"session": 1, "user": "1"}),
                           ("/api/mode", ["pv"]), ("/api/mode", {"mode": 1})):
            self.assertEqual(self.call("POST", path, body, cookie).status, 400)
        self.assertEqual(self.call("POST", "/api/mode", {"mode": "x"}, cookie).status, 400)
        self.assertEqual(self.call("POST", "/api/mode", {"mode": "now"}, cookie,
                                   "text/plain").status, 415)
        self.assertEqual(self.call("GET", "/api/status", cookie=cookie + "0").status, 401)
        self.assertEqual(self.call("GET", "/../config.toml", cookie=cookie).status, 404)


if __name__ == "__main__":
    unittest.main()
