"""Frozen oracle for #15 C: ``ventilation_advise`` exactly as it stood before
the evaluation layer (v0.197.2, comments stripped by ``ast.unparse``).

ADR-0074 step 2: ``resolve_legacy(evaluate_ventilation(x))`` must equal this
for every input. Never edit it to make a test pass — it IS the old behaviour.
"""

from __future__ import annotations

from custom_components.poise.comfort.ventilation import (
    _DEFAULT,
    VentConfig,
    VentilationAdvice,
)


def legacy_ventilation_advise(
    *,
    w_in_gm3: float | None,
    w_out_gm3: float | None,
    surface_rh_mean_pct: float | None,
    mold_floor_binding: bool,
    mold_capped: bool,
    room_at_thermal_floor: bool,
    co2_ppm: float | None,
    window_open: bool,
    occupied: bool,
    prev_advice_active: bool,
    cfg: VentConfig = _DEFAULT,
    rh_pct: float | None = None,
    room_c: float | None = None,
    room_decide_c: float | None = None,
    cool_edge_c: float | None = None,
    t_out_c: float | None = None,
    cool_capable: bool = False,
    fan_capable: bool = False,
    prev_heat_out: bool = False,
    prev_moisture_airing: bool = False,
    prev_moisture_protect: bool = False,
    surface_rh_pct: float | None = None,
    rh_max_safe_pct: float | None = None,
    critical_rh_pct: float | None = None,
    cool_edge_protected: bool = False,
    surface_needs_warmer: bool = False,
) -> VentilationAdvice:
    have_moisture = w_in_gm3 is not None and w_out_gm3 is not None
    delta = (
        w_in_gm3 - w_out_gm3 if w_in_gm3 is not None and w_out_gm3 is not None else None
    )
    outside_drier = delta is not None and delta > 0.0
    _d = round(delta, 1) if delta is not None else None
    if (
        have_moisture
        and surface_rh_mean_pct is not None
        and (surface_rh_mean_pct >= cfg.surface_limit_pct - cfg.surface_margin_pp)
        and outside_drier
    ):
        level = "alert" if mold_floor_binding or mold_capped else "warn"
        return VentilationAdvice("open", "mold_risk", level, _d)
    threshold = cfg.delta_off_gm3 if prev_advice_active else cfg.delta_on_gm3
    moisture_comfort_condition = (
        occupied
        and delta is not None
        and (delta >= threshold)
        and (w_in_gm3 is not None)
        and (w_in_gm3 > cfg.moist_gm3)
        and (rh_pct is not None)
        and (rh_pct >= cfg.moist_rh_pct)
    )
    moisture_reason_valid = moisture_comfort_condition and (not cool_edge_protected)
    protect_threshold = cfg.delta_off_gm3 if prev_moisture_protect else cfg.delta_on_gm3
    protect_reason_valid = (
        rh_pct is not None
        and rh_max_safe_pct is not None
        and (rh_pct > rh_max_safe_pct)
        and (delta is not None)
        and (delta >= protect_threshold)
        and (not cool_edge_protected)
    )
    own_airing_running = (
        prev_moisture_airing
        and moisture_reason_valid
        or (prev_moisture_protect and protect_reason_valid)
    )
    if (
        window_open
        and (not own_airing_running)
        and surface_needs_warmer
        and (rh_pct is not None)
        and (rh_max_safe_pct is not None)
        and (rh_pct > rh_max_safe_pct)
    ):
        return VentilationAdvice("close", "mold_guard", "warn", _d)
    too_dry = (
        w_in_gm3 is not None
        and w_in_gm3 <= cfg.dry_warn_gm3
        or (rh_pct is not None and rh_pct <= cfg.dry_warn_rh_pct)
    )
    if too_dry and outside_drier:
        return VentilationAdvice(
            "close" if window_open else "discourage", "too_dry", "warn", _d
        )
    if window_open and room_at_thermal_floor:
        return VentilationAdvice("close", "thermal_floor", "warn", _d)
    if protect_reason_valid:
        return VentilationAdvice("open", "moisture_protect", "warn", _d)
    if (
        window_open
        and prev_moisture_protect
        and have_moisture
        and (not moisture_reason_valid)
    ):
        return VentilationAdvice("close", "target_reached", "ok", _d)
    free_cool_zone = not cool_capable and (not fan_capable)
    room_edge_c = room_decide_c if room_decide_c is not None else room_c
    surface_near_limit = (
        surface_rh_mean_pct is not None
        and critical_rh_pct is not None
        and (surface_rh_mean_pct >= critical_rh_pct - cfg.mold_guard_margin_pp)
    )
    if (
        delta is not None
        and free_cool_zone
        and (not cool_edge_protected)
        and (not surface_near_limit)
        and (room_c is not None)
        and (room_edge_c is not None)
        and (cool_edge_c is not None)
        and (t_out_c is not None)
        and (room_edge_c > cool_edge_c)
        and (
            t_out_c
            <= room_c
            - (cfg.heat_out_dt_off_k if prev_heat_out else cfg.heat_out_dt_on_k)
        )
        and (delta >= -cfg.heat_out_humid_guard_gm3)
    ):
        return VentilationAdvice("open", "heat_out", "ok", _d)
    if moisture_reason_valid:
        return VentilationAdvice("open", "moisture_out", "ok", _d)
    if occupied and co2_ppm is not None and (co2_ppm >= cfg.co2_ppm):
        return VentilationAdvice("open", "co2", "ok", _d)
    if window_open and prev_heat_out:
        return VentilationAdvice("close", "cooled_off", "ok", _d)
    if window_open and delta is not None and (delta < cfg.delta_off_gm3):
        return VentilationAdvice("close", "target_reached", "ok", _d)
    return VentilationAdvice(
        "idle", "no_gain" if have_moisture else "no_data", "ok", _d
    )
