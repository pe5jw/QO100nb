import numpy as np
import pytest

from qo100nb import app as appmod
from qo100nb.plan import Config
from qo100nb.tx import GAIN_MIN_DB, OwnCarrierMeter, PlutoTx, TxLimits, TxTrim
from qo100nb.dsp import parabolic_peak

FS = 2_400_000.0


class FakePluto:
    def __init__(self):
        self.sent, self.destroyed = [], 0
        self.tx_hardwaregain_chan0 = -89.75

    def tx(self, data):
        self.sent.append(np.asarray(data))

    def tx_destroy_buffer(self):
        self.destroyed += 1


def make(state="LOCKED", ppm=-18.0, beacons=2, **lim):
    info = {"state": state, "scale_ppm": ppm, "beacons": beacons}
    sdr = FakePluto()
    tx = PlutoTx(Config(), sdr, lambda: dict(info), TxLimits(**lim))
    return tx, sdr, info


def go(tx, mode="tune", dial=2_400_100_000.0, gain=-50.0):
    tx.arm(True)
    tx.configure(dial_hz=dial, mode=mode, gain_db=gain)
    tx.key(True)


def spectrum_peak(x, lo, hi):
    w = np.hanning(len(x))
    s = np.abs(np.fft.fftshift(np.fft.fft(x * w, 1 << 20)))
    f = (np.arange(len(s)) - len(s) / 2) * FS / len(s)
    m = (f > lo) & (f < hi)
    k = int(np.flatnonzero(m)[np.argmax(s[m])])
    return float(parabolic_peak(s, k) - len(s) / 2) * FS / len(s), s, f


def test_refusals():
    tx, sdr, info = make()
    with pytest.raises(PermissionError, match="not armed"):
        tx.key(True)
    tx.arm(True)
    with pytest.raises(ValueError, match="ceiling"):
        tx.configure(gain_db=-5.0)
    with pytest.raises(ValueError, match="inside"):
        tx.configure(dial_hz=2_400_400_000.0)
    with pytest.raises(ValueError, match="inside"):
        tx.configure(dial_hz=2_400_298_000.0)              # the voice band would stick out of the window
    with pytest.raises(ValueError, match="inside"):
        tx.configure(dial_hz=2_399_900_000.0)
    info["state"] = "TRACKING"
    with pytest.raises(PermissionError, match="LOCKED"):
        tx.key(True)
    info["state"], info["beacons"] = "LOCKED", 1
    with pytest.raises(PermissionError, match="two beacons"):
        tx.key(True)
    assert not sdr.sent


def test_limits_cannot_leave_the_transponder():
    lim = TxLimits(min_hz=2_399_000_000.0, max_hz=2_401_000_000.0, max_gain_db=+5.0)
    assert lim.min_hz == 2_400_000_000.0 and lim.max_hz == 2_400_500_000.0 and lim.max_gain_db == 0.0


def test_tone_lands_on_the_wanted_frequency_with_the_crystal_error_removed():
    tx, sdr, _ = make(ppm=-18.0)                            # scale -18 ppm = the crystal runs 18 ppm fast
    go(tx, "tune", dial=2_400_100_000.0)
    sdr.tx_lo = tx.lo_set                                   # a real Pluto reads back the rounded value
    for _ in range(6):
        assert tx.step()
    iq = np.concatenate(sdr.sent[2:6]) / 2 ** 14
    f_tone, s, f = spectrum_peak(iq, -1.2e6, 1.2e6)
    delta = 18e-6
    physical = tx.lo_set * (1 + delta) + f_tone * (1 + delta)       # what the antenna really gets with a +18 ppm crystal
    assert abs(physical - (2_400_100_000.0 + 1000.0)) < 4.0, physical - 2_400_101_000.0
    assert abs(tx.lo_set - 2_399_800_000 * (1 - 18e-6)) < 2
    assert np.abs(iq).max() < 0.75                          # the limiter keeps the DAC inside its range
    assert max(np.abs(a).max() for a in sdr.sent) < 0.75 * 2 ** 14 * 1.01


def test_one_sideband_only():
    tx, sdr, _ = make(ppm=0.0)
    go(tx, "twotone")
    for _ in range(6):
        tx.step()
    iq = np.concatenate(sdr.sent[2:6]) / 2 ** 14
    fb = tx._bb(0.0)
    _, s, f = spectrum_peak(iq, -1.2e6, 1.2e6)
    at = lambda hz: s[np.argmin(np.abs(f - hz))]
    assert at(fb + 700) / at(fb - 700) > 100                # opposite sideband at least 40 dB down
    assert at(fb + 1900) / at(fb - 1900) > 100


def test_ppm_changes_move_the_nco_not_the_lo():
    tx, sdr, info = make(ppm=-18.0)
    go(tx)
    lo0 = tx.lo_set
    tx.step()
    f0 = tx._f_prev
    info["scale_ppm"] = -17.0                               # the crystal warms up
    tx.step()
    assert tx.lo_set == lo0
    assert 2200 < abs(tx._f_prev - f0) < 2600               # 1 ppm of 2.4 GHz


