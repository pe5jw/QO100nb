"""Band monitor: the signals on the transponder, what is free, and where your own signal sits, from the beacon-corrected spectrum.

No internet needed: it works on the same stream as the waterfall. Signals are found as runs of bins above the noise floor, runs that are
close together are merged (a voice signal is one signal, not a dozen), and a signal that falls silent stays in the list for a while
(`expire_s`) so a station that pauses between over does not make its slot look free.
"""
import numpy as np

from .plan import DOWNLINK_MIN_HZ, DOWNLINK_MAX_HZ, UP_DOWN_OFFSET_HZ

NFFT = 1 << 15


def spectrum_power(seg, nfft=NFFT, navg=4):
    """Averaged, fft-shifted linear power spectrum of up to `navg` consecutive Hann-windowed blocks at the end of `seg`."""
    w = np.hanning(nfft).astype(np.float32)
    acc = np.zeros(nfft, dtype=np.float64)
    k = 0
    for i in range(navg):
        a = i * nfft
        if len(seg) >= a + nfft:
            acc += np.abs(np.fft.fft(seg[a:a + nfft] * w)) ** 2
            k += 1
    return np.fft.fftshift(acc / max(k, 1))


def in_transponder(freq_hz):
    return DOWNLINK_MIN_HZ - 5e3 <= freq_hz <= DOWNLINK_MAX_HZ + 5e3


class Monitor:
    def __init__(self, cfg, threshold_db=7.0, merge_hz=700.0, guard_hz=400.0, min_slot_hz=3000.0, expire_s=12.0, alpha=0.2):
        self.cfg = cfg
        self.threshold_db, self.merge_hz, self.guard_hz = threshold_db, merge_hz, guard_hz
        self.min_slot_hz, self.expire_s, self.alpha = min_slot_hz, expire_s, alpha
        self.reset()

    def reset(self):
        self._avg = None
        self._sigs = []
        self._snap = {"signals": [], "slots": [], "floor_db": None, "own_vs_beacon_db": None, "window": None}

    # -- detection ---------------------------------------------------------------------------------------------------------
    def _runs(self, avg, floor, df):
        mask = avg > floor * 10 ** (self.threshold_db / 10.0)
        idx = np.flatnonzero(mask)
        if len(idx) == 0:
            return []
        gap = max(1, int(self.merge_hz / df))
        runs, a, b = [], idx[0], idx[0]
        for i in idx[1:]:
            if i - b <= gap:
                b = i
            else:
                runs.append((a, b))
                a = b = i
        runs.append((a, b))
        return [(a, b) for a, b in runs if b - a >= 1]

    def update(self, p, df, span_hz, now, own_hz=None):
        """p: linear power over [centre - span, centre + span), bin width df (Hz). Updates the snapshot."""
        p = np.asarray(p, dtype=np.float64)
        self._avg = p.copy() if self._avg is None or len(self._avg) != len(p) else (1 - self.alpha) * self._avg + self.alpha * p
        avg = self._avg
        floor = float(np.median(avg))
        f_lo = self.cfg.center_hz - span_hz
        beacons = [(b.name, b.freq_hz) for b in self.cfg.beacons]
        found = []
        for a, b in self._runs(avg, floor, df):
            seg = avg[a:b + 1]
            k = int(np.argmax(seg))
            peak_f = f_lo + (a + k + 0.5) * df
            lo, hi = f_lo + a * df, f_lo + (b + 1) * df
            power = float(np.sum(seg - floor))
            found.append({"f_hz": peak_f, "lo_hz": lo, "hi_hz": hi, "bw_hz": hi - lo,
                          "peak_db": 10 * np.log10(float(seg[k]) / floor), "power_db": 10 * np.log10(max(power, 1e-12) / floor),
                          "last": now})
        # keep recently seen signals that are silent now; a new detection replaces the old entry it overlaps
        kept = [s for s in self._sigs if now - s["last"] <= self.expire_s
                and not any(n["lo_hz"] - 300 < s["hi_hz"] and s["lo_hz"] < n["hi_hz"] + 300 for n in found)]
        self._sigs = sorted(found + kept, key=lambda s: s["f_hz"])
        out = []
        for s in self._sigs:
            bw = s["bw_hz"]
            kind = "carrier" if bw < 350 else ("ssb" if bw <= 3600 else "wide")
            name = next((n for n, f in beacons if abs(s["f_hz"] - f) < 700), None)
            own = own_hz is not None and (s["lo_hz"] - 500 <= own_hz <= s["hi_hz"] + 500)
            out.append({"f_hz": round(s["f_hz"], 1), "lo_hz": round(s["lo_hz"], 1), "hi_hz": round(s["hi_hz"], 1), "bw_hz": round(bw, 0),
                        "peak_db": round(s["peak_db"], 1), "power_db": round(s["power_db"], 1), "kind": "beacon" if name else kind,
                        "beacon": name, "own": bool(own), "age_s": round(now - s["last"], 1)})
        # own signal against the beacons ("your downlink must not be stronger than the beacons")
        bp = [s["power_db"] for s in out if s["beacon"]]
        op = [s["power_db"] for s in out if s["own"] and not s["beacon"]]
        rel = round(max(op) - min(bp), 1) if bp and op else None
        # free slots inside the transponder (or the whole picture on another band)
        lo_w, hi_w = f_lo, self.cfg.center_hz + span_hz
        if in_transponder(self.cfg.center_hz):
            lo_w, hi_w = max(lo_w, DOWNLINK_MIN_HZ), min(hi_w, DOWNLINK_MAX_HZ)
        busy = sorted((s["lo_hz"] - self.guard_hz, s["hi_hz"] + self.guard_hz) for s in out)
        slots, cur = [], lo_w
        for a, b in busy + [(hi_w, hi_w)]:
            if a - cur >= self.min_slot_hz:
                slots.append({"start_hz": round(cur, 1), "width_hz": round(a - cur, 0), "dial_hz": round(cur, 1)})
            cur = max(cur, b)
        uplink = in_transponder(self.cfg.center_hz)
        for s in slots:
            s["uplink_hz"] = round(s["dial_hz"] - UP_DOWN_OFFSET_HZ, 1) if uplink else None
        self._snap = {"signals": out, "slots": slots, "floor_db": round(10 * np.log10(floor + 1e-30), 1), "own_vs_beacon_db": rel,
                      "window": [lo_w, hi_w]}

    def snapshot(self):
        return self._snap
