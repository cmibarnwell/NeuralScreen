"""The work envelope: the slider's reachable top is a cap the app owns.

The wall-map of 2026-12-15 measured feature 18 clean from 2560x1440 all the
way up to 7680x2160 on Ada - the "2560x1440 wall" the README quotes was never
a limit of the model DLL, it was the app's own per-dimension clamp
(WORK_MAX_W/WORK_MAX_H) feeding the slider, and the ladder it produced only
ever offered integer downscale steps. On a 32:9 frame that stranded the user
between 2560x720 and native, with nothing reachable in between.

These tests pin the replacement: a configurable envelope (per-dimension cap +
total-pixel cap, defaults 5120 / 9 MPix), a raw work_size pin that overrides
the slider, config validation that cannot smuggle anything past the 8192 px
hard ceiling, and the shm budget that follows the same numbers. The exact
1080p/1440p behaviour of the old clamp must not move - only the ceiling.
"""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "app"))

try:  # Windows-only imports the modules pull in; the maths below needs neither
    import winapi  # noqa: F401
except Exception:  # noqa: BLE001 - non-Windows: winapi raises on ctypes.WinDLL
    import types

    class _Stub(types.ModuleType):
        """Any `from winapi import something` resolves to a no-op callable."""

        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return lambda *a, **k: None

    for _name in ("winapi", "overlay_ui", "winreg"):
        if _name not in sys.modules:
            sys.modules[_name] = _Stub(_name)

from settings_io import (  # noqa: E402
    WORK_AREA_DEFAULT_MPIX, WORK_DIM_DEFAULT, WORK_DIM_HARD_MAX,
    _work_size, parse_work_size, work_envelope, work_pixel_budget,
    work_scale_cap)


class _St:
    """The few attributes work_scale_cap reads off the app state."""

    def __init__(self, width, height, cfg=None):
        self.width = width
        self.height = height
        self.cfg = cfg if cfg is not None else {}


# --- the old behaviour must not move ---------------------------------------

def test_1080p_scale_unchanged():
    # 1920x1080 at 0.65 was (1248, 702) under the old clamp and must stay so.
    assert _work_size(1920, 1080, 0.65, 1) == (1248, 702)


def test_cascade_steps_down_only_at_one_to_one():
    # Pass count > 1 at 1:1 steps the size down by 2 px to engage the
    # residual path (#110) - it never divides by the pass count.
    assert _work_size(1280, 720, 1.0, 1) == (1280, 720)
    assert _work_size(1280, 720, 1.0, 4) == (1278, 718)
    # A scaled size already differs from the frame: no step-down needed.
    assert _work_size(1280, 720, 0.5, 4) == (640, 360)


def test_work_never_exceeds_frame():
    assert _work_size(1280, 720, 1.0, 1) == (1280, 720)
    assert _work_size(1280, 720, 2.0, 1) == (1280, 720)  # a >1 scale clamps


# --- the unlock: 32:9 and 4K get real intermediate sizes --------------------

def test_32_9_super_ultrawide_intermediate():
    # The Admiral's frame: 7680x2160. The old per-dimension 2560 cap made the
    # reachable top 2560x720 (scale 0.35, the floor). The envelope's 5120
    # per-dimension cap puts 3840x1080 and friends inside the slider range.
    assert _work_size(7680, 2160, 0.5, 1) == (3840, 1080)
    assert _work_size(7680, 2160, 0.35, 1) == (2688, 756)
    # Scale 1.0 is bounded by the per-dimension edge of the envelope:
    # k = 5120/7680 -> 5120x1440 (7.37 MPix, inside the 9 MPix area cap).
    assert _work_size(7680, 2160, 1.0, 1) == (5120, 1440)


def test_4k_native_reachable():
    # 3840x2160 fits the envelope at scale 1.0 - full native processing.
    assert _work_size(3840, 2160, 1.0, 1) == (3840, 2160)


def test_area_cap_bounds_wide_frames():
    # 4000x2000 (8 MPix) under a 4 MPix budget is area-bound:
    # k = sqrt(4/8) -> 2828x1414, truncation keeps it under the budget.
    cfg = {"work_dim_max": 8192, "work_area_mpix": 4.0}
    assert _work_size(4000, 2000, 1.0, 1, cfg=cfg) == (2828, 1414)


def test_custom_dim_cap():
    cfg = {"work_dim_max": 3840, "work_area_mpix": 16.0}
    w, h = _work_size(7680, 2160, 1.0, 1, cfg=cfg)
    assert (w, h) == (3840, 1080)  # k = 3840/7680 = 0.5 exactly


