"""Glue: source -> beacon lock -> spectrum + demodulator, in a thread."""
import queue
import threading
import time

import numpy as np

from .demod import Demodulator, AUDIO_RATE
from .lock import BeaconTracker, ACQUIRING
from .monitor import Monitor, spectrum_power
from .plan import Config, PRESETS

SPAN_HZ = 300_000.0          # half-width of the spectrum shown around the centre
NFFT = 1 << 15


class Engine:
    def __init__(self, cfg: Config = None):
        self.cfg = cfg or Config()
        self.lock_enabled = True
        self.manual_offset_hz = 0.0
        self.span_hz = SPAN_HZ
        self.tracker = self._new_tracker()
        self.monitor = Monitor(self.cfg)
        self.tx = None
        self.tx_limits = None
        self.demod = Demodulator(self.cfg.sample_rate)
        self.tune_hz = 10_489_650_000.0
        self.mode = "usb"
        self.demod.tune(self.cfg.baseband(self.tune_hz))
        self.source = None
        self.thread = None
        self.stop_flag = threading.Event()
        self.lock = threading.Lock()
        self.spectrum_db = None
        self._spec_buf = np.zeros(0, dtype=np.complex64)
        self._spec_avg = None
        self._spec_t = 0.0
        self.audio_subs = []
        self.error = ""
        self.cpu = 0.0
        self.source_name = "-"

    # -- control -----------------------------------------------------------------------------------------------------------
    def start(self, source, name="source"):
        self.stop()
        self.source, self.source_name = source, name
        self.tracker = self._new_tracker()
        self.tune_hz = self.cfg.center_hz - 100e3 if abs(self.tune_hz - self.cfg.center_hz) > 1e6 else self.tune_hz
        self._spec_avg = None
        self.monitor.reset()
        self.error = ""
        self._make_tx(source)
        self.stop_flag.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _make_tx(self, source):
        """A transmitter exists only for a source that has a transmit path on the same device (the ADALM-Pluto)."""
        from .tx import PlutoTx, TxLimits
        self.tx = None
        if getattr(source, "sdr", None) is not None and hasattr(source.sdr, "tx"):
            try:
                self.tx = PlutoTx(self.cfg, source.sdr, self._lock_info, self.tx_limits or TxLimits())
                self.tx.start()
            except ValueError as e:
                self.error = f"transmitter not available: {e}"

    def _lock_info(self):
        st = self.tracker.status
        return {"state": st.state, "scale_ppm": st.scale_ppm, "beacons": len(self.cfg.beacons) if self.lock_enabled else 0}

    def stop(self):
        self.stop_flag.set()
        if self.thread:
            self.thread.join(timeout=5)
        if self.tx:
            self.tx.close()
            self.tx = None
        if self.source:
            self.source.close()
        self.source = self.thread = None

    def tune(self, freq_hz=None, mode=None):
        with self.lock:
            if freq_hz is not None:
                self.tune_hz = float(freq_hz)
            if mode is not None:
                self.mode = mode
                self.demod.set_mode(mode)

    def _new_tracker(self):
        return BeaconTracker(self.cfg, enabled=self.lock_enabled, manual_offset_hz=self.manual_offset_hz)

    def relock(self):
        with self.lock:
            self.tracker = self._new_tracker()

    def set_lock(self, enabled=None, manual_offset_hz=None):
        """Beacon lock on/off and the fixed offset (Hz) used while it is off or when there are no beacons."""
        with self.lock:
            if manual_offset_hz is not None:
                self.manual_offset_hz = float(manual_offset_hz)
                self.tracker.set_manual_offset(self.manual_offset_hz)
            if enabled is not None:
                self.lock_enabled = bool(enabled)
                self.tracker.set_enabled(self.lock_enabled)

    def subscribe(self):
        q = queue.Queue(maxsize=100)
        self.audio_subs.append(q)
        return q

    def unsubscribe(self, q):
        if q in self.audio_subs:
            self.audio_subs.remove(q)

    # -- worker ------------------------------------------------------------------------------------------------------------
    def _run(self):
        busy, wall0 = 0.0, time.monotonic()
        try:
            while not self.stop_flag.is_set():
                x = self.source.read()
                if x is None:
                    break
                t0 = time.perf_counter()
                with self.lock:
                    z = self.tracker.feed(x)
                    b = self.cfg.baseband(self.tune_hz)
                    self.demod.tune(b, self.tracker.residual_at(b))
                    audio = self.demod.process(z) if len(z) else np.zeros(0, dtype=np.float32)
                if self.tx:
                    self.tx.feed_rx(z)
                self._spectrum(z)
                pcm = (audio * 32767).astype(np.int16).tobytes()
                for q in list(self.audio_subs):
                    try:
                        q.put_nowait(pcm)
                    except queue.Full:
                        pass
                busy += time.perf_counter() - t0
                wall = time.monotonic() - wall0
                if wall > 2:
                    self.cpu, busy, wall0 = busy / wall, 0.0, time.monotonic()
        except Exception as e:                      # surfaces in the UI instead of dying silently
            self.error = f"{type(e).__name__}: {e}"

    def _spectrum(self, z):
        if len(z) == 0:
            return
        self._spec_buf = np.concatenate([self._spec_buf, z])[-NFFT * 4:]
        now = time.monotonic()
        if now - self._spec_t < 0.2 or len(self._spec_buf) < NFFT:
            return
        self._spec_t = now
        seg = self._spec_buf[-NFFT * 4:]
        p = spectrum_power(seg, NFFT, 4)
        df = self.cfg.sample_rate / NFFT
        span = min(self.span_hz, self.cfg.sample_rate / 2 - 50e3)
        lo = int(NFFT / 2 - span / df)
        hi = int(NFFT / 2 + span / df)
        self.monitor.update(p[lo:hi], df, span, now, self.tx.own_downlink_hz() if self.tx else None)
        db = 10 * np.log10(p[lo:hi] / np.median(p) + 1e-12)
        npts = 1200
        edges = np.linspace(0, len(db), npts + 1).astype(int)
        pooled = np.array([db[a:b].max() for a, b in zip(edges[:-1], edges[1:])])
        self._spec_avg = pooled if self._spec_avg is None else 0.5 * self._spec_avg + 0.5 * pooled
        self.spectrum_db = self._spec_avg

    # -- state -------------------------------------------------------------------------------------------------------------
    def state(self):
        with self.lock:
            st = self.tracker.status
            hist = list(self.tracker.history)
        if len(hist) > 300:
            hist = hist[:: len(hist) // 300 + 1]
        c = self.cfg
        return {
            "source": self.source_name, "error": self.error, "cpu": round(self.cpu, 2),
            "lock": {"state": st.state, "offset_hz": round(st.offset_hz, 1), "rate_hz_s": round(st.rate_hz_s, 2),
                     "scale_ppm": round(st.scale_ppm, 2), "snr_db": st.snr_db, "resid_hz": st.resid_hz,
                     "rms_resid_hz": None if st.rms_resid_hz != st.rms_resid_hz else round(st.rms_resid_hz, 2),
                     "note": st.note, "t": round(st.t, 1)},
            "history": [[round(t, 1), round(o, 1)] for t, o in hist],
            "tune_hz": self.tune_hz, "mode": self.mode,
            "center_hz": c.center_hz, "span_hz": min(self.span_hz, c.sample_rate / 2 - 50e3), "lock_enabled": self.lock_enabled,
            "manual_offset_hz": self.manual_offset_hz, "presets": PRESETS, "lnb_lo_hz": c.lnb_lo_hz, "tuner_hz": c.tuner_hz,
            "beacons": [{"name": b.name, "freq_hz": b.freq_hz, "kind": b.kind} for b in c.beacons],
            "spectrum": None if self.spectrum_db is None else [round(float(v), 1) for v in self.spectrum_db],
            "monitor": self.monitor.snapshot(), "tx": self.tx.state() if self.tx else None,
            "audio_rate": AUDIO_RATE,
        }
