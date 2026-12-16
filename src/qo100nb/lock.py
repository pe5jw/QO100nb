"""Beacon lock: keeps the beacons (QO-100 by default, any band by configuration) at their nominal place in the IQ stream.

Everything between the satellite's own oscillator and the samples drifts: the LNB's oscillator (cheap ones: hundreds of kHz off and
tens of Hz per second while they warm up), the RTL-SDR's crystal (a ppm of error is about 740 Hz at the IF) and the satellite. The two
beacons are transmitted from the same place as the transponder, so they carry all of that and nothing else. The tracker

  1. ACQUIRE   finds the pair of beacons (250 kHz apart) in a wide spectrum, whatever the LNB offset is;
  2. TRACK     measures each beacon every `block_s` seconds on a narrow 25 kHz channel (CW: spectral peak; BPSK: peak of the squared
               signal, which removes the modulation) and drives a second-order loop (offset + drift rate) that retunes a phase-continuous
               NCO, so the corrected stream has the beacons where the frequency plan says they are;
  3. HOLDOVER  coasts when the beacons cannot be measured (keyed CW, fades), then goes back to ACQUIRE if they stay away.

The lock works with two beacons (best: gives the scale error too), with one (a window of +-`single_range_hz` around its nominal place is searched) or with none
(direct reception, e.g. 13 cm without LNB). It can be switched off: the stream is then only shifted by a fixed `manual_offset_hz` (state OFF).
`feed()` returns the corrected samples. A signal at downlink frequency f is then at `cfg.baseband(f)` in the corrected stream, apart from
a small linear term (`scale_ppm`, the two-beacon estimate of the sample clock error) that `residual_at()` gives.
"""
import time
from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction

import numpy as np
from scipy import signal

from .dsp import Nco, DecimStage, parabolic_peak
from .plan import Config

ACQUIRING, TRACKING, LOCKED, HOLDOVER, OFF = "ACQUIRING", "TRACKING", "LOCKED", "HOLDOVER", "OFF"


