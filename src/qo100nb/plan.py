"""QO-100 narrowband transponder frequency plan and defaults.

The transponder is non-inverting (USB): downlink = uplink + 8089.5 MHz.
Beacon frequencies are configurable because the AMSAT-DL plan has changed over the years
(lower CW beacon near 10489.5/10489.55, BPSK-400 beacon at 10489.8, experimental upper CW beacon at 10490.0).
Check the current AMSAT-DL NB bandplan before relying on a value.
"""
from dataclasses import dataclass, field

UP_DOWN_OFFSET_HZ = 8_089_500_000          # downlink minus uplink
UPLINK_MIN_HZ, UPLINK_MAX_HZ = 2_400_000_000, 2_400_500_000
DOWNLINK_MIN_HZ, DOWNLINK_MAX_HZ = 10_489_500_000, 10_490_000_000


def downlink_for_uplink(up_hz: float) -> float:
    return up_hz + UP_DOWN_OFFSET_HZ


def uplink_for_downlink(down_hz: float) -> float:
    return down_hz - UP_DOWN_OFFSET_HZ


@dataclass(frozen=True)
class Beacon:
    name: str
    freq_hz: float
    kind: str            # "cw": a carrier (keyed or not); "bpsk": suppressed-carrier BPSK, tracked by squaring


DEFAULT_BEACONS = (
    Beacon("lower CW", 10_489_550_000.0, "cw"),
    Beacon("upper BPSK", 10_489_800_000.0, "bpsk"),
)


@dataclass
class Config:
    sample_rate: float = 2_400_000.0
    center_hz: float = 10_489_750_000.0        # downlink frequency (nominal) at the centre of the IQ stream
    lnb_lo_hz: float = 9_750_000_000.0         # nominal LNB oscillator; only used to compute the tuner frequency
    beacons: tuple = field(default_factory=lambda: DEFAULT_BEACONS)

    @property
    def tuner_hz(self) -> float:
        return self.center_hz - self.lnb_lo_hz

    def baseband(self, rf_hz: float) -> float:
        """Nominal baseband frequency of a downlink frequency, with a perfect LNB and tuner."""
        return rf_hz - self.center_hz


# Band presets for the console. lnb_lo_mhz 0 means no converter: the SDR tunes the band directly (HackRF, Pluto, ...).
# Beacons: up to two; kind "cw" (a carrier) or "bpsk" (suppressed carrier). With none, the lock is off and a manual offset can be set.
PRESETS = {
    "qo100-nb": {"label": "QO-100 NB downlink (LNB)", "center_mhz": 10489.750, "lnb_lo_mhz": 9750.0, "span_khz": 300,
                 "beacons": [{"name": "lower CW", "mhz": 10489.550, "kind": "cw"}, {"name": "upper BPSK", "mhz": 10489.800, "kind": "bpsk"}]},
    "13cm": {"label": "13 cm direct (no converter, no beacon)", "center_mhz": 2400.250, "lnb_lo_mhz": 0.0, "span_khz": 300, "beacons": []},
    "custom": {"label": "Custom", "center_mhz": 144.400, "lnb_lo_mhz": 0.0, "span_khz": 300, "beacons": []},
}


def apply_band(cfg: Config, center_mhz: float, lnb_lo_mhz: float, beacons: list) -> None:
    """Change the band of an existing Config in place (the same object is shared by the engine and the web app)."""
    cfg.center_hz = float(center_mhz) * 1e6
    cfg.lnb_lo_hz = float(lnb_lo_mhz) * 1e6
    out = []
    for b in beacons[:2]:
        if b.get("mhz"):
            out.append(Beacon(b.get("name") or f"beacon {len(out) + 1}", float(b["mhz"]) * 1e6, b.get("kind") if b.get("kind") in ("cw", "bpsk") else "cw"))
    cfg.beacons = tuple(out)
