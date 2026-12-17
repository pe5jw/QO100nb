import argparse
import sys

import numpy as np


def locktest(args):
    from .lock import BeaconTracker
    from .plan import Config
    from .sim import SimSource
    cfg = Config()
    sim = SimSource(cfg, offset_hz=args.offset, beacon_snr_db=args.snr, ppm=args.ppm, thermal_hz=args.thermal)
    trk = BeaconTracker(cfg)
    ts, est = [], []
    for _ in range(int(args.seconds * 10)):
        trk.feed(sim.read())
        ts.append(trk.status.t)
        est.append(trk.status.offset_hz)
    ts, est = np.array(ts), np.array(est)
    err = (est - np.array([sim.true_offset_at(t) for t in ts]))[ts > args.settle]
    print(f"state {trk.status.state}, scale estimate {trk.status.scale_ppm:.2f} ppm (set {args.ppm})")
    print(f"offset error after {args.settle:.0f} s: rms {np.sqrt(np.mean(err ** 2)):.2f} Hz, max {np.abs(err).max():.2f} Hz")


def main():
    p = argparse.ArgumentParser(prog="qo100nb", description="QO100nb: QO-100 narrowband transceiver console with beacon lock")
    sub = p.add_subparsers(dest="cmd")
    u = sub.add_parser("ui", help="start the web console (default)")
    u.add_argument("--port", type=int, default=8100)
    u.add_argument("--no-browser", action="store_true")
    u.add_argument("--sim", action="store_true", help="start with the built-in simulator")
    u.add_argument("--host", default="127.0.0.1", help="address to listen on (default: this computer only)")
    u.add_argument("--tx-min", type=float, default=2400.050, help="lowest MHz the transmitted signal may reach")
    u.add_argument("--tx-max", type=float, default=2400.300, help="highest MHz the transmitted signal may reach")
    u.add_argument("--tx-max-gain", type=float, default=-10.0, help="ceiling for the Pluto TX gain in dB (0 = full output, lower = less)")
    u.add_argument("--allow-remote-tx", action="store_true", help="allow transmitter control from other computers (off by default)")
    t = sub.add_parser("locktest", help="run the beacon lock on the simulator and print the residual error")
    t.add_argument("--seconds", type=float, default=90)
    t.add_argument("--settle", type=float, default=20)
    t.add_argument("--offset", type=float, default=150e3, help="LNB offset in Hz")
    t.add_argument("--thermal", type=float, default=-3000.0, help="thermal excursion in Hz (time constant 40 s)")
    t.add_argument("--ppm", type=float, default=-18.0)
    t.add_argument("--snr", type=float, default=18.0, help="CW beacon SNR in 100 Hz, dB")
    a = p.parse_args()
    if a.cmd == "locktest":
        locktest(a)
    else:
        from . import app
        from .tx import TxLimits
        lim = TxLimits(min_hz=a.tx_min * 1e6, max_hz=a.tx_max * 1e6, max_gain_db=a.tx_max_gain) if a.cmd == "ui" else None
        app.main(host=getattr(a, "host", "127.0.0.1"), port=getattr(a, "port", 8100), open_browser=not getattr(a, "no_browser", False),
                 start_sim=getattr(a, "sim", False), tx_limits=lim, allow_remote_tx=getattr(a, "allow_remote_tx", False))


if __name__ == "__main__":
    main()
