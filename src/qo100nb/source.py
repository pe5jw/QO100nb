"""IQ sources. Each has read() -> complex64 block (about 0.1 s) or None at the end, and close()."""
import socket
import struct
import time

import numpy as np

from .plan import Config
from .sim import SimSource

RTL_SET_FREQ, RTL_SET_RATE, RTL_SET_GAIN_MODE, RTL_SET_GAIN, RTL_SET_PPM, RTL_SET_AGC = 0x01, 0x02, 0x03, 0x04, 0x05, 0x08
RTL_SET_BIAS_T = 0x0E


class PacedSim:
    """The simulator at real-time speed."""

    def __init__(self, cfg: Config, **kw):
        self.sim = SimSource(cfg, **kw)
        self.t0 = None
        self.sent = 0.0

    def read(self):
        if self.t0 is None:
            self.t0 = time.monotonic()
        x = self.sim.read()
        self.sent += len(x) / self.sim.fs
        wait = self.t0 + self.sent - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        return x

    def close(self):
        pass


class RtlTcpSource:
    """Client of rtl_tcp (the RTL-SDR package's server; `rtl_tcp.exe -a 127.0.0.1 -s 2400000`). The tuner is set to the IF of the
    downlink centre: centre minus the LNB's nominal oscillator (about 739.75 MHz with a 9750 MHz LNB). The RTL-SDR's crystal error is
    NOT set here (ppm 0): the beacon lock removes it."""

    def __init__(self, cfg: Config, host="127.0.0.1", port=1234, gain_db=None, bias_tee=False, chunk_s=0.1):
        self.cfg = cfg
        self.sock = socket.create_connection((host, port), timeout=5)
        head = self._recv(12)
        if head[:4] != b"RTL0":
            raise OSError("this is not an rtl_tcp server (no RTL0 header)")
        self.tuner = struct.unpack(">I", head[4:8])[0]
        self.cmd(RTL_SET_RATE, int(cfg.sample_rate))
        self.cmd(RTL_SET_FREQ, int(round(cfg.tuner_hz)))
        self.cmd(RTL_SET_PPM, 0)
        self.cmd(RTL_SET_AGC, 0)
        if gain_db is None:
            self.cmd(RTL_SET_GAIN_MODE, 0)
        else:
            self.cmd(RTL_SET_GAIN_MODE, 1)
            self.cmd(RTL_SET_GAIN, int(round(gain_db * 10)))
        if bias_tee:
            self.cmd(RTL_SET_BIAS_T, 1)
        self.n = int(chunk_s * cfg.sample_rate)
        self.sock.settimeout(10)

    def cmd(self, op, value):
        self.sock.sendall(struct.pack(">BI", op, value & 0xFFFFFFFF))

    def _recv(self, n):
        buf = bytearray()
        while len(buf) < n:
            part = self.sock.recv(n - len(buf))
            if not part:
                raise OSError("rtl_tcp closed the connection")
            buf += part
        return bytes(buf)

    def read(self):
        raw = np.frombuffer(self._recv(2 * self.n), dtype=np.uint8)
        iq = (raw.astype(np.float32) - 127.5) / 127.5
        return (iq[0::2] + 1j * iq[1::2]).astype(np.complex64)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class FileSource:
    """Raw 8-bit unsigned I/Q (.cu8, as rtl_sdr writes it) at cfg.sample_rate; loops when `loop` is set; paced like a live source."""

    def __init__(self, cfg: Config, path, loop=True, paced=True, chunk_s=0.1):
        self.cfg, self.path, self.loop, self.paced = cfg, path, loop, paced
        self.n = int(chunk_s * cfg.sample_rate)
        self.f = open(path, "rb")
        self.t0, self.sent = None, 0.0

    def read(self):
        raw = self.f.read(2 * self.n)
        if len(raw) < 2 * self.n:
            if not self.loop:
                return None
            self.f.seek(0)
            raw = self.f.read(2 * self.n)
            if len(raw) < 2 * self.n:
                return None
        a = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
        x = ((a[0::2] - 127.5) + 1j * (a[1::2] - 127.5)) / 127.5
        if self.paced:
            if self.t0 is None:
                self.t0 = time.monotonic()
            self.sent += self.n / self.cfg.sample_rate
            wait = self.t0 + self.sent - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        return x.astype(np.complex64)

    def close(self):
        self.f.close()
