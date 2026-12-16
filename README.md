# qo100-nb

A QO-100 narrowband (NB) transceiver console: a receiver that locks on the satellite beacons, a band monitor, and an SSB transmitter for the
ADALM-Pluto whose frequency is corrected from the same beacons. Think of C3CAST, but for the narrowband transponder.

**Status: public test release.** Everything here passes its tests **on a simulated satellite scene and on mock hardware**. Nothing has been run
with a real RTL-SDR + LNB, HackRF or Pluto yet, and **the transmitter has never put a signal on a real antenna**. Read
[Transmitting](#transmitting-adalm-pluto) before you key anything. Reports from real hardware are the point of this release; please open an issue.

## What it does

An RTL-SDR behind a normal (non-TCXO) LNB drifts: the LNB oscillator is hundreds of kHz off and moves tens of Hz per second while it warms
up, and the RTL-SDR crystal adds about 740 Hz per ppm at the 740 MHz IF. The two QO-100 beacons carry exactly that error and nothing
else. `qo100nb`

1. **finds** the beacon pair (CW lower beacon, BPSK-400 upper beacon, 250 kHz apart) anywhere in the 2.4 MHz stream;
2. **tracks** both every 0.5 s (CW: spectral peak, BPSK: peak of the squared signal) and steers a phase-continuous NCO with a second-order
   loop (offset and drift rate), so the beacons stay at their nominal place in the corrected stream;
3. **estimates the sample-clock scale error** from the beacon spacing and applies it when tuning;
4. **coasts** (holdover) when the beacons fade or the CW beacon is keyed off, and searches again after 45 s without them;
5. shows a **spectrum and waterfall of the corrected stream** (click to tune), demodulates USB/LSB/CW/AM, and streams audio to the browser;
6. runs a **band monitor** on that same stream (below);
7. with an ADALM-Pluto, **transmits USB** on the uplink with the Pluto's crystal error taken out by the beacon lock (below).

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

## Band monitor

A table and an overlay on the spectrum, built from your own reception (no internet). The BATC/AMSAT-UK WebSDR at eshail.batc.org.uk/nb is a separate web page and is not used.

* **Signals:** frequency, width, level (dB over the noise floor, per 73 Hz bin), type (`carrier` under 350 Hz wide, `ssb` up to 3.6 kHz, `wide` above that),
  the beacons by name and, when you transmit, your own signal in red. Click a row to tune to it.
* **Memory:** a station that pauses between overs stays in the list for 12 s, so its slot does not look free.
* **Free slots:** gaps of 3 kHz or more between the signals (400 Hz guard each side), inside the transponder, with the uplink frequency that belongs to them. Click one to
  tune there and, if there is a transmitter, to set the TX dial.
* **Own level against the beacons:** the integrated power of your signal minus that of the weakest beacon, shown in the TX card. Positive = louder than a beacon = turn down.

Limits: the levels are relative, not calibrated; a very quiet signal under the 7 dB threshold is not listed; two SSB stations less than 700 Hz apart show as one.

## Transmitting (ADALM-Pluto)

Only the **ADALM-Pluto** source has a transmitter: RX and TX run on the same device and share its crystal, which is what makes the correction possible.
(HackRF TX with a second receiver, and the ESP32 route, are still only designs: [docs/TX-LOOP.md](docs/TX-LOOP.md).)

**Signal:** audio at 48 kHz, one complex band-pass (300 to 2700 Hz, upper sideband only), an envelope limiter, interpolation to 2.4 MS/s, and an NCO. The Pluto's
TX LO sits at 2399.800 MHz, 200 kHz *below* the transponder, so its LO leakage and its mirror image fall outside the uplink passband.
Modes: a 1 kHz **tune tone**, a **two-tone** test (700 + 1900 Hz) and the **microphone** (browser microphone, 48 kHz, sent to the console).

**Drift correction, in two parts**

1. *From the beacons.* The two-beacon spacing gives the Pluto's crystal error, and 1 ppm is 2.4 kHz at 2.4 GHz. At PTT-on the TX LO is set from it; later changes
   (the Pluto warms up) are applied in the NCO, so the LO is never retuned while transmitting.
2. *From your own signal* (tune tone only): the tone comes back through the satellite, is measured in the beacon-corrected stream every 0.5 s, and a slow integrator
   trims the NCO (limit +-3 kHz). Speech has no carrier to measure, so during speech the last trim is held.

On the mocks, with a crystal 18 ppm fast (43 kHz uncorrected) and the scale estimate taken as exact, the tone lands within 0.1 Hz of the wanted frequency (the test allows 4 Hz); the opposite sideband is more than 40 dB down,
and the trim loop follows a drifting error through a 1.5 s delay. In practice the result is only as good as the beacon scale estimate: the simulator's was 0.04 ppm off, which is about 100 Hz at 2.4 GHz, and the trim loop is there for that remainder. The transmit chain costs about 0.15 of one core.
The satellite path, the Pluto's real phase noise, its LO leakage and its output spectrum are **unmeasured**.

**Safety, enforced in the code and not only in the page**

* The transmitter is **off and disarmed** at start, and the Pluto's TX gain is parked at maximum attenuation as soon as the source opens (as far as I know a Pluto's TX LO defaults to 2.4 GHz, which is the transponder's lower edge; unverified).
* **Arm** is needed; it falls back to disarmed after 10 minutes without use.
* The beacon lock must be **LOCKED on two beacons** to key; a lock lost during a transmission is tolerated for 10 s, then the PTT is released. Without the lock a Pluto is up to 60 kHz off.
* The whole signal (dial to dial + 2.8 kHz, trim included) must stay inside **2400.050 to 2400.300 MHz** (`--tx-min`, `--tx-max`; never wider than the transponder).
* The gain has a **ceiling** (`--tx-max-gain`, default -10 dB; the Pluto's scale is 0 = full output, -89.75 = least). Set it for your own chain.
* Tune and two-tone stop after **30 s**, any transmission after **3 min**, a missing microphone stream releases the PTT after 5 s, and an error releases it.
* Transmitter control accepts only requests **from the same computer** (loopback address and Host header) that carry a custom header, so another web page in your
  browser cannot key your transmitter. `--allow-remote-tx` lifts the first rule if you really want to reach it over a network; then protect that network.

**What you must still do yourself:** the Pluto delivers around 0 dBm or less. You need a band-pass filter at 2.4 GHz, a power amplifier, an antenna, and an amateur
radio licence; QO-100 NB etiquette applies (your downlink no stronger than the beacons, short tune tones, listen first). Measure the Pluto's output for spurs
and harmonics before you connect an amplifier. The default window and gain ceiling are my guesses, not rules: change them to what your licence and equipment need.

## Other bands, and the lock on/off

The console is not tied to QO-100. The **Band** card has presets (QO-100 NB with LNB, 13 cm direct, custom) and fields for the centre frequency, the LNB oscillator
(0 = no converter, the SDR tunes the band itself), up to two beacons (CW or BPSK) and the span shown. The lock works with two beacons, with one (it then
searches +-100 kHz around its nominal place) or with none. **Lock on/off** freezes the correction: with the lock off, or with no beacons, only a fixed
offset in Hz is removed (set it next to the button), for instance the known ppm error of a HackRF at 2.4 GHz. Switching the lock on searches again.
Direct reception needs an SDR that tunes the band: RTL-SDR stops at about 1.7 GHz; HackRF and Pluto cover 13 cm. The transmitter is QO-100 only (it needs two beacons).

## Hardware

* RTL-SDR (R820T2; the IF of about 740 MHz is inside its range), an LNB with LO 9750 MHz (universal LNB, low band) powered through a bias tee or
  LNB power inserter, a dish pointing at 25.9 E. The RTL-SDR's own bias tee (4.5 V) does **not** power an LNB.
* Nothing is calibrated to be absolute: with the lock the frequency is as good as the beacons.

### Sources

| Source | How | Status |
|---|---|---|
| RTL-SDR | via `rtl_tcp` | RX; tested against a mock server only |
| HackRF One | via `hackrf_transfer` (HackRF release or PothosSDR, on the PATH) | RX; tested against a mock tool only; set LNA/VGA in the console, amp off. TX not built |
| ADALM-Pluto | via `pyadi-iio` (`pip install -e .[pluto]`, plus libiio and the Pluto driver on Windows); host field = its address, default 192.168.2.1 | RX and TX; tested against a mock module only |
| MiniTiouner (Express) | not possible as an IQ source | see below |

The MiniTiouner is a DVB-S/S2 receiver: it hands over a demodulated transport stream, not IQ samples, so the beacon lock and an SSB demodulator
cannot run on it. It stays useful for the wideband transponder (C3CAST). I could not confirm this from a source, so if your MiniTiouner software
offers raw IQ or an FFT output, tell me and it can become a source.

## Install and run (Windows 10/11)

1. Install Python 3.10 or newer (python.org, tick *Add to PATH*).
2. Download the zip of the [latest release](https://github.com/pe5jw/qo100-nb/releases) (or `git clone https://github.com/pe5jw/qo100-nb`) and unpack it.
3. `pip install -e .` in that folder, or just run `run.bat` (it does that and starts the console). For the Pluto: `pip install -e .[pluto]`, install libiio and the Pluto driver.
4. **RTL-SDR:** install the drivers (Zadig, WinUSB), start `rtl_tcp.exe -a 127.0.0.1 -s 2400000`. **Pluto / HackRF:** connect it; nothing else to start.
5. `python -m qo100nb ui`, then in the browser pick the Source, check LNB LO 9750, press **Start**. The badge goes ACQUIRING, TRACKING, LOCKED.
   No satellite? Choose *Simulator*: it shows the lock, the band monitor and the audio without hardware.

Linux and macOS work the same way (`python3 -m qo100nb ui`); development was done on Linux.

Command line options of `ui`: `--port`, `--host`, `--no-browser`, `--sim`, `--tx-min`, `--tx-max`, `--tx-max-gain`, `--allow-remote-tx`.

Beacon frequencies are in `src/qo100nb/plan.py` (lower CW 10489.550 MHz, upper BPSK 10489.800 MHz). The AMSAT-DL plan has changed over the years;
check the current NB bandplan and edit `DEFAULT_BEACONS` (or the Band card) if needed.

## Tests

`python -m pytest` runs the lock on the simulator (acquisition at several LNB offsets, drift following, holdover and recovery, audio pitch
stability), the sources against mocks, the band monitor, the transmitter (frequency with a crystal error, sideband, every safety release, the trim loop,
the API guard) and the web API. It takes about 3 minutes.

## Roadmap

1. **Done:** RX with beacon lock, web console, simulator, band monitor, Pluto TX with drift correction (all on simulator and mocks).
2. **Next:** real hardware: RTL-SDR + LNB lock, then Pluto TX into a dummy load with a spectrum analyser or a second SDR, then on the air.
3. **Later:** HackRF TX with a second receiver ([docs/TX-LOOP.md](docs/TX-LOOP.md)), the ESP32-S3 route, more sources (LimeSDR, Airspy, SDRplay, BladeRF; a new source is about 60 lines).

## Credits and licence

* The ESP32 transmitter route is planned on [esp32-sdr-trx](https://github.com/jochenhammes/esp32-sdr-trx) by Jochen Hammes (built on eSpDR by h0m3us3r).
* The idea of a small web console for a QO-100 transmitter comes from [C3CAST](https://github.com/HB9IIU/C3CAST) by HB9IIU (firmware by SP8ESA).
  No code from it is used here; C3CAST is PolyForm Noncommercial.
* Zero-Clause BSD licence ([LICENSE](LICENSE)), no warranty. You are responsible for what you transmit.
