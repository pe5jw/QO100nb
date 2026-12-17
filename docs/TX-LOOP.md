# QO100nb: transmit side, closed loop on the beacons

> **Built for the ADALM-Pluto** in `src/qo100nb/tx.py` (feed-forward from the sample-clock estimate, slow trim from the own tune tone, safety limits), on simulator and
> mocks only. This page is the design; the ESP32-S3 and HackRF variants below are still not built.

Goal: an ESP32-S3 uplink (esp32-sdr-trx: SSB/FM/RTTY, polar modulation, 2320 to 2450 MHz) whose frequency stays right on the QO-100 NB uplink
(2400.000 to 2400.500 MHz) without touching a dial.

## Why the receiver lock is not enough

The beacon lock removes the error of the *receive* chain. The transmitter has its own: the 40 MHz crystal (up to ±24 kHz at 2.4 GHz,
fixed by `--ppm`) and its thermal drift while it transmits (esp32-sdr-trx measured +700 to +4400 Hz in 2 minutes, 20 to 200 Hz/s). The
beacons say nothing about that. What does: **your own signal coming back from the satellite**, seen in the beacon-corrected stream.

Because the transponder is a fixed frequency translator (downlink = uplink + 8089.5 MHz), the position of your own downlink signal in the
corrected stream is `uplink error + nothing else`. That is the measurement.

## Loop

```
 modulator (espdr) --records--> ESP32-S3 --2.4 GHz--> satellite --10.49 GHz--> LNB -> RTL-SDR -> beacon lock -> own-signal detector
        ^                                                                                                          |
        |  frequency trim (Hz) added to the frequency field of every record                                        |
        +------------------- slow PI loop <------------------------------ error = measured - wanted --------------+
```

* **Feed-forward:** the existing thermal model (`espdr.thermal`, per-board) cancels the fast part; its first seconds after a cold start are
  the part it cannot predict.
* **Feedback:** the trim is a small offset added to the records (±19 kHz of range, 28.6 Hz units). Delay: satellite path about 0.25 s plus
  the USB buffer (about 0.2 s at the default fill) plus the 0.5 s measurement: the loop must be slow (time constant of several seconds)
  and rely on the feed-forward for the fast drift.
* **Something to measure:** the SSB modulator has a carrier share (`--carrier`, 0.05 leaves a faint pilot). CW, RTTY and a short tune tone are
  measurable too. Pure suppressed-carrier SSB gives nothing to lock on: during speech the loop holds its last trim (holdover) and
  updates in the pauses.
* **Calibration:** with the loop, the crystal error (`--ppm`) can be found automatically: transmit a 2 s tune tone at low power, read the offset
  in the corrected stream, store the ppm per board.
* **Safety:** never transmit outside 2400.050 to 2400.300 MHz by default; the loop's total trim is limited (for example ±3 kHz) and the
  transmission stops if the measured error runs away.

## Alternative transmitter: HackRF One

A HackRF can transmit at 2400 MHz (`hackrf_transfer -t -` reads signed 8-bit I/Q on stdin). Here the SSB/CW signal is made on the host, so the frequency trim is
simply the NCO of the baseband signal: sample-accurate, no thermal model needed, no record format. The same loop applies (own downlink signal in the
beacon-corrected stream, slow PI). Limits: the HackRF is **half-duplex**, so the beacon-locked receiver must be a second device (RTL-SDR or another
HackRF); its output is milliwatts at best and needs a filter and a PA like the ESP32; its crystal is 20 ppm (about 48 kHz at 2.4 GHz), which the loop removes.
The ESP32 stays the cheap, standalone option; the HackRF is the quick way to get a working loop first.

## Things to measure first (not known yet)

* Spurs and harmonics of the ESP32-S3 transmitter. The crystal's 60th harmonic is **exactly 2400.000 MHz**, right at the lower edge of the
  transponder; esp32-sdr-trx lists a receive spur there and has not measured the transmit side.
* Output power: microwatts on a dev board. A QO-100 uplink needs a power amplifier, a band-pass filter and a helix or dish; the downlink of your
  own signal must not exceed the beacons ("no uplink may result in a downlink stronger than the beacons", AMSAT-DL NB guidelines).
* Phase noise and the 25 microsecond update grid of the polar modulation in a 2.7 kHz channel, heard through the satellite.
* Whether the esp32-sdr-trx host runs on Windows (esptool and pyserial should; it is untested there).

## Licence

Transmitting requires an amateur radio licence and following the AMSAT-DL NB bandplan.