def test_safety_releases():
    tx, sdr, info = make(tune_s=0.0)
    go(tx)
    assert not tx.step() and not tx.keyed and "time limit" in tx.msg
    assert sdr.tx_hardwaregain_chan0 == GAIN_MIN_DB and sdr.destroyed == 1

    tx, sdr, info = make(holdover_s=0.0)
    go(tx)
    info["state"] = "ACQUIRING"
    assert not tx.step() and "lock lost" in tx.msg

    tx, sdr, info = make()
    go(tx, "mic")
    tx._last_audio -= 6.0
    assert not tx.step() and "microphone" in tx.msg

    tx, sdr, info = make()
    go(tx)
    tx.armed_until = 0.0
    assert not tx.step() and "disarmed" in tx.msg

    tx, sdr, info = make()
    go(tx)
    tx.trim.trim = -60_000.0                                   # a runaway trim must never push the signal out of the window
    assert not tx.step() and "window" in tx.msg


def test_short_holdover_is_tolerated():
    tx, sdr, info = make()
    go(tx)
    info["state"] = "HOLDOVER"
    assert tx.step()


def test_mic_audio_is_sent_and_silence_fills_gaps():
    tx, sdr, _ = make(ppm=0.0)
    go(tx, "mic")
    t = np.arange(48000) / 48000
    tx.push_audio((np.sin(2 * np.pi * 1500 * t) * 20000).astype("<i2").tobytes())
    for _ in range(4):
        tx.step()
    loud = np.abs(sdr.sent[2]).max()
    for _ in range(25):                                     # the buffer runs dry: zeros, not a stall and not a repeat
        tx.step()
    assert loud > 1000 and np.abs(sdr.sent[-1]).max() < 1e-3 * loud


def test_trim_loop_removes_a_residual_error_despite_the_delay():
    rng = np.random.default_rng(0)
    trim = TxTrim(gain=0.25)
    delay, hist = 3, []                                     # measurement periods (0.5 s each): satellite path + buffers + averaging
    for k in range(120):
        true_err = 1800.0 + 4.0 * k                         # a crystal that keeps drifting, 8 Hz/s
        applied = trim.trim
        hist.append(true_err + applied)
        meas = hist[max(0, len(hist) - 1 - delay)] + rng.normal(0, 2.0)
        trim.update(meas, 25.0)
    assert abs(hist[-1]) < 25.0                             # follows the drift (a ramp leaves a small constant lag)
    assert not trim.saturated


def test_trim_ignores_bad_measurements_and_saturates():
    trim = TxTrim(limit_hz=3000.0)
    assert trim.update(500.0, 3.0) == 0.0                   # no tone found
    assert trim.update(4000.0, 30.0) == 0.0                 # absurd error
    for _ in range(100):
        trim.update(-2400.0, 30.0)
    assert trim.saturated and trim.trim == 3000.0


def test_meter_finds_the_tone_in_noise():
    m = OwnCarrierMeter(FS)
    m.set_expected(-120_000.0)
    rng = np.random.default_rng(1)
    t = np.arange(int(FS)) / FS
    z = (0.05 * np.exp(2j * np.pi * (-120_000.0 + 123.4) * t)
         + 0.3 * (rng.standard_normal(len(t)) + 1j * rng.standard_normal(len(t)))).astype(np.complex64)
    res = m.feed(z)
    assert len(res) == 2
    for err, snr in res:
        assert abs(err - 123.4) < 2.0 and snr > 12


def test_controller_loop_from_the_rx_stream_trims_the_tx():
    tx, sdr, _ = make(ppm=0.0)
    go(tx, "tune")
    tx._t_key -= 5.0                                        # the first seconds are not measured
    tx._last_audio -= 5.0
    exp = tx.dial_hz + 8_089_500_000 + 1000.0 - tx.cfg.center_hz
    t = np.arange(int(FS * 0.5)) / FS
    err = 300.0                                             # the tone comes back 300 Hz high
    z = (0.2 * np.exp(2j * np.pi * (exp + err) * t) + 0.01 * np.random.default_rng(2).standard_normal(len(t))).astype(np.complex64)
    tx.feed_rx(z)
    assert tx.meas and abs(tx.meas["err_hz"] - err) < 2
    assert -80 < tx.trim.trim < -70                         # -0.25 * 300


@pytest.fixture
def client_with_tx():
    tx, sdr, info = make()
    appmod.engine.tx = tx
    yield appmod.app.test_client(), tx
    appmod.engine.tx = None


H = {"X-QO100": "1"}


def test_api_guard(client_with_tx):
    c, tx = client_with_tx
    assert c.post("/api/tx/arm", json={"on": True}).status_code == 403                                  # no custom header: like a web page elsewhere
    assert c.post("/api/tx/arm", json={"on": True}, headers={**H, "Host": "evil.example"}).status_code == 403   # DNS rebinding
    assert c.post("/api/tx/arm", json={"on": True}, headers=H, environ_overrides={"REMOTE_ADDR": "10.0.0.7"}).status_code == 403
    assert c.post("/api/tx/arm", json={"on": True}, headers=H).status_code == 200
    r = c.post("/api/tx/config", json={"dial_mhz": 2400.1, "mode": "tune", "gain_db": -50}, headers=H)
    assert r.status_code == 200 and r.get_json()["tx"]["dial_hz"] == 2_400_100_000.0
    assert c.post("/api/tx/config", json={"gain_db": 0}, headers=H).status_code == 400
    assert c.post("/api/tx/ptt", json={"on": True}, headers=H).status_code == 200 and tx.keyed
    assert c.post("/api/tx/audio", data=b"\x00\x00" * 480, headers=H).status_code == 204
    assert c.post("/api/tx/ptt", json={"on": False}, headers=H).status_code == 200 and not tx.keyed


def test_api_without_transmitter():
    appmod.engine.tx = None
    c = appmod.app.test_client()
    assert c.post("/api/tx/arm", json={"on": True}, headers=H).status_code == 409
