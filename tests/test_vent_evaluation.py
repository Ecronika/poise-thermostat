"""#15 C (ADR-0074 step 2): the evaluation layer is behaviour-neutral.

``resolve_legacy(evaluate_ventilation(x))`` must equal the frozen pre-refactor
table (``tests/vent_legacy_oracle.py``) for every input. Two seeded sweeps:
random inputs and inputs snapped onto every threshold of the table. The
existing regression cases (``test_feuchte_achse`` and friends) run through
``ventilation_advise`` unchanged and are the third leg of the proof.

ADR-0074 names 400 000 + 400 000 cases; CI runs a seeded share of that
(``POISE_VENT_SWEEP`` scales it, e.g. ``POISE_VENT_SWEEP=400000``).
"""

from __future__ import annotations

import os
import random
from typing import Any

from custom_components.poise.comfort.ventilation import (
    VentConfig,
    evaluate_ventilation,
    resolve_legacy,
    ventilation_advise,
)
from tests.vent_legacy_oracle import legacy_ventilation_advise

_N = int(os.environ.get("POISE_VENT_SWEEP", "20000"))
_CFG = VentConfig()
_BOOLS = (
    "mold_floor_binding",
    "mold_capped",
    "room_at_thermal_floor",
    "window_open",
    "occupied",
    "prev_advice_active",
    "cool_capable",
    "fan_capable",
    "prev_heat_out",
    "prev_moisture_airing",
    "prev_moisture_protect",
    "cool_edge_protected",
    "surface_needs_warmer",
)
_RANGES = {
    "w_in_gm3": (3.0, 20.0),
    "w_out_gm3": (1.0, 18.0),
    "surface_rh_mean_pct": (50.0, 95.0),
    "co2_ppm": (400.0, 2000.0),
    "rh_pct": (15.0, 95.0),
    "room_c": (15.0, 32.0),
    "room_decide_c": (15.0, 32.0),
    "cool_edge_c": (22.0, 28.0),
    "t_out_c": (-10.0, 35.0),
    "surface_rh_pct": (40.0, 100.0),
    "rh_max_safe_pct": (40.0, 90.0),
    "critical_rh_pct": (70.0, 100.0),
}
_EPS = (-0.05, -1e-9, 0.0, 1e-9, 0.05)


def _random_inputs(rng: random.Random) -> dict[str, Any]:
    x: dict[str, Any] = {k: rng.random() < 0.5 for k in _BOOLS}
    for k, (lo, hi) in _RANGES.items():
        x[k] = None if rng.random() < 0.1 else rng.uniform(lo, hi)
    return x


