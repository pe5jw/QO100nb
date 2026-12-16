"""ADALM-Pluto transmitter for the QO-100 NB uplink, with drift correction from the beacon lock.

Signal: USB, made on the host. Audio (48 kHz) -> complex band-pass (300..2700 Hz, one sideband) -> envelope limiter -> x5 -> x10 -> NCO ->
Pluto TX at the same 2.4 MS/s as the receiver. The Pluto's LO sits 200 kHz *below* the transponder (2399.800 MHz), so its LO leakage and its
mirror image fall outside the uplink passband; the signal is a few hundred kHz up in the baseband.

Drift correction, two parts:

1. **Feed-forward from the beacons.** RX and TX of the Pluto share one crystal. The two-beacon spacing gives that crystal's error (`scale_ppm`),
   and 1 ppm is 2.4 kHz at 2.4 GHz. The TX LO is set from it at PTT-on, and later changes of the estimate are applied in the NCO (phase continuous,
   no LO retune while transmitting).
2. **Feedback from your own downlink** (tune tone only; speech has nothing to lock on): the tone is measured in the beacon-corrected stream and a
   slow integrator trims the NCO (docs/TX-LOOP.md). During speech the last trim is held.

Safety, all enforced here and not only in the UI: the transmitter must be armed (it disarms by itself after 10 minutes without use), the beacon lock
must be LOCKED on two beacons (a few seconds of holdover are tolerated), the whole signal must stay inside the frequency window, the hardware
attenuation cannot go above a ceiling, tune and two-tone are limited to 30 s, a transmission to 3 minutes, and a missing microphone stream releases the PTT.
Nothing in here has been tried on a real Pluto yet (see the README).
"""
import threading
import time
from dataclasses import dataclass

import numpy as np
from scipy import signal

from .dsp import Decimator, Nco, parabolic_peak
from .plan import Config, UP_DOWN_OFFSET_HZ, UPLINK_MAX_HZ, UPLINK_MIN_HZ

AUDIO_RATE = 48000
BLOCK = 2400                      # audio samples per block: 50 ms
VOICE_TOP_HZ = 2800.0             # the signal is taken to occupy dial .. dial + 2.8 kHz
GAIN_MIN_DB = -89.75              # Pluto TX attenuation limits
MODES = ("tune", "twotone", "mic")
TUNE_TONE_HZ = 1000.0


@dataclass
class TxLimits:
    min_hz: float = 2_400_050_000.0          # lowest signal edge
    max_hz: float = 2_400_300_000.0          # highest signal edge
    max_gain_db: float = -10.0               # hardware ceiling; 0 dB is full output
    tune_s: float = 30.0
    tot_s: float = 180.0
    trim_max_hz: float = 3000.0
    holdover_s: float = 10.0
    arm_s: float = 600.0

    def __post_init__(self):
        self.min_hz = max(self.min_hz, float(UPLINK_MIN_HZ))
        self.max_hz = min(self.max_hz, float(UPLINK_MAX_HZ))
        self.max_gain_db = min(0.0, self.max_gain_db)


class SsbChain:
    """Real audio at 48 kHz -> analytic USB signal (300..2700 Hz above zero), streaming, with an envelope limiter."""

    def __init__(self, limit=0.7):
        n = 301
        lp = signal.firwin(n, 1200.0, window=("kaiser", 7.0), fs=AUDIO_RATE)
        k = np.arange(n) - (n - 1) / 2
        self.h = (lp * np.exp(2j * np.pi * 1500.0 * k / AUDIO_RATE)).astype(np.complex64)
        self.zi = np.zeros(n - 1, dtype=np.complex64)
        self.limit = limit

    def process(self, audio):
        y, self.zi = signal.lfilter(self.h, 1.0, audio.astype(np.complex64), zi=self.zi)
        env = np.abs(y)
        y = y * np.minimum(1.0, self.limit / (env + 1e-9))
        return y.astype(np.complex64)


class Interp:
    """Streaming polyphase interpolator by `up` (low-pass `cut` of the input Nyquist)."""

    def __init__(self, up, per_phase, cut):
        self.up = up
        h = signal.firwin(up * per_phase, cut / up, window=("kaiser", 7.0)) * up
        self.taps = [h[k::up].astype(np.float32) for k in range(up)]
        self.zi = [np.zeros(len(t) - 1, dtype=np.complex64) for t in self.taps]

    def process(self, x):
        out = np.empty((len(x), self.up), dtype=np.complex64)
        for k, t in enumerate(self.taps):
            out[:, k], self.zi[k] = signal.lfilter(t, 1.0, x, zi=self.zi[k])
        return out.reshape(-1)


