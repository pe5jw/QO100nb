"""Stands in for hackrf_transfer: prints its arguments to a file and streams int8 I/Q noise with a tone to stdout."""
import sys
import numpy as np
open(sys.argv[sys.argv.index("--log") + 1], "w").write(" ".join(sys.argv[1:]))
args = [a for a in sys.argv[1:] if a != "--log"]
n = 240000
t = np.arange(n)
x = (60 * np.exp(2j * np.pi * 0.05 * t) + 10 * (np.random.randn(n) + 1j * np.random.randn(n)))
iq = np.empty(2 * n, dtype=np.int8)
iq[0::2], iq[1::2] = np.clip(x.real, -127, 127), np.clip(x.imag, -127, 127)
for _ in range(5):
    sys.stdout.buffer.write(iq.tobytes()); sys.stdout.buffer.flush()
