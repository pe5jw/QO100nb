"""IQ sources. Each has read() -> complex64 block (about 0.1 s) or None at the end, and close()."""
import shlex
import socket
import struct
import subprocess
import threading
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


class HackrfSource:
    """HackRF One receive through the `hackrf_transfer` tool (from the HackRF release or PothosSDR; it must be on the PATH or given as `exe`).

    `hackrf_transfer -r -` writes signed 8-bit I/Q to stdout, so no extra Python libraries are needed. The tuner is set to the IF of the downlink
    centre, like for the RTL-SDR. The HackRF's own 20 ppm crystal is removed by the beacon lock. The LNB needs its own supply (13 V/18 V):
    the HackRF's antenna port power is 3.3 V and is only for small active antennas (`antenna_power`)."""

    def __init__(self, cfg: Config, exe="hackrf_transfer", lna_db=24, vga_db=20, amp=False, antenna_power=False, serial=None, chunk_s=0.1):
        self.cfg = cfg
        cmd = shlex.split(exe) if isinstance(exe, str) else list(exe)
        cmd += ["-r", "-", "-f", str(int(round(cfg.tuner_hz))), "-s", str(int(cfg.sample_rate)),
                "-l", str(int(lna_db)), "-g", str(int(vga_db)), "-a", "1" if amp else "0"]
        if antenna_power:
            cmd += ["-p", "1"]
        if serial:
            cmd += ["-d", serial]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.err_tail = []
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        self.n = int(chunk_s * cfg.sample_rate)

    def _drain_stderr(self):
        for line in iter(self.proc.stderr.readline, b""):
            self.err_tail = (self.err_tail + [line.decode(errors="replace").strip()])[-5:]

    def read(self):
        need, buf = 2 * self.n, bytearray()
        while len(buf) < need:
            part = self.proc.stdout.read(need - len(buf))
            if not part:
                time.sleep(0.05)                      # let the stderr reader catch the reason
                raise OSError("hackrf_transfer stopped: " + " | ".join(self.err_tail or ["no message"]))
            buf += part
        a = np.frombuffer(bytes(buf), dtype=np.int8).astype(np.float32) / 128.0
        return (a[0::2] + 1j * a[1::2]).astype(np.complex64)

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class PlutoSource:
    """ADALM-Pluto (AD9363) receive through pyadi-iio / libiio (`pip install pyadi-iio`; on Windows also the libiio package and the Pluto driver).

    The tuner is set to the IF of the downlink centre (about 739.75 MHz, inside the Pluto's 325 MHz and up range). 2.4 MS/s is above the 2.083 MS/s
    where the AD9363 needs no extra decimation filter set-up. The Pluto's 25 ppm crystal is removed by the beacon lock. The same crystal also drives
    its transmitter, which the later TX step uses. `uri` is `ip:192.168.2.1` (USB network) or `usb:` style."""

    def __init__(self, cfg: Config, uri="ip:192.168.2.1", gain_db=30.0, agc=False, chunk_s=0.1):
        try:
            import adi
        except ImportError as e:
            raise OSError("pyadi-iio is not installed (pip install pyadi-iio)") from e
        self.cfg = cfg
        self.n = int(chunk_s * cfg.sample_rate)
        try:
            self.sdr = adi.Pluto(uri=uri)
            self.sdr.sample_rate = int(cfg.sample_rate)
            self.sdr.rx_lo = int(round(cfg.tuner_hz))
            self.sdr.rx_rf_bandwidth = int(min(cfg.sample_rate, 2_000_000))
            self.sdr.gain_control_mode_chan0 = "slow_attack" if agc else "manual"
            if not agc:
                self.sdr.rx_hardwaregain_chan0 = float(gain_db)
            self.sdr.rx_buffer_size = self.n
            try:                                    # the Pluto powers up with its TX LO at 2.4 GHz: park the output at maximum attenuation
                self.sdr.tx_hardwaregain_chan0 = -89.75
            except Exception:
                pass
        except Exception as e:                      # libiio raises a variety of errors for a missing device
            raise OSError(f"cannot open the Pluto at {uri}: {e}") from e

    def read(self):
        x = np.asarray(self.sdr.rx(), dtype=np.complex64) / 2048.0       # 12-bit samples
        return x

    def close(self):
        try:
            self.sdr.rx_destroy_buffer()
        except Exception:
            pass
