import time

from qo100nb import app as appmod
from qo100nb.plan import Config
from qo100nb.sim import SimSource


class FastSim:
    """The simulator without real-time pacing, so that the test is short."""

    def __init__(self, cfg):
        self.sim = SimSource(cfg)

    def read(self):
        return self.sim.read()

    def close(self):
        pass


def test_state_tune_and_audio_endpoint():
    c = appmod.client = appmod.app.test_client()
    appmod.engine.start(FastSim(appmod.cfg), "test")
    for _ in range(100):
        time.sleep(0.2)
        s = c.get("/api/state").get_json()
        if s["lock"]["state"] in ("LOCKED",) and s["spectrum"]:
            break
    assert s["error"] == ""
    assert s["lock"]["state"] == "LOCKED" and len(s["spectrum"]) == 1200
    assert c.post("/api/tune", json={"freq_hz": 10489700000, "mode": "cw"}).status_code == 200
    assert c.post("/api/tune", json={"freq_hz": 11e9}).status_code == 400
    assert c.get("/").status_code == 200
    appmod.engine.stop()
