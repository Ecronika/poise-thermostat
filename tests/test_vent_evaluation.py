"""#15 C/D: the evaluation layer and the package-D rules, proven against
the frozen pre-refactor table (``tests/vent_legacy_oracle.py``).

Package D is specified here as the old table plus exactly four changes:

1. the 48-h mean opens nothing (old rule 1 off),
2. a protection episode with ``mould_engaged`` or >= 6 wet hours is named
   ``mold_risk`` (alert when the floor binds or is capped),
3. at the thermal floor with the window shut an opening reason becomes
   ``discourage/thermal_floor``, naming the held-back reason and keeping
   an ``alert`` — including the protection risk an enforced floor at the
   cooling edge keeps from becoming an opening reason,
4. an opening reason beats the END of the protection episode.

(The moisture line moves to the zone's RH bound at the seam, and the comfort
hold reads the comfort reason's own latch instead of "any advice open"; both
tables get the same values for these, so they are no difference here — the
targeted sequence tests below pin them.) Two seeded sweeps,
random and snapped onto every threshold; ADR-0074 names 400 000 + 400 000,
CI runs a share (``POISE_VENT_SWEEP`` scales it).
"""

from __future__ import annotations

import os
import random
from typing import Any

from custom_components.poise.comfort.ventilation import (
    VentConfig,
    VentilationAdvice,
    advice_transition,
    evaluate_ventilation,
    resolve,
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
    "prev_moisture_comfort",
    "cool_capable",
    "fan_capable",
    "prev_heat_out",
    "prev_moisture_airing",
    "prev_moisture_protect",
    "cool_edge_protected",
    "surface_needs_warmer",
    "prev_protect_blocked",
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
    x["mould_wet_hours"] = rng.uniform(0.0, 12.0)
    x["mould_engaged"] = rng.random() < 0.2
    return x


def _snap(x: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    """Put one quantity exactly on (or a hair beside) one table threshold."""
    e = rng.choice(_EPS)
    c = _CFG
    choice = rng.randrange(12)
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
    elif choice == 10:  # both humidity readings gone
        x["w_in_gm3"] = x["w_out_gm3"] = None
    else:  # #15 D escalation edge
        x["mould_wet_hours"], x["mould_engaged"] = c.sustained_wet_h + e, False
    return x


_OLD_CFG = VentConfig(surface_limit_pct=1e9)  # change 1: old rule 1 off


def _legacy(x: dict[str, Any]) -> VentilationAdvice:
    new_only = ("mould_wet_hours", "mould_engaged", "prev_protect_blocked")
    old = {k: v for k, v in x.items() if k not in new_only}
    # the old table read its comfort hold from "any advice open"; the new one
    # from the comfort reason's own latch — same input, new source (seam)
    old["prev_advice_active"] = old.pop("prev_moisture_comfort")
    return legacy_ventilation_advise(**old, cfg=_OLD_CFG)


def _protect_risk(x: dict[str, Any], *, shown: bool = False) -> bool:
    rh, limit, w_in, w_out = (
        x["rh_pct"],
        x["rh_max_safe_pct"],
        x["w_in_gm3"],
        x["w_out_gm3"],
    )
    if rh is None or limit is None or w_in is None or w_out is None:
        return False
    held = x["prev_moisture_protect"] or (shown and x.get("prev_protect_blocked"))
    hold = _CFG.delta_off_gm3 if held else _CFG.delta_on_gm3
    return rh > limit and w_in - w_out >= hold


def _protection(x: dict[str, Any], delta: float | None) -> VentilationAdvice:
    if x["mould_engaged"] or x["mould_wet_hours"] >= _CFG.sustained_wet_h - 1e-9:
        alert = x["mold_floor_binding"] or x["mold_capped"]
        return VentilationAdvice(
            "open", "mold_risk", "alert" if alert else "warn", delta
        )
    return VentilationAdvice("open", "moisture_protect", "warn", delta)


def _expected(x: dict[str, Any]) -> VentilationAdvice:
    """Package D, written as the old table plus its four changes."""
    old = _legacy(x)
    if old.reason == "moisture_protect" and (
        x["mould_engaged"] or x["mould_wet_hours"] >= _CFG.sustained_wet_h - 1e-9
    ):
        alert = x["mold_floor_binding"] or x["mold_capped"]
        old = VentilationAdvice(
            "open", "mold_risk", "alert" if alert else "warn", old.delta_gm3
        )
    held = [old] if old.action == "open" else []
    protect_open = old.action == "open" and old.reason in (
        "moisture_protect",
        "mold_risk",
    )
    if _protect_risk(x, shown=True) and not protect_open:  # #24: risk stays shown
        held.insert(0, _protection(x, old.delta_gm3))
    floor_shut = x["room_at_thermal_floor"] and not x["window_open"]
    if held and old.action != "discourage" and floor_shut:
        level = "alert" if any(h.level == "alert" for h in held) else "warn"
        return VentilationAdvice(
            "discourage", "thermal_floor", level, old.delta_gm3, held[0].reason
        )
    if (old.action, old.reason) == ("close", "target_reached") and x[
        "prev_moisture_protect"
    ]:
        # change 4: without the protection end, what would stand instead?
        rest = _legacy({**x, "prev_moisture_protect": False})
        if rest.action == "open":
            return rest
    return old


def _check(x: dict[str, Any]) -> None:
    ev = evaluate_ventilation(**x)
    got = ventilation_advise(**x)
    assert got == resolve(ev) == _expected(x), x
    assert all(v.action in ("open", "close", "discourage") for v in ev.verdicts)
    assert ev.idle.action == "idle"
    reasons = [v.reason for v in ev.verdicts]
    # an END never stands beside its own still-valid reason, nothing twice
    assert not ("heat_out" in reasons and "cooled_off" in reasons), x
    protect = {"moisture_protect", "mold_risk"}
    assert not (protect & set(reasons) and "target_reached" in reasons), x
    assert len(protect & set(reasons)) <= 1, x
    assert len(reasons) == len(set(reasons)), x
    # D acceptance: no opening prompt over a protective close or at the floor
    if ev.hard_close is not None or ev.soft_veto is not None:
        assert got.action != "open", x
    if x["room_at_thermal_floor"]:
        assert got.action != "open", x


def test_random_sweep_matches_the_package_d_spec() -> None:
    rng = random.Random(20261219)
    for _ in range(_N):
        _check(_random_inputs(rng))


def test_threshold_sweep_matches_the_package_d_spec() -> None:
    rng = random.Random(20261220)
    for _ in range(_N):
        _check(_snap(_random_inputs(rng), rng))


def test_n2_kitchen_closes_instead_of_opening() -> None:
    """#15 D: the N2 kitchen with the window already open — the protection
    close wins over every opening reason, which stay visible."""
    ev = evaluate_ventilation(
        **_base(
            w_in_gm3=12.0,
            w_out_gm3=6.0,
            surface_rh_mean_pct=78.0,
            occupied=True,
            prev_moisture_comfort=False,
            rh_pct=66.0,
            rh_max_safe_pct=62.0,
            surface_needs_warmer=True,
        )
    )
    assert (resolve(ev).action, resolve(ev).reason) == ("close", "mold_guard")
    assert ev.open_reasons == ("moisture_protect", "moisture_out")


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
        prev_moisture_comfort=False,
    )
    assert ev.verdicts == ()
    assert ev.hard_close is None and ev.soft_veto is None
    assert resolve(ev) == ev.idle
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
        "prev_moisture_comfort": True,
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
            prev_moisture_comfort=True,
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


def _advice(**over: Any) -> tuple[str, str, str]:
    a = ventilation_advise(**_base(window_open=False, **over))
    return a.action, a.reason, a.level


def test_an_elevated_mean_alone_opens_nothing() -> None:
    """#15 D acceptance: mean far over the old 75 % line, room under its
    ceiling and under the comfort bound -> no open advice."""
    assert _advice(surface_rh_mean_pct=90.0, rh_pct=55.0, w_out_gm3=6.0)[0] == "idle"


def test_a_lasting_protection_escalates_to_mold_risk() -> None:
    assert _advice(mould_wet_hours=5.9) == ("open", "moisture_protect", "warn")
    assert _advice(mould_wet_hours=6.0) == ("open", "mold_risk", "warn")
    assert _advice(mould_engaged=True) == ("open", "mold_risk", "warn")
    assert _advice(mould_engaged=True, mold_capped=True) == (
        "open",
        "mold_risk",
        "alert",
    )


def test_at_the_thermal_floor_no_opening_is_prompted() -> None:
    """#15 D admissibility: shut window -> keep closed, the risk visible;
    open window -> close (rule 5a, unchanged)."""
    assert _advice(room_at_thermal_floor=True) == (
        "discourage",
        "thermal_floor",
        "warn",
    )
    ev = evaluate_ventilation(**_base(window_open=False, room_at_thermal_floor=True))
    assert ev.open_reasons == ("moisture_protect",)
    opened = ventilation_advise(**_base(room_at_thermal_floor=True))
    assert (opened.action, opened.reason) == ("close", "thermal_floor")


def test_comfort_airing_waits_for_the_rh_bound() -> None:
    """#15 D: ``moisture_out`` from the comfort upper bound (60 % default)."""
    room = {"rh_max_safe_pct": 90.0, "occupied": True, "prev_moisture_comfort": False}
    assert _advice(rh_pct=59.9, **room)[:2] == ("idle", "no_gain")
    assert _advice(rh_pct=60.0, **room)[:2] == ("open", "moisture_out")


def test_free_cooling_outlasts_the_end_of_a_protection_airing() -> None:
    """#23 review, D resolver: the protection end and a valid free-cooling
    reason at once -> the airing goes on for the other reason."""
    a = ventilation_advise(
        **_base(
            w_in_gm3=10.0,
            w_out_gm3=8.0,
            rh_pct=40.0,
            room_c=27.0,
            room_decide_c=27.0,
            t_out_c=19.0,
            prev_moisture_protect=True,
        )
    )
    assert (a.action, a.reason) == ("open", "heat_out")


def test_escalation_refreshes_the_notification_without_an_event() -> None:
    """#15 D: ``moisture_protect`` -> ``mold_risk`` is one episode."""
    em = advice_transition(
        "open",
        "open",
        notify_opt_in=True,
        prev_reason="moisture_protect",
        reason="mold_risk",
        prev_level="warn",
        level="warn",
    )
    assert (em.fire_event, em.notify_create, em.notify_dismiss) == (False, True, False)


def _sequence(*ticks: dict[str, Any]) -> list[tuple[str, str, str, str | None]]:
    """Run ticks through the table with the seam's feedback (shadows): the
    previous published reason and the comfort reason's own latch."""
    prev, latch, blocked, out = "", False, None, []
    for over in ticks:
        x = _base(
            window_open=False,
            prev_protect_blocked=blocked in ("moisture_protect", "mold_risk"),
            prev_moisture_protect=prev in ("moisture_protect", "mold_risk"),
            prev_moisture_airing=prev == "moisture_out",
            prev_heat_out=prev == "heat_out",
            prev_moisture_comfort=latch,
        )
        x.update(over)
        ev = evaluate_ventilation(**x)
        v = resolve(ev)
        latch, prev, blocked = "moisture_out" in ev.open_reasons, v.reason, v.blocked
        out.append((v.action, v.reason, v.level, v.blocked))
    return out


_PROTECT = {"rh_pct": 65.0, "rh_max_safe_pct": 63.0, "w_in_gm3": 11.2, "w_out_gm3": 7.2}
# protection gone, comfort met except its own entry: delta 2.0 < 3.0
_COMFORT_2 = {
    "occupied": True,
    "rh_pct": 62.0,
    "rh_max_safe_pct": 64.0,
    "w_in_gm3": 10.7,
    "w_out_gm3": 8.7,
}


def test_protection_hands_no_hold_line_to_the_comfort_entry() -> None:
    """#15 D review (P1): a comfort reason valid for the first time needs its
    own entry (3.0 g/m³), whatever other reason was open before."""
    assert _sequence(_PROTECT, _COMFORT_2)[1][0] == "idle"
    escalated = _sequence({**_PROTECT, "mould_wet_hours": 7.0}, _COMFORT_2)
    assert escalated[0][1] == "mold_risk"
    assert escalated[1][0] == "idle"


def test_free_cooling_hands_no_hold_line_to_the_comfort_entry() -> None:
    summer = {
        "w_in_gm3": 10.0,
        "w_out_gm3": 8.0,
        "rh_pct": 40.0,
        "room_c": 27.0,
        "room_decide_c": 27.0,
        "t_out_c": 19.0,
        "occupied": True,
    }
    run = _sequence(summer, {**summer, "rh_pct": 62.0})
    assert [r[1] for r in run] == ["heat_out", "heat_out"]
    ev = evaluate_ventilation(
        **_base(
            window_open=False,
            prev_heat_out=True,
            prev_moisture_comfort=False,
            **{**summer, "rh_pct": 62.0},
        )
    )
    assert "moisture_out" not in ev.open_reasons


def test_a_running_comfort_airing_holds_down_to_its_own_line() -> None:
    start = {**_COMFORT_2, "w_out_gm3": 7.2}  # delta 3.5: entry
    run = _sequence(start, _COMFORT_2)  # delta 2.0: hold
    assert [r[1] for r in run] == ["moisture_out", "moisture_out"]


def test_a_blocked_mould_risk_stays_visible_and_urgent() -> None:
    """#15 D review (P2): at the floor the advice keeps the reason it holds
    back, and a capped floor keeps its ``alert``."""
    run = _sequence(
        {
            **_PROTECT,
            "room_at_thermal_floor": True,
            "mould_engaged": True,
            "mold_capped": True,
        }
    )
    assert run == [("discourage", "thermal_floor", "alert", "mold_risk")]
    plain = _sequence({**_PROTECT, "room_at_thermal_floor": True})
    assert plain == [("discourage", "thermal_floor", "warn", "moisture_protect")]


def test_six_wet_hours_from_minute_steps_escalate_on_time() -> None:
    """#15 D review (P3): 360 real one-minute steps of the dose land a hair
    under 6.0 h; the escalation still happens at the sixth hour."""
    from custom_components.poise.comfort.mould_risk import evaluate

    idx, wet, dry = 1.0, 0.0, 0.0
    for _ in range(360):
        r = evaluate(
            t_room=20.0,
            rh_room=85.0,
            t_out=0.0,
            index=idx,
            wet_hours=wet,
            dry_hours=dry,
            dt_h=1 / 60,
            was_engaged=False,
        )
        idx, wet, dry = r.index, r.wet_hours, r.dry_hours
    assert wet != 6.0 and abs(wet - 6.0) < 1e-9
    assert _sequence({**_PROTECT, "mould_wet_hours": wet})[0][1] == "mold_risk"


def test_a_comfort_reason_under_protection_keeps_its_own_latch() -> None:
    """Review of #24: comfort valid while protection wins -> when protection
    ends, comfort holds at its own line (it was valid, only outranked)."""
    both = {**_PROTECT, "occupied": True}  # protection AND comfort (delta 4.0)
    run = _sequence(both, _COMFORT_2)
    assert [r[1] for r in run] == ["moisture_protect", "moisture_out"]


def test_a_protected_cooling_edge_does_not_hide_the_risk() -> None:
    """Review of #24, winter case: the enforced floor holds the cooling edge
    (no opening reason by N7/N9), it is capped and the room sits on it ->
    keep closed, the mould risk named and urgent."""
    run = _sequence(
        {
            **_PROTECT,
            "room_at_thermal_floor": True,
            "cool_edge_protected": True,
            "mould_engaged": True,
            "mold_capped": True,
        }
    )
    assert run == [("discourage", "thermal_floor", "alert", "mold_risk")]
    ev = evaluate_ventilation(
        **_base(window_open=False, cool_edge_protected=True, **_PROTECT)
    )
    assert ev.open_reasons == ()  # N7/N9 unchanged: still no opening reason


def test_a_blocked_risk_holds_on_its_own_line() -> None:
    """Review of #24 (P3): at the floor the shown risk holds down to
    delta_off over ticks instead of flickering around delta_on — and a
    held-back risk lowers no line for a later opening reason."""
    floor = {
        **_PROTECT,
        "room_at_thermal_floor": True,
        "cool_edge_protected": True,
        "mould_engaged": True,
    }
    w_in = _PROTECT["w_in_gm3"]
    run = _sequence(*({**floor, "w_out_gm3": w_in - d} for d in (3.5, 2.8, 3.1, 2.9)))
    assert {(r[0], r[1], r[3]) for r in run} == {
        ("discourage", "thermal_floor", "mold_risk")
    }
    # the room leaves the floor (no protected edge): the risk may open again
    # only from its own entry line, not from the display's hold line
    warm = {**_PROTECT, "mould_engaged": True, "w_out_gm3": w_in - 2.8}
    after = _sequence({**floor, "w_out_gm3": w_in - 3.5}, warm)
    assert after[1][0] == "idle"
