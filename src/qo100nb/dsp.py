"""Small stateful DSP helpers (numpy + scipy)."""
import numpy as np
from scipy import signal


class Nco:
    """Phase-continuous mixer whose frequency is a linear ramp inside each block."""

    def __init__(self, fs):
        self.fs = float(fs)
        self.phase = 0.0

    def mix(self, x, f0, f1=None):
        """Multiply x by exp(j*phase), frequency going from f0 to f1 (Hz) over the block. Returns the mixed block."""
        n = len(x)
        if f1 is None:
            f1 = f0
        idx = np.arange(n, dtype=np.float64)
        # instantaneous frequency f0 + (f1-f0)*k/n ; phase = 2*pi/fs * (f0*k + (f1-f0)*k^2/(2n))
        ph = self.phase + 2 * np.pi / self.fs * (f0 * idx + (f1 - f0) * idx * idx / (2.0 * max(n, 1)))
        self.phase = float(np.mod(self.phase + 2 * np.pi / self.fs * (f0 * n + (f1 - f0) * n / 2.0), 2 * np.pi))
        return (x * np.exp(1j * ph).astype(np.complex64)).astype(np.complex64)


class DecimStage:
    """FIR low-pass + decimate by M with filter state kept between blocks."""

    def __init__(self, m, ntaps=None, cutoff=None, fs_in=1.0):
        self.m = int(m)
        ntaps = ntaps or (16 * self.m + 1)
        cutoff = cutoff or 0.8 / self.m           # fraction of the input Nyquist
        self.taps = signal.firwin(ntaps, cutoff).astype(np.float32)
        self.zi = np.zeros(ntaps - 1, dtype=np.complex64)
        self.skip = 0

    def process(self, x):
        y, self.zi = signal.lfilter(self.taps, 1.0, x, zi=self.zi)
        y = y[self.skip::self.m]
        self.skip = (self.skip - len(x)) % self.m
        return y.astype(np.complex64)


class Decimator:
    """Cascade of DecimStage."""

    def __init__(self, factors):
        self.stages = [DecimStage(m) for m in factors]
        self.total = int(np.prod(factors))

    def process(self, x):
        for s in self.stages:
            x = s.process(x)
        return x


def parabolic_peak(mag, k):
    """Sub-bin position of a spectral peak at index k (parabolic interpolation on log magnitude)."""
    if k <= 0 or k >= len(mag) - 1:
        return float(k)
    a, b, c = np.log(mag[k - 1] + 1e-20), np.log(mag[k] + 1e-20), np.log(mag[k + 1] + 1e-20)
    d = a - 2 * b + c
    return float(k) if d == 0 else float(k + 0.5 * (a - c) / d)
