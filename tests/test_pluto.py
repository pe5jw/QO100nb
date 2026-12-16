import sys
import types

import numpy as np
import pytest

from qo100nb.plan import Config
from qo100nb.source import PlutoSource


def fake_adi(record):
    class Pluto:
        def __init__(self, uri):
            record["uri"] = uri

        def rx(self):
            return (np.ones(self.rx_buffer_size) * 1024 + 512j).astype(np.complex128)

        def rx_destroy_buffer(self):
            record["closed"] = True

    return types.SimpleNamespace(Pluto=Pluto)


def test_pluto_source_settings_and_scaling(monkeypatch):
    rec = {}
    monkeypatch.setitem(sys.modules, "adi", fake_adi(rec))
    src = PlutoSource(Config(), uri="ip:10.0.0.5", gain_db=25)
    x = src.read()
    s = src.sdr
    assert rec["uri"] == "ip:10.0.0.5"
    assert s.sample_rate == 2_400_000 and s.rx_lo == 739_750_000 and s.gain_control_mode_chan0 == "manual" and s.rx_hardwaregain_chan0 == 25 and s.tx_hardwaregain_chan0 == -89.75
    assert x.dtype == np.complex64 and x.shape == (240000,) and abs(x[0] - (0.5 + 0.25j)) < 1e-6
    src.close()
    assert rec["closed"]


def test_pluto_without_library(monkeypatch):
    monkeypatch.setitem(sys.modules, "adi", None)
    with pytest.raises(OSError, match="pyadi-iio"):
        PlutoSource(Config())
