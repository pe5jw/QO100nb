import numpy as np
import pytest

from qo100nb.demod import Demodulator
from qo100nb.lock import BeaconTracker, LOCKED
from qo100nb.plan import Config
from qo100nb.sim import SimSource


def run(sim, trk, seconds, demod=None, f_carrier=None):
    ts, est, audio = [], [], []
    for _ in range(int(seconds * 10)):
        z = trk.feed(sim.read())
        ts.append(trk.status.t)
        est.append(trk.status.offset_hz)
        if demod is not None:
            b = trk.cfg.baseband(f_carrier)
            demod.tune(b, trk.residual_at(b))
            audio.append(demod.process(z))
    return np.array(ts), np.array(est), audio


def test_lock_follows_lnb_drift():
    cfg = Config()
    sim = SimSource(cfg, offset_hz=150e3, thermal_hz=-3000.0, ppm=-18.0)
    trk = BeaconTracker(cfg)
    ts, est, _ = run(sim, trk, 60)
    truth = np.array([sim.true_offset_at(t) for t in ts])
    err = (est - truth)[ts > 20]
    assert trk.status.state == LOCKED
    assert np.sqrt(np.mean(err ** 2)) < 2.0 and np.abs(err).max() < 5.0
    assert abs(trk.status.scale_ppm - (-18.0)) < 1.0


@pytest.mark.parametrize("offset", [-400e3, 0.0, 380e3])
def test_acquires_any_lnb_offset(offset):
    cfg = Config()
    sim = SimSource(cfg, offset_hz=offset, thermal_hz=0.0, walk_hz=0.0)
    trk = BeaconTracker(cfg)
    ts, est, _ = run(sim, trk, 25)
    assert trk.status.state == LOCKED
    assert abs(est[-1] - sim.true_offset_at(ts[-1])) < 3.0


def test_corrected_audio_stays_on_pitch():
    """A 1 kHz tone sent as USB carrier+1 kHz must stay at 1000 Hz at the demodulator output while the LNB drifts 70 Hz/s."""
    cfg = Config()
    sim = SimSource(cfg, offset_hz=150e3, thermal_hz=-3000.0, ppm=-18.0, seed=3)
    trk = BeaconTracker(cfg)
    demod = Demodulator(cfg.sample_rate, "usb")
    ts, est, audio = run(sim, trk, 40, demod, 10_489_650_000.0)
    a = np.concatenate(audio[250:])                       # last 15 s
    seg = a[: 48000 * 12].reshape(-1, 48000)              # 1 s pieces
    freqs = []
    for s in seg:
        spec = np.abs(np.fft.rfft(s * np.hanning(len(s)), 1 << 17))
        k = np.argmax(spec[(np.arange(len(spec)) * 48000 / (1 << 17)) > 600][:])  # strongest line above 600 Hz
        offs = np.where(np.arange(len(spec)) * 48000 / (1 << 17) > 600)[0][0]
        freqs.append((k + offs) * 48000 / (1 << 17))
    freqs = np.array(freqs)
    assert np.all(np.abs(freqs - 1000.0) < 3.5), freqs


def test_holdover_and_recovery():
    cfg = Config()
    sim = SimSource(cfg, offset_hz=100e3, thermal_hz=-1500.0, walk_hz=0.2)
    trk = BeaconTracker(cfg)
    run(sim, trk, 25)
    assert trk.status.state == LOCKED
    # beacons vanish for 8 s (noise only) - the lock must coast, not run away
    keep = (sim.cw_b, sim.bpsk_b)
    sim.cw_b, sim.bpsk_b = 1e6 + 0.0, 1.1e6 - 3.0            # out of the 2.4 MS/s band's useful region: gone
    ts, est, _ = run(sim, trk, 8)
    assert trk.status.state in ("HOLDOVER", "TRACKING")
    assert abs(est[-1] - sim.true_offset_at(ts[-1])) < 100.0
    sim.cw_b, sim.bpsk_b = keep
    ts, est, _ = run(sim, trk, 15)
    assert trk.status.state == LOCKED
    assert abs(est[-1] - sim.true_offset_at(ts[-1])) < 5.0


def _tone_hz(z, fs, search=(-200e3, 200e3)):
    spec = np.abs(np.fft.fftshift(np.fft.fft(z[: 1 << 18] * np.hanning(1 << 18))))
    f = np.fft.fftshift(np.fft.fftfreq(1 << 18, 1 / fs))
    m = (f > search[0]) & (f < search[1])
    return f[m][np.argmax(spec[m])]


def test_no_beacons_is_a_plain_offset():
    """13 cm direct: no beacons configured, lock is OFF and only the fixed offset is removed."""
    from qo100nb.lock import OFF
    cfg = Config(center_hz=2_400_250_000.0, lnb_lo_hz=0.0, beacons=())
    sim = SimSource(cfg, offset_hz=3000.0, thermal_hz=0.0, walk_hz=0.0, ppm=0.0)
    trk = BeaconTracker(cfg, manual_offset_hz=3000.0)
    z = np.concatenate([trk.feed(sim.read()) for _ in range(3)])
    assert trk.status.state == OFF and trk.status.note == "no beacons configured"
    assert abs(_tone_hz(z, cfg.sample_rate) - (-100e3 + 1000.0)) < 20.0          # the test carrier+1 kHz tone, back on its nominal place


def test_lock_off_and_on_again():
    from qo100nb.lock import OFF
    cfg = Config()
    sim = SimSource(cfg, offset_hz=60e3, thermal_hz=0.0, walk_hz=0.0, ppm=0.0)
    trk = BeaconTracker(cfg)
    run(sim, trk, 20)
    assert trk.status.state == LOCKED
    trk.set_enabled(False)
    run(sim, trk, 2)
    assert trk.status.state == OFF
    trk.set_enabled(True)
    ts, est, _ = run(sim, trk, 20)
    assert trk.status.state == LOCKED and abs(est[-1] - sim.true_offset_at(ts[-1])) < 3.0


def test_single_beacon_lock():
    base = Config()
    cfg = Config(beacons=(base.beacons[0],))
    sim = SimSource(cfg, offset_hz=40e3, thermal_hz=-800.0, walk_hz=0.2, ppm=0.0)
    trk = BeaconTracker(cfg)
    ts, est, _ = run(sim, trk, 40)
    assert trk.status.state == LOCKED
    assert abs(est[-1] - sim.true_offset_at(ts[-1])) < 4.0