# --- the raw pin -------------------------------------------------------------

def test_raw_pin_overrides_slider_and_envelope():
    cfg = {"work_size": "3840x1080", "work_dim_max": 2560}
    # The pin wins over the envelope (documented: raw means raw), but is
    # still held to the frame and the 8192 px hard ceiling.
    assert _work_size(7680, 2160, 0.2, 1, cfg=cfg) == (3840, 1080)


def test_raw_pin_above_hard_ceiling_falls_back_to_slider():
    # "99999x99999" is no size the worker could ever run: unparsable, the
    # slider rules - and the envelope bounds where that lands.
    assert _work_size(3840, 2160, 1.0, 1, {"work_size": "99999x99999"}) == (3840, 2160)


def test_raw_pin_larger_than_frame_clamps_to_frame():
    # A pin bigger than the frame is held to the frame - and, being raw,
    # it bypasses the envelope by design (raw means raw).
    assert _work_size(7680, 2160, 1.0, 1, {"work_size": "8000x8000"}) == (7680, 2160)


def test_raw_pin_bad_values_fall_through():
    for bad in ("", "abc", "3840", "-5x100", None, 3840):
        assert parse_work_size(bad, 7680, 2160) is None, bad


def test_raw_pin_tiny_size_hits_the_processing_floor():
    # The floor in resolution_limits still applies to a raw pin: 64x64 on
    # 1080p is raised to the 256x144 minimum, source aspect kept.
    assert _work_size(1920, 1080, 1.0, 1, {"work_size": "64x64"}) == (256, 144)


# --- envelope helpers ---------------------------------------------------------

def test_envelope_defaults_and_custom():
    assert work_envelope({}) == (WORK_DIM_DEFAULT, int(WORK_AREA_DEFAULT_MPIX * 1e6))
    assert work_envelope({"work_dim_max": 2560, "work_area_mpix": 3.7}) == (2560, 3_700_000)
    # Garbage falls back per-field: a bad dim takes the default, a negative
    # area takes the old 2560x1440 floor - never zero, never a raise.
    assert work_envelope({"work_dim_max": "nope", "work_area_mpix": -1}) == (
        WORK_DIM_DEFAULT, 2560 * 1440)


def test_work_scale_cap_reaches_envelope_edge():
    # 32:9: the cap is the scale that lands on the envelope edge, floored to
    # the slider step. 5120/7680 = 0.667 -> 0.65 (the area edge 0.737 is not
    # the binding one here).
    assert work_scale_cap(_St(7680, 2160)) == 0.65
    # 1080p: native is inside the envelope, the slider reaches 1.0.
    assert work_scale_cap(_St(1920, 1080)) == 1.0
    # A raw pin owns the size: the slider range stays honest at 1.0.
    assert work_scale_cap(_St(7680, 2160, {"work_size": "3840x1080"})) == 1.0


def test_shm_budget_follows_envelope():
    assert work_pixel_budget({}, 7680, 2160) == 9_000_000
    assert work_pixel_budget({"work_area_mpix": 4.0}, 4000, 2000) == 4_000_000
    assert work_pixel_budget({"work_dim_max": 1024}, 4000, 2000) == 1024 * 1024
    # The area is capped at 64 MPix however greedy the config, and the
    # budget never exceeds the envelope's own per-dimension square.
    assert work_pixel_budget({"work_area_mpix": 1e9}, 1920, 1080) == 5120 * 5120
    # A raw pin outranks the envelope: the budget follows the user.
    assert work_pixel_budget({"work_size": "6000x2000"}, 7680, 2160) == 12_000_000


def test_hard_ceiling_is_the_only_absolute():
    assert WORK_DIM_HARD_MAX == 8192
    # Even a hostile envelope cannot push past the hard ceiling per dimension.
    cfg = {"work_dim_max": 100000, "work_area_mpix": 1e9}
    w, h = _work_size(20000, 20000, 1.0, 1, cfg=cfg)
    assert w <= WORK_DIM_HARD_MAX and h <= WORK_DIM_HARD_MAX


def main():
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    for name, fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - report, do not crash the suite
            failures.append(f"{name}: {exc!r}")
    if failures:
        for f in failures:
            print("FAIL:", f)
        return 1
    print(f"OK: {len(tests)} envelope checks pass (defaults unchanged, "
          f"32:9 unlocked, raw pin held to the hard ceiling)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
