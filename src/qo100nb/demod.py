"""Narrowband demodulator for the corrected stream: USB / LSB / CW / AM to 48 kHz audio."""
import numpy as np
from scipy import signal

from .dsp import Nco, Decimator

AUDIO_RATE = 48_000
MODES = ("usb", "lsb", "cw", "am")


class Demodulator:
    def __init__(self, fs=2_400_000.0, mode="usb", pitch_hz=700.0):
        if fs % AUDIO_RATE:
            raise ValueError("the sample rate must be a multiple of 48 kHz (2.4 MS/s is)")
        self.fs = float(fs)
        self.nco = Nco(fs)
        self.dec = Decimator(self._factors(int(fs // AUDIO_RATE)))
        self.mode, self.pitch = mode, pitch_hz
        self.tune_hz = 0.0
        self.trim_hz = 0.0                       # small corrections from the lock (scale error)
        self.agc_gain = 1.0
        self._design()

    @staticmethod
    def _factors(n):
        out, p = [], 2
        while n > 1 and p * p <= n:
            while n % p == 0:
                out.append(p)
                n //= p
            p += 1
        if n > 1:
            out.append(n)
        return sorted(out, reverse=True)

    def _design(self):
        """A complex band-pass at 48 kHz, as a low-pass shifted to the middle of the voice band."""
        if self.mode in ("usb", "lsb"):
            lo, hi = 300.0, 2700.0
        elif self.mode == "cw":
            lo, hi = self.pitch - 250.0, self.pitch + 250.0
        else:
            lo, hi = -3000.0, 3000.0
        centre, half = 0.5 * (lo + hi), 0.5 * (hi - lo)
        base = signal.firwin(401, half / (AUDIO_RATE / 2))
        n = np.arange(len(base)) - len(base) // 2
        self.taps = (base * np.exp(2j * np.pi * centre / AUDIO_RATE * n)).astype(np.complex64)
        self.zi = np.zeros(len(self.taps) - 1, dtype=np.complex64)

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError(mode)
        if mode != self.mode:
            self.mode = mode
            self._design()

    def tune(self, baseband_hz, trim_hz=0.0):
        """Baseband frequency of the carrier (USB/LSB: the suppressed carrier) of the wanted signal in the corrected stream."""
        self.tune_hz, self.trim_hz = float(baseband_hz), float(trim_hz)

    def process(self, z):
        f = self.tune_hz + self.trim_hz
        if self.mode == "cw":
            f -= self.pitch                       # the carrier lands at the pitch, inside the narrow filter
        y = self.dec.process(self.nco.mix(z, -f))
        if self.mode == "lsb":
            y = np.conj(y)
        y, self.zi = signal.lfilter(self.taps, 1.0, y, zi=self.zi)
        if self.mode == "am":
            a = np.abs(y).astype(np.float32)
            a -= np.mean(a)
        else:
            a = np.real(y).astype(np.float32)
        # slow AGC to about -14 dBFS
        level = float(np.sqrt(np.mean(a * a)) + 1e-6)
        target = 0.2 / level
        self.agc_gain += (min(target, 200.0) - self.agc_gain) * (0.3 if target < self.agc_gain else 0.02)
        return np.clip(a * self.agc_gain, -1.0, 1.0)
