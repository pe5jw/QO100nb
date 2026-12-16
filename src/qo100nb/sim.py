"""A synthetic QO-100 downlink as an RTL-SDR behind a cheap LNB would deliver it, for tests and for trying the UI without hardware.

Scene (baseband = downlink frequency minus the nominal centre): a keyed CW lower beacon, a 400 Bd BPSK upper beacon, a USB
test signal made of four voice-band tones with a syllable-rate envelope, a steady USB carrier-plus-tone, and noise. The whole stream is then
shifted by an LNB/tuner error that is a constant plus a thermal curve plus a random walk, and scaled by a sample-clock error.
"""
import numpy as np

from .dsp import Nco
from .plan import Config


class SimSource:
    def __init__(self, cfg: Config = None, offset_hz=150e3, thermal_hz=-3000.0, thermal_tau_s=40.0, walk_hz=0.6, ppm=-18.0,
                 beacon_snr_db=18.0, seed=1, chunk_s=0.1):
        self.cfg = cfg or Config()
        self.fs = self.cfg.sample_rate
        self.rng = np.random.default_rng(seed)
        self.offset_hz, self.thermal_hz, self.tau, self.walk_hz, self.ppm = offset_hz, thermal_hz, thermal_tau_s, walk_hz, ppm
        self.chunk = int(chunk_s * self.fs)
        self.n = 0
        self.nco = Nco(self.fs)
        self.walk = 0.0
        self._osc = {}
        self.truth = []                      # (t, true offset at the start of the chunk)
        a = 1.0
        # noise so that a CW beacon of amplitude `a` has `beacon_snr_db` in a 100 Hz bandwidth
        self.sigma = a * np.sqrt(self.fs / (100.0 * 10 ** (beacon_snr_db / 10.0)))
        sc = 1 + ppm * 1e-6                  # sample-clock scale error: a signal at baseband b appears at b * sc
        self.sc = sc
        bc = self.cfg.beacons
        self.cw_b = self.cfg.baseband(bc[0].freq_hz) * sc if len(bc) > 0 else None
        self.bpsk_b = self.cfg.baseband(bc[1].freq_hz) * sc if len(bc) > 1 else None
        self.usb_b = -50e3 * sc                 # test signals are placed relative to the centre, so any band works
        self.carrier_b = -100e3 * sc
        self.bits = self.rng.choice([-1.0, 1.0], size=100000)
        self.audio_tones = np.array([500.0, 1100.0, 1700.0, 2300.0])

    def _offset(self, t):
        return self.offset_hz + self.thermal_hz * (1 - np.exp(-t / self.tau)) + self.walk

    def _tone(self, f, n0):
        """exp(j 2 pi f t) for this chunk from a cached chunk-local oscillator and a float64 phase scalar."""
        key = round(f, 6)
        if key not in self._osc:
            self._osc[key] = np.exp(2j * np.pi * f * np.arange(self.chunk) / self.fs).astype(np.complex64)
        ph = np.exp(2j * np.pi * ((f * n0 / self.fs) % 1.0))
        return self._osc[key] * np.complex64(ph)

    def read(self):
        """The next chunk of complex64 samples."""
        n0, N = self.n, self.chunk
        t = (n0 + np.arange(N)) / self.fs
        x = np.zeros(N, dtype=np.complex64)
        # CW beacon: keyed 0.45 s on, 0.15 s off
        if self.cw_b is not None:
            key = ((t % 0.6) < 0.45).astype(np.float32)
            x += key * self._tone(self.cw_b, n0)
        # BPSK beacon, 400 Bd, smoothed
        if self.bpsk_b is not None:
            bit_idx = (np.floor(t * 400).astype(int)) % len(self.bits)
            sym = np.convolve(self.bits[bit_idx], np.ones(1200) / 1200, mode="same").astype(np.float32)
            x += 0.7 * sym * self._tone(self.bpsk_b, n0)
        # USB voice-like tones
        env = (0.5 * (1 + np.sin(2 * np.pi * 3.7 * t))).astype(np.float32)
        for k, fa in enumerate(self.audio_tones):
            x += 0.12 * (0.4 + 0.6 * env ** (k + 1)) * self._tone(self.usb_b + fa * self.sc, n0)
        # steady USB carrier + 1 kHz tone, as a station sending a tune signal
        x += 0.25 * self._tone(self.carrier_b + 1000.0 * self.sc, n0)
        noise = (self.rng.standard_normal(N, dtype=np.float32) + 1j * self.rng.standard_normal(N, dtype=np.float32)) * np.float32(self.sigma / np.sqrt(2))
        x += noise.astype(np.complex64)
        # LNB / tuner error: offset ramp inside the chunk
        self.walk += self.rng.standard_normal() * self.walk_hz * np.sqrt(N / self.fs)
        f0, f1 = self._offset(n0 / self.fs), self._offset((n0 + N) / self.fs)
        self.truth.append((n0 / self.fs, f0))
        y = self.nco.mix(x, f0, f1)
        self.n += N
        return y

    def true_offset_at(self, t):
        """The offset the tracker should converge to: the offset at the centre of the two beacons (stream offset + scale term there)."""
        bs = [self.cfg.baseband(b.freq_hz) for b in self.cfg.beacons[:2]]
        mid = float(np.mean(bs)) if bs else 0.0
        return self._true_offset_raw(t) + self.ppm * 1e-6 * mid

    def _true_offset_raw(self, t):
        ts = np.array([a for a, _ in self.truth])
        fs_ = np.array([b for _, b in self.truth])
        return float(np.interp(t, ts, fs_))
