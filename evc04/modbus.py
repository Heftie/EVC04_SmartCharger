"""Minimal Modbus TCP client (standard library only) and register helpers."""
import math
import socket
import struct

HOLDING, INPUT = 3, 4
WRITE_SINGLE = 6


class ModbusError(Exception):
    """The device answered with an exception or an unusable response."""


class Client:
    def __init__(self, host, port, unit, timeout=2.0):
        self.unit = unit
        self.tid = 0
        self.sock = socket.create_connection((host, port), timeout)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.sock.close()

    def _recv(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("connection closed by device")
            data += chunk
        return data

    def _request(self, pdu, unit):
        self.tid = (self.tid + 1) & 0xFFFF
        unit = self.unit if unit is None else unit
        self.sock.sendall(struct.pack(">HHHB", self.tid, 0, len(pdu) + 1, unit) + pdu)
        tid, _, length, _ = struct.unpack(">HHHB", self._recv(7))
        if tid != self.tid or not 3 <= length <= 254:
            raise ConnectionError("invalid response header")
        answer = self._recv(length - 1)
        if answer[0] == pdu[0] | 0x80:
            raise ModbusError(f"exception code {answer[1]}")
        if answer[0] != pdu[0]:
            raise ConnectionError("unexpected function code")
        return answer

    def read(self, address, count, function=HOLDING, unit=None):
        """Return `count` registers from a zero-based protocol address."""
        answer = self._request(struct.pack(">BHH", function, address, count), unit)
        if len(answer) != 2 + 2 * count:
            raise ConnectionError("unexpected response length")
        return list(struct.unpack(f">{count}H", answer[2:]))

    def write(self, address, value):
        """Write one holding register and check that the device echoes it."""
        pdu = struct.pack(">BHH", WRITE_SINGLE, address, value)
        if self._request(pdu, None) != pdu:
            raise ModbusError(f"write to register {address} not confirmed")


def raw(regs):
    return struct.pack(f">{len(regs)}H", *regs)


def uint(regs):
    return int.from_bytes(raw(regs), "big")


def text(regs):
    data = raw(regs)
    # The wallbox stores one character per register, SunSpec stores two.
    if any(data) and not any(data[0::2]):
        data = data[1::2]
    return data.split(b"\0")[0].decode("latin-1").strip()


def s16(value):
    return value - 0x10000 if value & 0x8000 else value


def scaled(value, sf, signed=False):
    """Apply a SunSpec scale factor; None means "not implemented"."""
    if value == (0x8000 if signed else 0xFFFF) or sf == 0x8000:
        return None
    return round((s16(value) if signed else value) * 10.0 ** s16(sf), 3)


def f32(regs, offset):
    value = struct.unpack(">f", raw(regs[offset:offset + 2]))[0]
    return None if math.isnan(value) else round(value, 3)


def sunspec_blocks(client, unit=None):
    """Yield (model id, zero-based address, length) for each SunSpec model."""
    if raw(client.read(40000, 2, unit=unit)) != b"SunS":
        raise ModbusError("no SunSpec header at register 40001")
    address = 40002
    while address < 50000:
        model, length = client.read(address, 2, unit=unit)
        if model == 0xFFFF:
            return
        yield model, address, length
        address += length + 2
    raise ModbusError("SunSpec end block not found")


def read_block(client, address, count, unit=None):
    regs = []
    while len(regs) < count:
        regs += client.read(address + len(regs), min(120, count - len(regs)), unit=unit)
    return regs