class TxTrim:
    """Integrator on the measured error of the own tone: trim <- trim - g*err, clipped. Slow on purpose (about 1 s of delay in the loop)."""

    def __init__(self, gain=0.25, limit_hz=3000.0, max_err_hz=2500.0, min_snr_db=12.0):
        self.gain, self.limit, self.max_err, self.min_snr = gain, limit_hz, max_err_hz, min_snr_db
        self.trim = 0.0
        self.saturated = False

    def update(self, err_hz, snr_db):
        if snr_db < self.min_snr or abs(err_hz) > self.max_err:
            return self.trim
        t = self.trim - self.gain * err_hz
        self.saturated = abs(t) > self.limit
        self.trim = float(np.clip(t, -self.limit, self.limit))
        return self.trim


class OwnCarrierMeter:
    """Finds the own tone in the corrected stream near its expected baseband frequency; returns (error Hz, SNR dB) every 0.5 s."""

    def __init__(self, fs, block_s=0.5, search_hz=2500.0):
        self.fs, self.block_s, self.search = fs, block_s, search_hz
        self.expected = None
        self.reset()

    def reset(self):
        self.nco = Nco(self.fs)
        self.dec = Decimator([8, 12])
        self.rate = self.fs / self.dec.total
        self.buf = np.zeros(0, dtype=np.complex64)

    def set_expected(self, baseband_hz):
        if self.expected != baseband_hz:
            self.expected = baseband_hz
            self.reset()

    def feed(self, z):
        if self.expected is None or len(z) == 0:
            return []
        self.buf = np.concatenate([self.buf, self.dec.process(self.nco.mix(z, -self.expected))])
        n = int(self.block_s * self.rate)
        out = []
        while len(self.buf) >= n:
            blk, self.buf = self.buf[:n], self.buf[n:]
            nfft = 1 << 15
            sp = np.abs(np.fft.fftshift(np.fft.fft(blk * np.hanning(n), nfft))) ** 2
            f = (np.arange(nfft) - nfft / 2) * self.rate / nfft
            near = np.abs(f) <= self.search
            k = int(np.flatnonzero(near)[np.argmax(sp[near])])
            far = (np.abs(f) > self.search) & (np.abs(f) < 10_000)
            snr = 10 * np.log10(sp[k] / (np.median(sp[far]) + 1e-30))
            out.append((float((parabolic_peak(np.sqrt(sp), k) - nfft / 2) * self.rate / nfft), float(snr)))
        return out


