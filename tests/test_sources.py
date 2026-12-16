import sys
from pathlib import Path

import pytest

from qo100nb.plan import Config
from qo100nb.source import HackrfSource

FAKE = Path(__file__).with_name("fake_hackrf.py")


def test_hackrf_source_command_and_samples(tmp_path):
    log = tmp_path / "args.txt"
    src = HackrfSource(Config(), exe=[sys.executable, str(FAKE), "--log", str(log)], lna_db=16, vga_db=30, amp=True)
    x = src.read()
    assert x.shape == (240000,) and x.dtype.name == "complex64"
    assert abs(x).max() < 2.0 and abs(x).mean() > 0.2
    src.close()
    args = log.read_text()
    assert "-r -" in args and "-f 739750000" in args and "-s 2400000" in args
    assert "-l 16" in args and "-g 30" in args and "-a 1" in args


def test_hackrf_source_reports_a_dead_tool():
    src = HackrfSource(Config(), exe=[sys.executable, "-c", "import sys; sys.stderr.write('no HackRF found'); sys.exit(1)"])
    with pytest.raises(OSError, match="no HackRF found"):
        src.read()
