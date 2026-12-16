"""Web console (Flask): spectrum + waterfall of the corrected stream, beacon-lock status, tuning, audio, source selection."""
import queue
import struct
import webbrowser
from importlib import resources

from flask import Flask, Response, jsonify, request

from .engine import Engine
from .plan import Config, apply_band
from .source import HackrfSource, PacedSim, PlutoSource, RtlTcpSource
from .tx import TxLimits

app = Flask(__name__)
cfg = Config()
engine = Engine(cfg)


def _wav_header(rate):
    # streaming WAV: sizes unknown, so the maximum
    return b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", 0xFFFFFFFF)


@app.get("/")
def index():
    return Response(resources.files("qo100nb").joinpath("static/index.html").read_text(encoding="utf-8"), mimetype="text/html")


@app.get("/api/state")
def state():
    return jsonify(engine.state())


@app.post("/api/tune")
def tune():
    d = request.get_json(force=True)
    mode = d.get("mode")
    if mode is not None and mode not in ("usb", "lsb", "cw", "am"):
        return jsonify(error="bad mode"), 400
    freq = d.get("freq_hz")
    if freq is not None and not (cfg.center_hz - 1e6 < float(freq) < cfg.center_hz + 1e6):
        return jsonify(error="frequency outside the stream"), 400
    engine.tune(freq, mode)
    return jsonify(ok=True)


@app.post("/api/lock")
def lock():
    d = request.get_json(force=True)
    engine.set_lock(d.get("enabled"), d.get("manual_offset_hz"))
    return jsonify(ok=True)


@app.post("/api/relock")
def relock():
    engine.relock()
    return jsonify(ok=True)


@app.post("/api/source")
def source():
    d = request.get_json(force=True)
    c = engine.cfg
    if d.get("center_mhz"):
        apply_band(c, d["center_mhz"], d.get("lnb_lo_mhz") or 0.0, d.get("beacons") or [])
        engine.span_hz = float(d.get("span_khz") or 300) * 1e3
    elif d.get("lnb_lo_mhz") is not None:
        c.lnb_lo_hz = float(d["lnb_lo_mhz"]) * 1e6
    try:
        if d.get("type") == "rtl_tcp":
            src = RtlTcpSource(c, d.get("host", "127.0.0.1"), int(d.get("port", 1234)), gain_db=d.get("gain"))
            engine.start(src, f"rtl_tcp {d.get('host')}:{d.get('port')}")
        elif d.get("type") == "pluto":
            src = PlutoSource(c, uri=d.get("uri") or "ip:192.168.2.1", gain_db=d.get("gain") if d.get("gain") is not None else 30.0)
            engine.start(src, "ADALM-Pluto")
        elif d.get("type") == "hackrf":
            src = HackrfSource(c, exe=d.get("exe") or "hackrf_transfer", lna_db=d.get("lna") or 24, vga_db=d.get("vga") or 20,
                               amp=bool(d.get("amp")))
            engine.start(src, "HackRF")
        else:
            engine.start(PacedSim(c), "simulator")
    except (OSError, ValueError) as e:
        engine.error = f"cannot start the source: {e}"
        return jsonify(error=engine.error), 502
    return jsonify(ok=True)


# -- transmitter ---------------------------------------------------------------------------------------------------------
# A transmitter behind a web page needs more than the UI: loopback only (unless allowed on the command line), a Host header that is
# loopback (against DNS rebinding) and a custom header (a web page on another site cannot send it without a CORS pre-flight, which is refused).
def _tx_guard():
    if engine.tx is None:
        return jsonify(error="no transmitter: only the ADALM-Pluto source has one"), 409
    remote_ok = app.config.get("ALLOW_REMOTE_TX", False)
    host = request.host.rsplit(":", 1)[0].strip("[]")
    if not remote_ok and (request.remote_addr not in ("127.0.0.1", "::1") or host not in ("127.0.0.1", "localhost", "::1")):
        return jsonify(error="transmitter control only from this computer (see --allow-remote-tx)"), 403
    if request.headers.get("X-QO100") != "1":
        return jsonify(error="missing X-QO100 header"), 403
    return None


def _tx_call(fn):
    try:
        fn()
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except PermissionError as e:
        return jsonify(error=str(e)), 403
    except OSError as e:
        return jsonify(error=str(e)), 502
    return jsonify(ok=True, tx=engine.tx.state() if engine.tx else None)


@app.post("/api/tx/arm")
def tx_arm():
    return _tx_guard() or _tx_call(lambda: engine.tx.arm(bool(request.get_json(force=True).get("on"))))


@app.post("/api/tx/config")
def tx_config():
    g = _tx_guard()
    if g:
        return g
    d = request.get_json(force=True)
    return _tx_call(lambda: engine.tx.configure(dial_hz=float(d["dial_mhz"]) * 1e6 if d.get("dial_mhz") is not None else None, mode=d.get("mode"),
                                                gain_db=float(d["gain_db"]) if d.get("gain_db") is not None else None,
                                                mic_gain=float(d["mic_gain"]) if d.get("mic_gain") is not None else None))


@app.post("/api/tx/ptt")
def tx_ptt():
    return _tx_guard() or _tx_call(lambda: engine.tx.key(bool(request.get_json(force=True).get("on"))))


@app.post("/api/tx/audio")
def tx_audio():
    g = _tx_guard()
    if g:
        return g
    engine.tx.push_audio(request.get_data())
    return ("", 204)


@app.get("/audio.wav")
def audio():
    q = engine.subscribe()

    def gen():
        try:
            yield _wav_header(48000)
            while True:
                try:
                    yield q.get(timeout=2)
                except queue.Empty:
                    yield b"\x00\x00" * 4800
        finally:
            engine.unsubscribe(q)

    return Response(gen(), mimetype="audio/wav", headers={"Cache-Control": "no-store"})


def main(host="127.0.0.1", port=8100, open_browser=True, start_sim=False, tx_limits=None, allow_remote_tx=False):
    engine.tx_limits = tx_limits
    app.config["ALLOW_REMOTE_TX"] = bool(allow_remote_tx)
    if start_sim:
        engine.start(PacedSim(cfg), "simulator")
    if open_browser:
        webbrowser.open(f"http://{host}:{port}/")
    app.run(host=host, port=port, threaded=True)