def _snap(x: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    """Put one quantity exactly on (or a hair beside) one table threshold."""
    e = rng.choice(_EPS)
    c = _CFG
    choice = rng.randrange(11)
    w_in = x["w_in_gm3"] if x["w_in_gm3"] is not None else 10.0
    room = x["room_c"] if x["room_c"] is not None else 22.0
    if choice == 0:  # delta on every moisture/free-cooling edge
        edge = rng.choice(
            (0.0, c.delta_on_gm3, c.delta_off_gm3, -c.heat_out_humid_guard_gm3)
        )
        x["w_in_gm3"], x["w_out_gm3"] = w_in, w_in - edge - e
    elif choice == 1:
        x["w_in_gm3"] = rng.choice((c.moist_gm3, c.dry_warn_gm3)) + e
    elif choice == 2:
        x["rh_pct"] = rng.choice((c.moist_rh_pct, c.dry_warn_rh_pct)) + e
    elif choice == 3:
        limit = x["rh_max_safe_pct"] if x["rh_max_safe_pct"] is not None else 60.0
        x["rh_max_safe_pct"], x["rh_pct"] = limit, limit + e
    elif choice == 4:
        x["surface_rh_mean_pct"] = c.surface_limit_pct - c.surface_margin_pp + e
    elif choice == 5:
        crit = x["critical_rh_pct"] if x["critical_rh_pct"] is not None else 80.0
        x["critical_rh_pct"] = crit
        x["surface_rh_mean_pct"] = crit - c.mold_guard_margin_pp + e
    elif choice == 6:
        dt = rng.choice((c.heat_out_dt_on_k, c.heat_out_dt_off_k))
        x["room_c"], x["t_out_c"] = room, room - dt + e
    elif choice == 7:
        edge = x["cool_edge_c"] if x["cool_edge_c"] is not None else 25.0
        x["cool_edge_c"], x["room_decide_c"] = edge, edge + e
    elif choice == 8:
        x["co2_ppm"] = c.co2_ppm + e
    elif choice == 9:  # room_decide absent -> the air temperature decides
        edge = x["cool_edge_c"] if x["cool_edge_c"] is not None else 25.0
        x["cool_edge_c"], x["room_decide_c"], x["room_c"] = edge, None, edge + e
    else:  # both humidity readings gone
        x["w_in_gm3"] = x["w_out_gm3"] = None
    return x


def _check(x: dict[str, Any]) -> None:
    legacy = legacy_ventilation_advise(**x)
    ev = evaluate_ventilation(**x)
    assert resolve_legacy(ev) == legacy, x
    assert ventilation_advise(**x) == legacy, x
    # the extra information is consistent with the verdicts it came from
    assert all(v.action in ("open", "close", "discourage") for v in ev.verdicts)
    assert ev.idle.action == "idle"
    if legacy.reason in ("mold_guard", "thermal_floor") and legacy.action == "close":
        assert ev.hard_close == legacy.reason
    if legacy.reason == "too_dry":
        assert ev.soft_veto == "too_dry"
    if legacy.action == "open":
        assert ev.open_reasons[0] == legacy.reason
    # #15 C review: an END never stands beside its own still-valid reason,
    # and no verdict is listed twice.
    reasons = [v.reason for v in ev.verdicts]
    assert not ("heat_out" in reasons and "cooled_off" in reasons), x
    assert not ("moisture_protect" in reasons and "target_reached" in reasons), x
    assert len(reasons) == len(set(reasons)), x


def test_random_sweep_equals_the_legacy_table() -> None:
    rng = random.Random(20261219)
    for _ in range(_N):
        _check(_random_inputs(rng))


def test_threshold_sweep_equals_the_legacy_table() -> None:
    rng = random.Random(20261220)
    for _ in range(_N):
        _check(_snap(_random_inputs(rng), rng))


def test_the_evaluation_keeps_what_the_winner_hides() -> None:
    """The N2 kitchen shape: an elevated mean with drier air outside wins as
    ``open/mold_risk`` while the protective close is valid too. The legacy
    winner hides the close; the evaluation shows both (input for #15 D)."""
    x: dict[str, Any] = {
        "w_in_gm3": 12.0,
        "w_out_gm3": 6.0,
        "surface_rh_mean_pct": 78.0,
        "mold_floor_binding": False,
        "mold_capped": False,
        "room_at_thermal_floor": False,
        "co2_ppm": None,
        "window_open": True,
        "occupied": True,
        "prev_advice_active": False,
        "rh_pct": 66.0,
        "rh_max_safe_pct": 62.0,
        "surface_needs_warmer": True,
    }
    ev = evaluate_ventilation(**x)
    assert resolve_legacy(ev).reason == "mold_risk"
    assert ev.hard_close == "mold_guard"
    assert ev.open_reasons == ("mold_risk", "moisture_protect", "moisture_out")


def test_nothing_valid_resolves_to_the_idle_cause() -> None:
    ev = evaluate_ventilation(
        w_in_gm3=None,
        w_out_gm3=None,
        surface_rh_mean_pct=None,
        mold_floor_binding=False,
        mold_capped=False,
        room_at_thermal_floor=False,
        co2_ppm=None,
        window_open=False,
        occupied=False,
        prev_advice_active=False,
    )
    assert ev.verdicts == ()
    assert ev.hard_close is None and ev.soft_veto is None
    assert resolve_legacy(ev) == ev.idle
    assert (ev.idle.action, ev.idle.reason) == ("idle", "no_data")


def _base(**over: Any) -> dict[str, Any]:
    x: dict[str, Any] = {
        "w_in_gm3": 13.8,
        "w_out_gm3": 8.6,
        "surface_rh_mean_pct": 69.38,
        "mold_floor_binding": False,
        "mold_capped": False,
        "room_at_thermal_floor": False,
        "co2_ppm": None,
        "window_open": True,
        "occupied": False,
        "prev_advice_active": True,
        "rh_pct": 69.5,
        "rh_max_safe_pct": 63.3,
        "room_c": 22.4,
        "cool_edge_c": 25.0,
    }
    x.update(over)
    return x


def test_a_running_protection_is_not_also_reached() -> None:
    """#15 C review, N7 bathroom: protection still valid, comfort reason off
    (empty room) -> only ``moisture_protect``, no ``target_reached``."""
    ev = evaluate_ventilation(**_base(prev_moisture_protect=True))
    assert [(v.action, v.reason) for v in ev.verdicts] == [("open", "moisture_protect")]


def test_running_free_cooling_is_not_also_cooled_off() -> None:
    """#15 C review, summer night purge: 27 °C over a 25 °C edge, 19 °C out,
    the episode still valid -> ``heat_out`` without ``cooled_off``."""
    ev = evaluate_ventilation(
        **_base(
            w_in_gm3=10.0,
            w_out_gm3=8.0,
            surface_rh_mean_pct=65.0,
            rh_pct=40.0,
            room_c=27.0,
            room_decide_c=27.0,
            t_out_c=19.0,
            prev_advice_active=True,
            prev_heat_out=True,
        )
    )
    assert [(v.action, v.reason) for v in ev.verdicts] == [("open", "heat_out")]


def test_a_reached_target_is_listed_once() -> None:
    """#15 C review: protection ended AND the gain is below the hold line —
    both end rules hold, one ``target_reached`` is listed."""
    ev = evaluate_ventilation(
        **_base(
            w_out_gm3=12.8,  # delta 1.0 < delta_off 1.5
            rh_pct=60.0,  # under the 63.3 % ceiling: protection gone
            prev_moisture_protect=True,
        )
    )
    assert [(v.action, v.reason) for v in ev.verdicts] == [("close", "target_reached")]
