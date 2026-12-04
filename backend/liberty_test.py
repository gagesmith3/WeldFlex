"""Settings for the Admin page's Liberty Test: a two-point fire cycle.

The battery-powered Liberty welder gun is mounted on the robot and wired to
the same weld-trigger cable as the normal process (DO0). The test cycles
between two points taught on the controller: straight down from
`liberty_air` to `liberty_ground`, fire, and straight back up. It runs
programs/liberty_test.lua through the job manager like any other run, so
Live/Dry is picked for every run and the run is tracked and recorded.

The Liberty gun sends nothing back, so there is no DI check: a live run fires
blind. Dry runs the same motion without pulsing DO0.

Kept in its own JSON file, like weld_tuning, rather than in recipes.json: that
file is the HMI's live part library.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SETTINGS_PATH = Path(__file__).resolve().parent / "liberty_test.json"

# The controller's point names, taught by hand with tool 2 / wobj 2.
AIR_POINT = "liberty_air"
GROUND_POINT = "liberty_ground"
POINT_NAMES = (AIR_POINT, GROUND_POINT)
# How far below zerozero (the bed surface) Move to Air accepts the head or a
# Liberty point, in mm. The Points page refuses anything under -20 mm as a frame
# mismatch, but the Liberty spot may be on a stand off the bed.
MIN_Z_REL_MM = float(os.getenv("WELDFLEX_LIBERTY_MIN_Z_MM", "-250"))

# part_id a Liberty run is recorded under. It matches no recipe.
PART_ID = "__liberty_test__"
PART_NAME = "Liberty Test"

# Bounds. Speed is the controller's % for the Lin moves.
SPEED_MIN, SPEED_MAX, SPEED_DEFAULT = 1, 50, 10
# Settle at ground before firing, and wait after firing before lifting.
DWELL_MIN_MS, DWELL_MAX_MS = 0, 10_000
SETTLE_DEFAULT_MS = 500
AFTER_FIRE_DEFAULT_MS = 1000
CYCLES_MIN, CYCLES_MAX, CYCLES_DEFAULT = 1, 1000, 100


def _int_in(label: str, value, lo: int, hi: int, unit: str = "") -> int:
    text = str(value).strip()
    try:
        number = float(text)
    except ValueError:
        raise ValueError(f"{label} must be a whole number, got {text!r}") from None
    if not number.is_integer() or not lo <= number <= hi:
        raise ValueError(f"{label} must be a whole number from {lo} to {hi}{unit}, got {text}")
    return int(number)


def parse_cycles(value) -> int:
    return _int_in("Cycles", value, CYCLES_MIN, CYCLES_MAX)


@dataclass(frozen=True)
class LibertySettings:
    """One Liberty Test setup. Out-of-range values are refused."""

    speed: int = SPEED_DEFAULT
    settle_ms: int = SETTLE_DEFAULT_MS
    after_fire_ms: int = AFTER_FIRE_DEFAULT_MS
    cycles: int = CYCLES_DEFAULT

    def __post_init__(self) -> None:
        object.__setattr__(self, "speed", _int_in("Speed", self.speed, SPEED_MIN, SPEED_MAX, " %"))
        object.__setattr__(self, "settle_ms", _int_in(
            "Settle time", self.settle_ms, DWELL_MIN_MS, DWELL_MAX_MS, " ms"))
        object.__setattr__(self, "after_fire_ms", _int_in(
            "After-fire wait", self.after_fire_ms, DWELL_MIN_MS, DWELL_MAX_MS, " ms"))
        object.__setattr__(self, "cycles", parse_cycles(self.cycles))

    def to_dict(self) -> dict[str, int]:
        return {"speed": self.speed, "settle_ms": self.settle_ms,
                "after_fire_ms": self.after_fire_ms, "cycles": self.cycles}


def load(path: str | os.PathLike | None = None) -> LibertySettings:
    """The saved settings, or the defaults for any that are missing or unusable."""
    path = Path(path or SETTINGS_PATH)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return LibertySettings()
    except (OSError, ValueError) as exc:
        log.warning("liberty test settings unreadable, using defaults: %s", exc)
        return LibertySettings()
    if not isinstance(saved, dict):
        return LibertySettings()
    values = {}
    for name in LibertySettings.__dataclass_fields__:
        if name not in saved:
            continue
        try:
            LibertySettings(**{name: saved[name]})
        except (TypeError, ValueError) as exc:
            log.warning("liberty test %s ignored, using the default: %s", name, exc)
            continue
        values[name] = saved[name]
    return LibertySettings(**values)


def save(settings: LibertySettings, path: str | os.PathLike | None = None) -> None:
    path = Path(path or SETTINGS_PATH)
    tmp_path = path.with_name(path.name + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(settings.to_dict(), f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)