class PlutoTx:
    def __init__(self, cfg: Config, sdr, lock_info, limits: TxLimits = None):
        """sdr: the same adi.Pluto object the receiver uses. lock_info(): {"state", "scale_ppm", "beacons"}."""
        if abs(cfg.sample_rate - AUDIO_RATE * 50) > 1:
            raise ValueError("the transmitter needs a sample rate of 2.4 MS/s (50 x 48 kHz)")
        self.cfg, self.sdr, self.lock_info = cfg, sdr, lock_info
        self.limits = limits or TxLimits()
        self.armed, self.armed_until = False, 0.0
        self.keyed = False
        self.mode = "tune"
        self.dial_hz = 2_400_150_000.0
        self.gain_db = -60.0
        self.mic_gain = 1.0
        self.msg = "disarmed"
        self.lo_set = 0
        self.eps = 0.0
        self.trim = TxTrim(limit_hz=self.limits.trim_max_hz)
        self.meas = None
        self._hw = threading.RLock()
        self._abuf = np.zeros(0, dtype=np.float32)
        self._alock = threading.Lock()
        self._last_audio = 0.0
        self._last_locked = 0.0
        self._t_key = 0.0
        self._ph = 0.0
        self._ssb, self._i1, self._i2 = SsbChain(), Interp(5, 12, 0.83), Interp(10, 8, 0.5)
        self._nco, self._f_prev = Nco(cfg.sample_rate), 0.0
        self._meter = OwnCarrierMeter(cfg.sample_rate)
        self._stop = threading.Event()
        self._thread = None

    # -- frequencies -------------------------------------------------------------------------------------------------------
    def lo_nominal(self):
        return float(UPLINK_MIN_HZ - 200_000) if UPLINK_MIN_HZ - 50_000 <= self.dial_hz <= UPLINK_MAX_HZ else self.dial_hz - 300_000.0

    def own_downlink_hz(self):
        return self.dial_hz + UP_DOWN_OFFSET_HZ + self.trim.trim if self.keyed else None

    def _bb(self, eps):
        """Baseband frequency of audio-zero. The crystal runs fast by -eps, so the true LO is lo_set*(1-eps) and the DAC clock scales the baseband."""
        lo_true = self.lo_set * (1.0 - eps)
        return (self.dial_hz + self.trim.trim - lo_true) * (1.0 + eps)

    # -- control -----------------------------------------------------------------------------------------------------------
    def _touch(self):
        self.armed_until = time.monotonic() + self.limits.arm_s

    def arm(self, on):
        self.armed = bool(on)
        if on:
            self._touch()
            self.msg = "armed"
        else:
            self.unkey("disarmed")

    def configure(self, dial_hz=None, mode=None, gain_db=None, mic_gain=None):
        if mode is not None and mode not in MODES:
            raise ValueError("mode must be tune, twotone or mic")
        if gain_db is not None and not (GAIN_MIN_DB <= gain_db <= self.limits.max_gain_db):
            raise ValueError(f"gain must be between {GAIN_MIN_DB} and {self.limits.max_gain_db} dB (ceiling)")
        if dial_hz is not None:
            if self.keyed:
                raise ValueError("release the PTT before changing the frequency")
            if not (self.limits.min_hz <= dial_hz and dial_hz + VOICE_TOP_HZ <= self.limits.max_hz):
                raise ValueError(f"signal must stay inside {self.limits.min_hz / 1e6:.4f} .. {self.limits.max_hz / 1e6:.4f} MHz")
            self.dial_hz = float(dial_hz)
            self.trim = TxTrim(limit_hz=self.limits.trim_max_hz)
        if mode is not None:
            if self.keyed and mode != self.mode:
                raise ValueError("release the PTT before changing the mode")
            self.mode = mode
        if gain_db is not None:
            self.gain_db = float(gain_db)
            if self.keyed:
                self._set(tx_hardwaregain_chan0=self.gain_db)
        if mic_gain is not None:
            self.mic_gain = float(np.clip(mic_gain, 0.0, 4.0))
        if self.armed:
            self._touch()

    def _lock_problem(self, now, on_key):
        info = self.lock_info()
        if info.get("beacons") != 2:
            return "the beacon lock needs two beacons"
        if info["state"] == "LOCKED":
            self._last_locked = now
            self.eps = float(info["scale_ppm"]) * 1e-6
            return ""
        if on_key:
            return f"beacon lock is {info['state']}, wait for LOCKED"
        if info["state"] == "HOLDOVER" and now - self._last_locked <= self.limits.holdover_s:
            return ""
        if info["state"] == "TRACKING" and now - self._last_locked <= self.limits.holdover_s:
            return ""
        return f"beacon lock lost ({info['state']})"

    def key(self, on):
        if not on:
            self.unkey("released")
            return
        now = time.monotonic()
        if not self.armed or now > self.armed_until:
            self.armed = False
            raise PermissionError("the transmitter is not armed")
        if self.keyed:
            return
        why = self._lock_problem(now, True)
        if why:
            raise PermissionError(why)
        if self.dial_hz + self.trim.trim < self.limits.min_hz or self.dial_hz + self.trim.trim + VOICE_TOP_HZ > self.limits.max_hz:
            raise PermissionError("outside the frequency window")
        self.lo_set = int(round(self.lo_nominal() * (1.0 + self.eps)))
        with self._hw:
            self._set(tx_lo=self.lo_set)
            try:
                self.lo_set = int(self.sdr.tx_lo)                # the synthesiser rounds; use what it really got
            except Exception:
                pass
            self._set(tx_cyclic_buffer=False, tx_rf_bandwidth=1_500_000)
            self._set(tx_hardwaregain_chan0=self.gain_db)
        self._ssb, self._i1, self._i2 = SsbChain(), Interp(5, 12, 0.83), Interp(10, 8, 0.5)
        self._nco, self._f_prev, self._ph = Nco(self.cfg.sample_rate), self._bb(self.eps), 0.0
        self._meter = OwnCarrierMeter(self.cfg.sample_rate)
        self.meas = None
        self._t_key = self._last_audio = now
        with self._alock:
            self._abuf = np.zeros(0, dtype=np.float32)
        self.keyed = True
        self.msg = "transmitting"

    def unkey(self, why="released"):
        was = self.keyed
        self.keyed = False
        self.msg = why
        if was or self.armed:
            with self._hw:
                try:
                    self.sdr.tx(np.zeros(BLOCK * 50, dtype=np.complex128))
                    self._set(tx_hardwaregain_chan0=GAIN_MIN_DB)
                    self.sdr.tx_destroy_buffer()
                except Exception:
                    pass

    def _set(self, **kw):
        for k, v in kw.items():
            try:
                setattr(self.sdr, k, v)
            except Exception as e:
                raise OSError(f"Pluto refused {k}: {e}") from e

    def push_audio(self, pcm: bytes):
        a = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        with self._alock:
            self._abuf = np.concatenate([self._abuf, a])[-AUDIO_RATE:]
        self._last_audio = time.monotonic()

    # -- signal ------------------------------------------------------------------------------------------------------------
    def _audio_block(self):
        t = (np.arange(BLOCK) + self._ph) / AUDIO_RATE
        if self.mode == "tune":
            x = 0.6 * np.sin(2 * np.pi * TUNE_TONE_HZ * t)
        elif self.mode == "twotone":
            x = 0.35 * (np.sin(2 * np.pi * 700.0 * t) + np.sin(2 * np.pi * 1900.0 * t))
        else:
            with self._alock:
                x = self._abuf[:BLOCK]
                self._abuf = self._abuf[BLOCK:]
            x = np.pad(x, (0, BLOCK - len(x))) * self.mic_gain
        self._ph += BLOCK
        return np.clip(x, -1.0, 1.0).astype(np.float32)

    def step(self):
        """Make and send one 50 ms block. Returns False when nothing was sent (not keyed, or a safety limit released the PTT)."""
        if not self.keyed:
            return False
        now = time.monotonic()
        limit = self.limits.tot_s if self.mode == "mic" else self.limits.tune_s
        why = ""
        if not self.armed or now > self.armed_until:
            why = "disarmed"
        elif now - self._t_key > limit:
            why = "time limit reached"
        elif self.mode == "mic" and now - self._last_audio > 5.0:
            why = "no microphone audio"
        elif self.dial_hz + self.trim.trim < self.limits.min_hz or self.dial_hz + self.trim.trim + VOICE_TOP_HZ > self.limits.max_hz:
            why = "trim would leave the frequency window"
        else:
            why = self._lock_problem(now, False)
        if why:
            self.unkey(why)
            return False
        self._touch()
        y = self._i2.process(self._i1.process(self._ssb.process(self._audio_block())))
        f_now = self._bb(self.eps)
        iq = self._nco.mix(y, self._f_prev, f_now)
        self._f_prev = f_now
        with self._hw:
            self.sdr.tx((iq.astype(np.complex128) * (2 ** 14)))
        return True

    def feed_rx(self, z):
        """Called with every block of the beacon-corrected stream; measures the own tune tone and trims."""
        if not (self.keyed and self.mode == "tune") or time.monotonic() - self._t_key < 1.5:
            if self._meter.expected is not None:
                self._meter.expected = None
            return
        self._meter.set_expected(self.dial_hz + UP_DOWN_OFFSET_HZ + TUNE_TONE_HZ - self.cfg.center_hz)
        for err, snr in self._meter.feed(z):
            self.meas = {"err_hz": round(err, 1), "snr_db": round(snr, 1)}
            self.trim.update(err, snr)
            if self.trim.saturated:
                self.unkey("trim limit reached")

    # -- thread ------------------------------------------------------------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                if not self.step():
                    time.sleep(0.02)
                else:
                    time.sleep(0.04)                # the blocking tx() call sets the real pace; this only stops a spin
            except Exception as e:
                self.unkey(f"error: {e}")
                time.sleep(0.2)

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self.armed = False
        self.unkey("closed")

    def state(self):
        now = time.monotonic()
        return {"armed": self.armed and now <= self.armed_until, "keyed": self.keyed, "mode": self.mode, "msg": self.msg,
                "dial_hz": self.dial_hz, "down_hz": self.dial_hz + UP_DOWN_OFFSET_HZ, "gain_db": self.gain_db, "mic_gain": self.mic_gain,
                "trim_hz": round(self.trim.trim, 1), "scale_ppm": round(self.eps * 1e6, 2), "lo_hz": self.lo_set, "meas": self.meas,
                "elapsed_s": round(now - self._t_key, 1) if self.keyed else 0.0,
                "limits": {"min_hz": self.limits.min_hz, "max_hz": self.limits.max_hz, "max_gain_db": self.limits.max_gain_db,
                           "min_gain_db": GAIN_MIN_DB, "tune_s": self.limits.tune_s, "tot_s": self.limits.tot_s}}
