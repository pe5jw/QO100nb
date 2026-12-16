import numpy as np

from qo100nb.monitor import Monitor, spectrum_power, NFFT
from qo100nb.plan import Config
from qo100nb.sim import SimSource

SPAN = 300e3


def run_monitor(own_hz=None, reads=15):
    cfg = Config()
    sim = SimSource(cfg, offset_hz=0.0, thermal_hz=0.0, walk_hz=0.0, ppm=0.0, seed=3, beacon_snr_db=40.0)
    mon = Monitor(cfg)
    df = cfg.sample_rate / NFFT
    lo, hi = int(NFFT / 2 - SPAN / df), int(NFFT / 2 + SPAN / df)
    for i in range(reads):
        p = spectrum_power(sim.read(), NFFT, 4)
        mon.update(p[lo:hi], df, SPAN, float(i), own_hz)
    return cfg, mon.snapshot()


def test_finds_beacons_ssb_and_carrier():
    cfg, snap = run_monitor()
    sig = snap["signals"]
    names = {s["beacon"] for s in sig if s["beacon"]}
    assert names == {"lower CW", "upper BPSK"}
    c = cfg.center_hz
    ssb = [s for s in sig if s["lo_hz"] < c - 47_700 and s["hi_hz"] > c - 49_500 and not s["beacon"]]
    assert len(ssb) == 1 and ssb[0]["kind"] == "ssb" and 1500 < ssb[0]["bw_hz"] < 3600
    car = [s for s in sig if abs(s["f_hz"] - (c - 99_000)) < 300]
    assert len(car) == 1 and car[0]["kind"] == "carrier"
    assert len(sig) == 4


def test_free_slots_do_not_overlap_signals():
    _, snap = run_monitor()
    assert snap["slots"] and all(s["width_hz"] >= 3000 for s in snap["slots"])
    for sl in snap["slots"]:
        a, b = sl["start_hz"], sl["start_hz"] + sl["width_hz"]
        assert all(b <= s["lo_hz"] or a >= s["hi_hz"] for s in snap["signals"])
        assert 10_489_500_000 <= a and b <= 10_490_000_000          # only inside the transponder
        assert abs(sl["uplink_hz"] - (a - 8_089_500_000)) < 0.2


def test_own_signal_is_marked_and_compared_with_the_beacons():
    cfg, snap = run_monitor(own_hz=cfg_center() - 49_000)
    own = [s for s in snap["signals"] if s["own"]]
    assert len(own) == 1 and snap["own_vs_beacon_db"] is not None


def cfg_center():
    return Config().center_hz


def test_signal_stays_listed_while_silent():
    cfg = Config()
    mon = Monitor(cfg, expire_s=5.0)
    df = cfg.sample_rate / NFFT
    n = int(2 * SPAN / df)
    p = np.ones(n)
    p[1000:1040] = 1000.0
    mon.update(p, df, SPAN, 0.0)
    assert len(mon.snapshot()["signals"]) == 1
    mon.update(np.ones(n), df, SPAN, 1.0)                 # silent now; the average has not fallen yet, and the entry is kept anyway
    for t in (2.0, 3.0, 4.0):
        mon.update(np.ones(n), df, SPAN, t)
    assert len(mon.snapshot()["signals"]) == 1
    for k in range(60):                                   # the average decays, the memory runs out
        mon.update(np.ones(n), df, SPAN, 20.0 + k)
    assert mon.snapshot()["signals"] == []
