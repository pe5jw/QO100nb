# qo100-nb

A QO-100 narrowband (NB) receiver that locks on the satellite beacons, and the groundwork for a drift-compensated transmitter
(ESP32-S3 uplink from [esp32-sdr-trx](https://github.com/jochenhammes/esp32-sdr-trx)). Think of C3CAST, but for the narrowband transponder.

**Status: step 1 of 3.** The receiver and the beacon lock exist and pass their tests **on a simulated satellite scene**. They have **not yet been
run with a real RTL-SDR and LNB**. The transmitter is only designed ([docs/TX-LOOP.md](docs/TX-LOOP.md)), not built.

## What it does

An RTL-SDR behind a normal (non-TCXO) LNB drifts: the LNB oscillator is hundreds of kHz off and moves tens of Hz per second while it warms
up, and the RTL-SDR crystal adds about 740 Hz per ppm at the 740 MHz IF. The two QO-100 beacons carry exactly that error and nothing
else. `qo100nb`

1. **finds** the beacon pair (CW lower beacon, BPSK-400 upper beacon, 250 kHz apart) anywhere in the 2.4 MHz stream;
2. **tracks** both every 0.5 s (CW: spectral peak, BPSK: peak of the squared signal) and steers a phase-continuous NCO with a second-order
   loop (offset and drift rate), so the beacons stay at their nominal place in the corrected stream;
3. **estimates the sample-clock scale error** from the beacon spacing and applies it when tuning;
4. **coasts** (holdover) when the beacons fade or the CW beacon is keyed off, and searches again after 45 s without them;
5. shows a **spectrum and waterfall of the corrected stream** (click to tune), demodulates USB/LSB/CW/AM, and streams audio to the browser.

### Measured on the simulator (`python -m qo100nb locktest`)

LNB offset +150 kHz, thermal drift to -70 Hz/s, sample clock -18 ppm, CW beacon 18 dB in 100 Hz, noise included:

| | result |
|---|---|
| acquisition | offsets of -400, 0 and +380 kHz all found and locked within 25 s (test limit; the search itself takes 1.5 s) |
| offset error after 20 s | 0.96 Hz rms, 2.7 Hz max |
| sample-clock estimate | -17.96 ppm (set -18.0) |
| a 1 kHz USB tone at the audio output | 1000.7 to 1002.1 Hz while the LNB drifts 70 Hz/s |
| holdover (beacons gone 8 s) | about 3 Hz from the truth in my run (the test allows 100 Hz), re-locks when they return |
| CPU | about 0.4 of one core at 2.4 MS/s (tracker, demodulator and spectrum) |

These are simulator numbers: a real LNB has phase noise, a real RTL-SDR has IQ imbalance and spurs, and the real beacons are weaker or
stronger than assumed. Treat them as a design check, not a performance claim.

## Other bands, and the lock on/off

The console is not tied to QO-100. The **Band** card has presets (QO-100 NB with LNB, 13 cm direct, custom) and fields for the centre frequency, the LNB oscillator
(0 = no converter, the SDR tunes the band itself), up to two beacons (CW or BPSK) and the span shown. The lock works with two beacons, with one (it then
searches +-100 kHz around its nominal place) or with none. **Lock on/off** freezes the correction: with the lock off, or with no beacons, only a fixed
offset in Hz is removed (set it next to the button), for instance the known ppm error of a HackRF at 2.4 GHz. Switching the lock on searches again.
Direct reception needs an SDR that tunes the band: RTL-SDR stops at about 1.7 GHz; HackRF and Pluto cover 13 cm.

## Hardware

* RTL-SDR (R820T2; the IF of about 740 MHz is inside its range), an LNB with LO 9750 MHz (universal LNB, low band) powered through a bias tee or
  LNB power inserter, a dish pointing at 25.9 E. The RTL-SDR's own bias tee (4.5 V) does **not** power an LNB.
* Nothing is calibrated to be absolute: with the lock the frequency is as good as the beacons.

### Receivers

| Source | How | Status |
|---|---|---|
| RTL-SDR | via `rtl_tcp` | tested against a mock server only |
| HackRF One | via `hackrf_transfer` (HackRF release or PothosSDR, on the PATH) | tested against a mock tool only; set LNA/VGA in the console, amp off |
| ADALM-Pluto | via `pyadi-iio` (`pip install -e .[pluto]`, plus libiio and the Pluto driver on Windows); host field = its address, default 192.168.2.1 | tested against a mock module only |
| MiniTiouner (Express) | not possible as an IQ source | see below |

The MiniTiouner is a DVB-S/S2 receiver: it hands over a demodulated transport stream, not IQ samples, so the beacon lock and an SSB demodulator
cannot run on it. It stays useful for the wideband transponder (C3CAST). I could not confirm this from a source, so if your MiniTiouner software
offers raw IQ or an FFT output, tell me and it can become a source.

## Install and run (Windows 10/11)

1. Install Python 3.10 or newer (python.org, tick *Add to PATH*) and the RTL-SDR drivers (Zadig, WinUSB) plus the `rtl_tcp.exe` from the RTL-SDR package.
2. `pip install -e .` in this folder (or `run.bat`, which does that and starts the console).
3. Start `rtl_tcp.exe -a 127.0.0.1 -s 2400000`, then `python -m qo100nb ui`.
4. In the browser: Source *rtl_tcp*, LNB LO 9750, **Start**. The badge goes ACQUIRING, TRACKING, LOCKED. No satellite? Choose *Simulator*.

Linux and macOS work the same way (`python3 -m qo100nb ui`); development was done on Linux.

Beacon frequencies are in `src/qo100nb/plan.py` (lower CW 10489.550 MHz, upper BPSK 10489.800 MHz). The AMSAT-DL plan has changed over the years;
check the current NB bandplan and edit `DEFAULT_BEACONS` if needed.

## Tests

`python -m pytest` runs the lock on the simulator (acquisition at several LNB offsets, drift following, holdover and recovery, audio pitch
stability) and the web API. It takes about 3 minutes.

## Roadmap

1. **Done:** RX with beacon lock, web console, simulator, tests.
2. **Next:** check against real hardware (RTL-SDR + LNB), then a first release for Windows.
3. **Then:** the transmitter and its drift loop, see [docs/TX-LOOP.md](docs/TX-LOOP.md).

## Credits and licence

* The transmitter side is planned on [esp32-sdr-trx](https://github.com/jochenhammes/esp32-sdr-trx) by Jochen Hammes (built on eSpDR by h0m3us3r).
* The idea of a small web console for a QO-100 ESP32 transmitter comes from [C3CAST](https://github.com/HB9IIU/C3CAST) by HB9IIU (firmware by SP8ESA).
  No code from it is used here; C3CAST is PolyForm Noncommercial.
* Zero-Clause BSD licence ([LICENSE](LICENSE)). Transmitting needs an amateur radio licence.