class _Channel:
    """One beacon channel: mix to zero, boxcar by `box`, FIR down to ~25 kHz, narrow low-pass. State is kept between blocks."""

    def __init__(self, cfg: Config, beacon, box=24, fir=4):
        self.cfg, self.beacon = cfg, beacon
        self.b = cfg.baseband(beacon.freq_hz)
        self.box, self.fs = box, cfg.sample_rate
        self.fs_out = cfg.sample_rate / box / fir
        self.fir = DecimStage(fir, ntaps=65, cutoff=0.7 / fir)
        lp = 1200.0 if beacon.kind == "bpsk" else 2500.0
        self.lp = signal.firwin(201, lp / (self.fs_out / 2)).astype(np.float32)
        self.lp_zi = np.zeros(200, dtype=np.complex64)
        self.n = 0                                           # samples consumed (for the tiled mixer phase)
        fr = Fraction(self.b / self.fs).limit_denominator(1 << 14)
        self.period = fr.denominator if abs(float(fr) - self.b / self.fs) < 1e-12 and fr.denominator <= 4096 else 0
        if self.period:
            k = np.arange(self.period)
            self.table = np.exp(-2j * np.pi * float(fr) * k).astype(np.complex64)
        self.carry = np.zeros(0, dtype=np.complex64)

    def feed(self, x):
        n = len(x)
        if self.period:
            s = self.n % self.period
            reps = (n + s) // self.period + 2
            lo = np.tile(self.table, reps)[s:s + n]
        else:
            lo = np.exp(-2j * np.pi * self.b / self.fs * (self.n + np.arange(n))).astype(np.complex64)
        self.n += n
        y = np.concatenate([self.carry, x * lo])
        m = (len(y) // self.box) * self.box
        self.carry = y[m:]
        y = y[:m].reshape(-1, self.box).sum(axis=1) / self.box
        y = self.fir.process(y.astype(np.complex64))
        y, self.lp_zi = signal.lfilter(self.lp, 1.0, y, zi=self.lp_zi)
        return y.astype(np.complex64)


def _measure(y, fs, kind, search_hz, nfft=1 << 16):
    """Residual frequency (Hz) of a beacon in a channel signal, and its peak-to-median SNR in dB (None if there is no peak)."""
    if len(y) < 2048:
        return None, -99.0
    if kind == "bpsk":
        y = y * y
        search = 2 * search_hz
    else:
        search = search_hz
    w = np.hanning(len(y)).astype(np.float32)
    spec = np.abs(np.fft.fftshift(np.fft.fft(y * w, nfft))) ** 2
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    sel = np.where(np.abs(freqs) <= search)[0]
    k = sel[np.argmax(spec[sel])]
    mag = np.sqrt(spec)
    f_pk = freqs[k]
    # noise next to the peak (not far away: squared noise has a hump at 0 and a keyed carrier has click sidebands close to it)
    region = (np.abs(freqs - f_pk) > 150.0) & (np.abs(freqs - f_pk) < 800.0)
    noise = np.median(spec[region]) + 1e-20
    snr = 10 * np.log10(spec[k] / noise)
    f = (parabolic_peak(mag, k) - nfft / 2) * fs / nfft
    return (f / 2 if kind == "bpsk" else f), float(snr)


@dataclass
class Status:
    state: str = ACQUIRING
    offset_hz: float = 0.0           # estimated total offset (LNB + tuner) of the stream
    rate_hz_s: float = 0.0           # estimated drift rate
    scale_ppm: float = 0.0           # estimated frequency-scale error from the beacon spacing
    snr_db: dict = field(default_factory=dict)
    resid_hz: dict = field(default_factory=dict)
    rms_resid_hz: float = float("nan")
    t: float = 0.0                   # stream time in seconds
    note: str = ""


class BeaconTracker:
    def __init__(self, cfg: Config = None, block_s=0.5, alpha=0.4, beta=0.2, min_snr_db=14.0, search_hz=1500.0,
                 acquire_s=1.5, lost_s=45.0, enabled=True, manual_offset_hz=0.0, single_range_hz=100e3):
        self.cfg = cfg or Config()
        self.fs = self.cfg.sample_rate
        self.block = int(round(block_s * self.fs / 48.0)) * 48            # multiple of the tiled mixer periods
        self.block_s = self.block / self.fs
        self.alpha, self.beta = alpha, beta
        self.min_snr, self.search = min_snr_db, search_hz
        self.acquire_n = int(acquire_s * self.fs)
        self.lost_s = lost_s
        self.nco = Nco(self.fs)
        self.chan = {b.name: _Channel(self.cfg, b) for b in self.cfg.beacons[:2]}
        self.enabled = bool(enabled) and len(self.chan) > 0
        self.manual_offset = float(manual_offset_hz)
        self.single_range = single_range_hz
        self.status = Status(state=ACQUIRING if self.enabled else OFF)
        self.history = deque(maxlen=7200)                  # (t, offset_hz) per update
        self.t_samples = 0
        self._buf = np.zeros(0, dtype=np.complex64)         # corrected samples waiting for the next measurement
        self._raw = []                                      # raw samples collected for acquisition
        self._raw_n = 0
        self._last_ok_t = 0.0
        self._recent = deque(maxlen=8)
        self.offset = 0.0
        self.rate = 0.0

    # -- public ------------------------------------------------------------------------------------------------------------
    def residual_at(self, baseband_hz: float) -> float:
        """Small extra offset (Hz) at a stream frequency from the sample-clock scale error; subtract it when tuning to that frequency."""
        bs = [c.b for c in self.chan.values()]
        return self.status.scale_ppm * 1e-6 * (baseband_hz - float(np.mean(bs)))

    def set_enabled(self, enabled: bool):
        """Beacon lock on or off. Switching on searches again (the drift while it was off can be larger than the tracking range)."""
        enabled = bool(enabled) and len(self.chan) > 0
        if enabled == self.enabled:
            return
        self.enabled = enabled
        self._raw, self._raw_n = [], 0
        self._buf = np.zeros(0, dtype=np.complex64)
        for c in self.chan.values():
            c.carry = np.zeros(0, dtype=np.complex64)
        self.rate = 0.0
        self.status.state = ACQUIRING if enabled else OFF
        self.status.note = ""
        self.status.resid_hz, self.status.snr_db = {}, {}

    def set_manual_offset(self, hz: float):
        self.manual_offset = float(hz)

    def feed(self, x):
        x = np.asarray(x, dtype=np.complex64)
        if not self.enabled:
            self.offset, self.rate = self.manual_offset, 0.0
            self.t_samples += len(x)
            st = self.status
            st.state, st.t, st.offset_hz, st.rate_hz_s, st.scale_ppm = OFF, self.t_samples / self.fs, self.offset, 0.0, 0.0
            st.note = "no beacons configured" if not self.chan else "beacon lock is off"
            return self.nco.mix(x, -self.offset) if self.offset else x
        if self.status.state == ACQUIRING:
            self._raw.append(x)
            self._raw_n += len(x)
            self.t_samples += len(x)
            self.status.t = self.t_samples / self.fs
            if self._raw_n >= self.acquire_n:
                raw = np.concatenate(self._raw)
                self._raw, self._raw_n = [], 0
                found = self._acquire(raw)
                if found is not None:
                    self.offset, self.rate = found, 0.0
                    self.status.state = TRACKING                      # until the residual has settled
                    self.status.note = f"beacon pair found, offset {found / 1e3:+.2f} kHz"
                    self._last_ok_t = self.t_samples / self.fs
                    self._recent.clear()
                    for c in self.chan.values():                          # fresh channel state
                        c.carry = np.zeros(0, dtype=np.complex64)
                    self.t_samples -= len(raw)                      # counted once already while collecting
                    return self._track(raw)
                self.status.note = "searching for the beacon pair"
                return raw
            return x
        return self._track(x)

    # -- acquisition ---------------------------------------------------------------------------------------------------------
    def _acquire(self, raw):
        """Wide search for the beacon pair. Returns the stream offset in Hz, or None.

        The averaged spectrum is turned into dB above its median; for every trial offset d both beacons must stand out at b + d (the CW
        beacon as a narrow line, the BPSK beacon as a lobe, hence a different smoothing). The offset whose weaker beacon is the strongest wins."""
        nper = 1 << 15
        df = self.fs / nper
        f, p = signal.welch(raw, fs=self.fs, nperseg=nper, return_onesided=False, detrend=False)
        p = np.fft.fftshift(p)
        p_db = 10 * np.log10(p / np.median(p) + 1e-12)
        names = list(self.chan)
        if len(names) == 1:
            return self._acquire_single(p_db, df, nper, names[0])
        z = []
        for name in names:
            kind = self.chan[name].beacon.kind
            w = 3 if kind == "cw" else max(3, int(700.0 / df))          # a line, or the main lobe of 400 Bd
            sm = np.convolve(p, np.ones(w) / w, mode="same")
            sm = 10 * np.log10(sm / np.median(sm) + 1e-12)
            if kind == "cw":                                              # keyed carrier: take the best of a few neighbouring bins
                sm = np.maximum.reduce([np.roll(sm, k) for k in (-1, 0, 1)])
            z.append(sm)
        margin = 40e3
        bs = [self.chan[n].b for n in names]
        d_bins = np.arange(int((-self.fs / 2 + margin - min(bs)) / df), int((self.fs / 2 - margin - max(bs)) / df))
        idx = [np.round(b / df).astype(int) + nper // 2 + d_bins for b in bs]
        score = np.minimum(z[0][idx[0]], z[1][idx[1]])
        k = int(np.argmax(score))
        if score[k] < 6.0:
            return None
        return float(d_bins[k] * df)

    def _acquire_single(self, p_db, df, nper, name):
        """One beacon only: the strongest line (or lobe) within +-single_range_hz of its nominal place."""
        ch = self.chan[name]
        w = 3 if ch.beacon.kind == "cw" else max(3, int(700.0 / df))
        p = 10 ** (p_db / 10.0)
        sm = 10 * np.log10(np.convolve(p, np.ones(w) / w, mode="same") / np.median(p) + 1e-12)
        lo = int(round((ch.b - self.single_range) / df)) + nper // 2
        hi = int(round((ch.b + self.single_range) / df)) + nper // 2
        lo, hi = max(lo, int(40e3 / df)), min(hi, nper - int(40e3 / df))
        if hi <= lo:
            return None
        k = lo + int(np.argmax(sm[lo:hi]))
        return float((k - nper // 2) * df - ch.b) if sm[k] >= 8.0 else None

    # -- tracking ------------------------------------------------------------------------------------------------------------
    def _track(self, x):
        out_parts = []
        pos = 0
        while pos < len(x):
            take = min(len(x) - pos, self.block - len(self._buf))
            seg = x[pos:pos + take]
            pos += take
            f0 = self.offset
            f1 = self.offset + self.rate * take / self.fs
            y = self.nco.mix(seg, -f0, -f1)                                # correction: remove the estimated offset
            self.offset = f1
            self._buf = np.concatenate([self._buf, y])
            out_parts.append(y)
            self.t_samples += take
            if len(self._buf) >= self.block:
                self._update(self._buf)
                self._buf = np.zeros(0, dtype=np.complex64)
        self.status.t = self.t_samples / self.fs
        self.status.offset_hz, self.status.rate_hz_s = self.offset, self.rate
        return np.concatenate(out_parts) if out_parts else x[:0]

    def _update(self, z):
        T = len(z) / self.fs
        resid, snrs = {}, {}
        for name, c in self.chan.items():
            y = c.feed(z)
            r, snr = _measure(y, c.fs_out, c.beacon.kind, self.search)
            snrs[name] = snr
            if r is not None and snr >= self.min_snr:
                resid[name] = r
        self.status.snr_db = {k: round(v, 1) for k, v in snrs.items()}
        now = self.t_samples / self.fs
        if len(resid) == 2 and abs(list(resid.values())[0] - list(resid.values())[1]) > 60.0:
            resid = {}                                                      # the two beacons disagree: at least one is not a beacon
        elif len(resid) == 1 and snrs[next(iter(resid))] < self.min_snr + 4.0:
            resid = {}                                                      # a single beacon has to be clearly there
        if resid:
            vals = np.array(list(resid.values()))
            r = float(vals.mean())
            # the sample clock scale from the two beacons (needs both)
            names = [c.beacon.name for c in self.chan.values()]
            if len(resid) == 2:
                spacing = self.chan[names[1]].b - self.chan[names[0]].b
                self.status.scale_ppm = 0.8 * self.status.scale_ppm + 0.2 * ((resid[names[1]] - resid[names[0]]) / spacing * 1e6)
            self.offset += self.alpha * r
            self.rate += self.beta * r / T
            self._recent.append(r)
            self._last_ok_t = now
            self.status.resid_hz = {k: round(v, 2) for k, v in resid.items()}
            if len(self._recent) >= 4:
                rms = float(np.sqrt(np.mean(np.square(list(self._recent)))))
                self.status.rms_resid_hz = rms
                self.status.state = LOCKED if rms < 4.0 else TRACKING
            self.status.note = ""
        else:
            self.status.resid_hz = {}
            self.rate *= 0.98                                               # coast, but let a stale drift rate fade out
            self.status.state = HOLDOVER
            self.status.note = "no beacon above the threshold"
            if now - self._last_ok_t > self.lost_s:
                self.status.state = ACQUIRING
                self.status.note = "beacons lost, searching again"
                self._raw, self._raw_n = [], 0
        self.history.append((now, self.offset))
