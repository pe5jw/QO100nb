"""Web console (Flask): spectrum + waterfall of the corrected stream, beacon-lock status, tuning, audio, source selection."""
import queue
import struct
import webbrowser
from importlib import resources

from flask import Flask, Response, jsonify, request

from .engine import Engine
from .plan import Config, apply_band
from .source import HackrfSource, PacedSim, PlutoSource, RtlTcpSource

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


def main(host="127.0.0.1", port=8100, open_browser=True, start_sim=False):
    if start_sim:
        engine.start(PacedSim(cfg), "simulator")
    if open_browser:
        webbrowser.open(f"http://{host}:{port}/")
    app.run(host=host, port=port, threaded=True)
