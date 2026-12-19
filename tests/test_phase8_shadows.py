"""Phase 8 (S1) — pure tests for ``diagnostics/`` (shadows + collector).

Pins the composition wrappers extracted from the coordinator's finalize/
climate segments (plan 5.6 / SHADOWS-EXTRAKT) against the historical inline
semantics:

* the neutral shadow fallback vs. the healthy assembly differ by EXACTLY the
  two ``compressor_gate_*`` keys (phase-0 finding 3: the available key set
  shrinks by two on a shadow failure),
* ``evaluate_cover_shadow`` dispatches its kernels ONLY through the injected
  ``*_fn`` parameters (the orchestrator resolves ``predict_peak_operative``
  off its owning module at call time — the fault-injection patch surface),
* the F9 dt-cap helper is bit-identical to the four historical inline
  computations,
* ``compose_climate_band``/``build_outcome_diag`` reproduce the historical
  dict assemblies (key ORDER included — the published ``coordinator.data``
  order is observable),
* ``DiagnosticsCollector.safe_collect`` swallows any failure into the
  UNTOUCHED defaults object and logs on the injected channel with the exact
  historical text/level/exc_info.

Hass-free (py310-clean); this suite is the pure-coverage obligation for the
new ``diagnostics``-package modules.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Final

import pytest

from custom_components.poise.comfort.en16798 import Category
from custom_components.poise.comfort.fan_circulation import (
    FAN_ONLY_LOW,
    fan_circulation,
)
from custom_components.poise.comfort.fan_cooling import fan_cool_setpoint, fan_velocity
from custom_components.poise.comfort.free_running import free_running_widen
from custom_components.poise.comfort.humidity import (
    HumidityDecision,
    rh_high_for_category,
)
from custom_components.poise.comfort.mold import max_safe_rh
from custom_components.poise.comfort.pmv import (
    clo_dynamic,
    pmv_ppd,
    predictive_clo,
    resolve_room_profile,
)
from custom_components.poise.comfort.thermal_shock import AdaptiveCool
from custom_components.poise.control.cover_shading import (
    predict_peak_operative,
    shading_target_position,
)
from custom_components.poise.control.hdh_savings import HdhConfig, HdhSavings
from custom_components.poise.control.mpc_shadow import MpcShadow
from custom_components.poise.control.outcome_scoring import OutcomeStats
from custom_components.poise.control.pi_shadow import PiShadow
from custom_components.poise.control.reference_offset import (
    compensated_setpoint,
    update_offset,
)
from custom_components.poise.control.regulation_quality import RegulationQuality
from custom_components.poise.control.tpi_shadow import TpiShadow
from custom_components.poise.diagnostics import async_get_config_entry_diagnostics
from custom_components.poise.diagnostics.collector import DiagnosticsCollector
from custom_components.poise.diagnostics.entry import (
    async_get_config_entry_diagnostics as entry_hook,
)
from custom_components.poise.diagnostics.shadows import (
    arbitration_shadow_objs,
    build_outcome_diag,
    capped_elapsed_min,
    compose_climate_band,
    evaluate_cover_shadow,
    evaluate_multi_shadow,
    lifecycle_shadow_objs,
    mpc_shadow_objs,
    neutral_shadow_objs,
    pi_shadow_objs,
    tpi_shadow_objs,
)
from custom_components.poise.estimation.tau_settle import (
    settle_confidence,
    update_settle,
)
from custom_components.poise.multi import lifecycle as _lifecycle
from custom_components.poise.multi.model import Direction
from custom_components.poise.multi.resolvers import DeviceRuntime
from custom_components.poise.multi.shadow import ThermalShadow, evaluate_thermal_shadow

# ---------------------------------------------------------------------------
# package layout
# ---------------------------------------------------------------------------


def test_package_reexports_the_diagnostics_platform_hook() -> None:
    """The package shadows the former ``diagnostics.py`` module — HA resolves
    ``custom_components.poise.diagnostics`` as the diagnostics platform, so
    the config-entry hook must be importable from the package root and be the
    IDENTICAL function object as the relocated ``entry`` module's."""
    assert async_get_config_entry_diagnostics is entry_hook


# ---------------------------------------------------------------------------
# neutral fallback vs healthy assembly (phase-0 finding 3)
# ---------------------------------------------------------------------------

_NEUTRAL_EXPECTED = {
    "pi_active": False,
    "pi_setpoint": None,
    "pi_offset": None,
    "multi_active_source": None,
    "multi_reason": "shadow_error",
    "multi_severity": "info",
    "multi_blocked": [],
    "multi_min_off_remaining": 0,
    "multi_device_health": "ok",
    "tpi_active": False,
    "tpi_duty": None,
    "tpi_valve_percent": None,
    "mpc_active": False,
    "mpc_power": None,
    "mpc_weight": None,
    "mpc_setpoint": None,
    "mpc_regime": "hold",
}


def test_neutral_shadow_objs_exact_payload_and_freshness() -> None:
    objs = neutral_shadow_objs("ok")
    assert objs == _NEUTRAL_EXPECTED
    # the degraded payload must NOT carry the compressor_gate_* keys
    assert "compressor_gate_would_block" not in objs
    assert "compressor_mode_hold_remaining" not in objs
    # health is the caller's (pre-fold) lifecycle health, passed through
    assert neutral_shadow_objs("unavailable")["multi_device_health"] == "unavailable"
    # fresh dict (and fresh mutable list) per call — never a shared literal
    again = neutral_shadow_objs("ok")
    assert again is not objs
    assert again["multi_blocked"] is not objs["multi_blocked"]


def _assembled(comp_block: str | None) -> dict[str, object]:
    """The five per-segment fragments merged — what a fully healthy tick
    publishes. Since F-TPI/F-LIFECYCLE/F-PIACC each fragment lands on its own,
    so the merge here is the coordinator's ``objs.update(...)`` chain."""
    life = _lifecycle.observe(
        _lifecycle.DeviceLifecycle(),
        conditioning=True,
        mode="heat",
        now=1_000.0,
        health="ok",
    )
    objs: dict[str, object] = {}
    objs.update(
        mpc_shadow_objs(
            MpcShadow(
                active=True, power=0.5, weight=0.7, setpoint=21.0, regime="cruise"
            )
        )
    )
    objs.update(tpi_shadow_objs(TpiShadow(active=True, duty=0.62, valve_percent=62.0)))
    objs.update(
        pi_shadow_objs(PiShadow(active=True, setpoint=21.4, offset=0.4, next_acc=1.2))
    )
    objs.update(
        lifecycle_shadow_objs(
            lifecycle=life,
            now_wall=1_030.0,
            multi_policy=_lifecycle.LifecyclePolicy(),
            comp_pol=_lifecycle.LifecyclePolicy(min_off_s=300, min_mode_hold_s=600),
            comp_block=comp_block,
            min_off_remaining_fn=_lifecycle.min_off_remaining,
            mode_hold_remaining_fn=_lifecycle.mode_hold_remaining,
        )
    )
    objs.update(
        arbitration_shadow_objs(
            ThermalShadow(
                active_source="climate.trv",
                reason="selected",
                severity="info",
                blocked=("cycle_lock",),
                capabilities=("thermal:heat",),
            )
        )
    )
    return objs


def test_segment_fragments_partition_the_healthy_key_set() -> None:
    """The five fragments are a PARTITION of neutral + the two
    ``compressor_gate_*`` keys: their union is the full healthy payload and no
    two segments claim the same key — which is what makes a failing segment
    cost exactly its own keys and nothing else."""
    fragments = [
        set(mpc_shadow_objs(MpcShadow(active=False))),
        set(tpi_shadow_objs(TpiShadow(active=False))),
        set(pi_shadow_objs(PiShadow(active=False))),
        set(
            lifecycle_shadow_objs(
                lifecycle=_lifecycle.DeviceLifecycle(),
                now_wall=0.0,
                multi_policy=_lifecycle.LifecyclePolicy(),
                comp_pol=_lifecycle.LifecyclePolicy(),
                comp_block=None,
                min_off_remaining_fn=_lifecycle.min_off_remaining,
                mode_hold_remaining_fn=_lifecycle.mode_hold_remaining,
            )
        ),
        set(
            arbitration_shadow_objs(
                ThermalShadow(
                    active_source=None,
                    reason="none",
                    severity="info",
                    blocked=(),
                    capabilities=(),
                )
            )
        ),
    ]
    union: set[str] = set().union(*fragments)
    assert union == set(_NEUTRAL_EXPECTED) | {
        "compressor_gate_would_block",
        "compressor_mode_hold_remaining",
    }
    assert sum(len(f) for f in fragments) == len(union)  # disjoint
    # the two compressor_gate_* keys belong to the LIFECYCLE fragment alone —
    # they are exactly the pair that disappears when the fold fails
    assert fragments[3] - set(_NEUTRAL_EXPECTED) == {
        "compressor_gate_would_block",
        "compressor_mode_hold_remaining",
    }


def test_fragments_wire_values_and_lifecycle_fns() -> None:
    objs = _assembled("min_off")
    assert objs["pi_active"] is True
    assert objs["pi_setpoint"] == 21.4
    assert objs["multi_active_source"] == "climate.trv"
    assert objs["multi_blocked"] == ["cycle_lock"]  # tuple -> list, like inline
    assert objs["multi_device_health"] == "ok"
    assert objs["compressor_gate_would_block"] == "min_off"
    # the remaining-time kernels run against (lifecycle, now_wall, policy):
    # mode changed at 1000.0, hold 600 s, now 1030.0 -> round(570.0)
    assert objs["compressor_mode_hold_remaining"] == 570
    assert objs["tpi_duty"] == 0.62
    assert objs["mpc_regime"] == "cruise"


def test_comp_block_none_becomes_empty_string() -> None:
    assert _assembled(None)["compressor_gate_would_block"] == ""


def test_lifecycle_fragment_dispatches_via_injected_fns() -> None:
    """The lifecycle remaining-time kernels must ONLY be reached through the
    injected callables (the orchestrator resolves ``_lifecycle.*`` off the
    ``multi.lifecycle`` module at call time)."""
    calls: list[tuple[str, object, float, object]] = []

    def fake_min_off(state: object, now: float, policy: object) -> float:
        calls.append(("min_off", state, now, policy))
        return 12.6

    def fake_mode_hold(state: object, now: float, policy: object) -> float:
        calls.append(("mode_hold", state, now, policy))
        return 33.4

    life = _lifecycle.DeviceLifecycle()
    pol_multi = _lifecycle.LifecyclePolicy()
    pol_comp = _lifecycle.LifecyclePolicy(min_off_s=1.0)
    objs = lifecycle_shadow_objs(
        lifecycle=life,
        now_wall=7.0,
        multi_policy=pol_multi,
        comp_pol=pol_comp,
        comp_block=None,
        min_off_remaining_fn=fake_min_off,
        mode_hold_remaining_fn=fake_mode_hold,
    )
    assert objs["multi_min_off_remaining"] == 13  # round(12.6)
    assert objs["compressor_mode_hold_remaining"] == 33  # round(33.4)
    assert calls == [
        ("min_off", life, 7.0, pol_multi),
        ("mode_hold", life, 7.0, pol_comp),
    ]


# ---------------------------------------------------------------------------
# cover shadow (ADR-0043) + binding classification
# ---------------------------------------------------------------------------


def _cover(
    *,
    lower_cause: str = "en16798",
    predict_fn: object = None,
    shading_fn: object = None,
) -> tuple[float, int, str, str]:
    return evaluate_cover_shadow(
        operative=24.0,
        t_out_eff=30.0,
        q_solar=0.8,
        cool_sp=26.0,
        lower_cause=lower_cause,
        model=SimpleNamespace(alpha=0.5, beta_s=3.0),  # only .alpha/.beta_s read
        identified=True,
        temperature_std=0.1,
        predict_peak_operative_fn=predict_fn or predict_peak_operative,
        shading_target_position_fn=shading_fn or shading_target_position,
    )


def test_evaluate_cover_shadow_matches_the_historical_inline_composition() -> None:
    """Equivalence anchor: the wrapper must reproduce the exact inline result
    of the two kernels with the historical argument choreography."""
    expected_peak = predict_peak_operative(
        24.0,
        30.0,
        [0.8] * 36,
        alpha=0.5,
        beta_s=3.0,
        dt_h=5.0 / 60.0,
        confident=True,
    )
    expected_pos, expected_reason = shading_target_position(
        peak=expected_peak, t_upper=26.0, current_position=0.0, oriented_q=0.8
    )
    assert _cover() == (
        expected_peak,
        expected_pos,
        expected_reason,
        "en16798",
    )


def test_evaluate_cover_shadow_kernel_choreography_via_injected_fns() -> None:
    seen: dict[str, object] = {}

    def fake_predict(
        t_now: float,
        t_out: float,
        q_series: list[float],
        *,
        alpha: float,
        beta_s: float,
        dt_h: float,
        confident: bool,
    ) -> float:
        seen["predict"] = (t_now, t_out, q_series, alpha, beta_s, dt_h, confident)
        return 27.3

    def fake_shading(
        *, peak: float, t_upper: float, current_position: float, oriented_q: float
    ) -> tuple[int, str]:
        seen["shading"] = (peak, t_upper, current_position, oriented_q)
        return 40, "deploy"

    peak, pos, reason, binding = _cover(
        predict_fn=fake_predict, shading_fn=fake_shading
    )
    assert (peak, pos, reason, binding) == (27.3, 40, "deploy", "en16798")
    # historical argument choreography: 36-slot flat solar series, 5-min ZOH
    # step, confidence gate ``identified and std < 0.5``
    assert seen["predict"] == (24.0, 30.0, [0.8] * 36, 0.5, 3.0, 5.0 / 60.0, True)
    # the shading decision sees the FORECAST peak, open cover, oriented q
    assert seen["shading"] == (27.3, 26.0, 0.0, 0.8)


def test_evaluate_cover_shadow_confident_gate_needs_low_std() -> None:
    def fake_predict(*args: object, **kwargs: object) -> float:
        assert kwargs["confident"] is False  # std 0.9 >= 0.5 kills the gate
        return 24.0

    evaluate_cover_shadow(
        operative=24.0,
        t_out_eff=30.0,
        q_solar=0.0,
        cool_sp=26.0,
        lower_cause="en16798",
        model=SimpleNamespace(alpha=0.5, beta_s=3.0),
        identified=True,
        temperature_std=0.9,
        predict_peak_operative_fn=fake_predict,
        shading_target_position_fn=shading_target_position,
    )


@pytest.mark.parametrize(
    ("lower_cause", "expected"),
    [
        ("en16798", "en16798"),
        ("mould", "mold"),
        # ADR-0071 N1: these three used to be flattened to "en16798"
        ("frost", "frost"),
        ("presence", "presence"),
        ("comfort_base", "comfort_base"),
    ],
)
def test_evaluate_cover_shadow_binding_classification(
    lower_cause: str, expected: str
) -> None:
    """ADR-0071 §4.4/§4.5: the classification is no longer RECONSTRUCTED here.

    It used to read ``"mold" if mold_min and mold_min >= heat_sp else
    "en16798"`` — an unrounded floor against a rounded setpoint, plus a
    truthiness test that read a legitimate 0.0 °C floor as "no floor". Both
    failure modes are gone with the expression: ``comfort/dual_setpoint``
    records the cause where the ``max()`` happens and hands it over, and the
    published token stays "mold" for the card and ``hub_aggregate``.
    """
    assert _cover(lower_cause=lower_cause)[3] == expected


# ---------------------------------------------------------------------------
# F9 dt cap (four historical inline duplicates)
# ---------------------------------------------------------------------------


def test_capped_elapsed_min_first_observation_books_one_tick() -> None:
    assert capped_elapsed_min(None, 1234.5, 1.0) == 1.0


@pytest.mark.parametrize(
    ("last", "now", "tick_min"),
    [
        (100.0, 160.0, 1.0),  # exactly one tick
        (100.0, 130.0, 1.0),  # event-driven half tick
        (100.0, 1000.0, 1.0),  # masked gap -> capped at 2 ticks
        (200.0, 100.0, 1.0),  # backwards clock -> floored at 0
        (0.0, 90.0, 0.75),  # non-default tick length
    ],
)
def test_capped_elapsed_min_bit_identical_to_inline_formula(
    last: float, now: float, tick_min: float
) -> None:
    inline = min(max((now - last) / 60.0, 0.0), 2.0 * tick_min)
    assert capped_elapsed_min(last, now, tick_min) == inline


# ---------------------------------------------------------------------------
# thermal-arbitration shadow wrapper (ADR-0046)
# ---------------------------------------------------------------------------


def test_evaluate_multi_shadow_builds_snapshot_and_demand() -> None:
    seen: dict[str, object] = {}

    def fake_eval(
        snapshot: object, demand: object, *, runtime: object = None
    ) -> ThermalShadow:
        seen["snapshot"] = snapshot
        seen["demand"] = demand
        seen["runtime"] = runtime
        return ThermalShadow(
            active_source=None,
            reason="none",
            severity="info",
            blocked=(),
            capabilities=(),
        )

    rt = DeviceRuntime()
    evaluate_multi_shadow(
        entity_id="climate.trv",
        hvac_modes=["heat", 5, None],  # raw attribute list -> str-coerced tuple
        available=True,
        direction=Direction.HEAT,
        target=21.5,
        runtime=rt,
        evaluate_thermal_shadow_fn=fake_eval,
    )
    snap = seen["snapshot"]
    assert snap.entity_id == "climate.trv"  # type: ignore[attr-defined]
    assert snap.domain == "climate"  # type: ignore[attr-defined]
    assert snap.hvac_modes == ("heat", "5", "None")  # type: ignore[attr-defined]
    assert snap.available is True  # type: ignore[attr-defined]
    demand = seen["demand"]
    assert demand.direction is Direction.HEAT  # type: ignore[attr-defined]
    assert demand.target_c == 21.5  # type: ignore[attr-defined]
    assert seen["runtime"] is rt


def test_evaluate_multi_shadow_with_real_kernel_selects_the_actuator() -> None:
    shadow = evaluate_multi_shadow(
        entity_id="climate.trv",
        hvac_modes=["heat", "off"],
        available=True,
        direction=Direction.HEAT,
        target=21.5,
        runtime=DeviceRuntime(),
        evaluate_thermal_shadow_fn=evaluate_thermal_shadow,
    )
    assert shadow.active_source == "climate.trv"


# ---------------------------------------------------------------------------
# climate-band composition (legacy climate domain, finding 11b)
# ---------------------------------------------------------------------------

_CLIMATE_KEY_ORDER = [
    # ADR-0066 humidity axis (emitted first by the composition)
    "abs_humidity_gm3",
    "abs_humidity_out_gm3",
    "surface_rh",
    "surface_rh_mean",
    "mold_capped",
    # ADR-0071 dose model
    "mould_index",
    "mould_engaged",
    "mould_reason",
    "mould_substrate",
    "rh_max_safe",
    "abs_max_safe",
    "fabric_conflict",
    "vent_action",
    "vent_reason",
    "vent_level",
    "vent_delta_gm3",
    "vent_blocked_reason",
    "vent_comfort_latch",
    "vent_idle_inputs",
    "cool_sp_eff",
    "cool_sp_active",
    "cool_raised",
    "cool_raise_reason",
    "en_cool_upper",
    "humidity_action",
    "dry_active",
    "humidity_reason",
    "abs_humidity_gkg",
    "rh_high_used",
    "fr_active",
    "fr_heat_sp",
    "fr_cool_sp",
    "fr_adaptive_lower",
    "fr_adaptive_upper",
    "fan_circ_shadow",
    "fan_ce_k",
    "fan_cool_sp_shadow",
    "fan_velocity_ms",
    "fan_circ_reason",
    "occupied",
    "presence_level",
    "room_absent_min",
    "home_present",
    "pmv",
    "ppd",
    "pmv_category",
    "clo_used",
    "clo_source",
    "met_used",
    "pmv_valid",
    "clo_offset",
]


# ADR-0066 N4.1: the humidity pair may only be formed from a MEASURED outdoor
# temperature; ``t_out_eff`` substitutes T_rm or a 5 °C fallback. In every seam
# case below the outdoor sensor IS delivering, so the helper mirrors
# ``t_out_eff`` by default and the cases read as they always did. Passing
# ``t_out_measured=None`` explicitly expresses the one situation N4.1 is about:
# an effective value that is a substitute, with no measurement behind it.
_MEASURED_MIRRORS_EFF: Final = object()


def _climate_band(
    *,
    cool_ac: AdaptiveCool | None,
    hvac_modes: list[str],
    has_fan_modes: bool = False,
    fan_mode: str | None = None,
    hvac_action: str | None = None,
    rh: float | None = 55.0,
    abs_w: float | None = 8.34,
    t_forecast_day: float | None = None,
    room_profile: str | None = None,
    clo_offset: float = 0.0,
    # ADR-0066 humidity axis: absent by default, exactly like every caller
    # before N2 — without an outdoor source the advice stays ``no_data``.
    room: float = 22.0,
    # ADR-0066 N5: the temperature the comfort solver decides on — operative
    # when the MRT model is on, the air temperature otherwise. ``None`` means
    # "no MRT model", and the helper then mirrors ``room``, which is what the
    # composition sees on a zone without a radiant estimate. It used to be
    # pinned at 22.0 regardless of ``room``; that was invisible until rule 3t
    # started reading it, and then made a 23.0 °C room look like a 22.0 °C one.
    room_decide: float | None = None,
    eff_cool: float = 26.5,
    window_open: bool = False,
    t_out_eff: float | None = None,
    t_out_measured: float | None | object = _MEASURED_MIRRORS_EFF,
    rh_out: float | None = None,
    surface_rh_mean: float | None = None,
    # ADR-0071: the dose state the floors stage advanced this tick. Absent by
    # default — a fresh zone is at the warm start and NOT engaged, so no floor
    # reaches the composition at all.
    mould_index: float = 0.0,
    mould_wet_hours: float = 0.0,
    mould_engaged: bool = False,
    mould_binds: bool = False,
    # ADR-0066 N6: the advice that stood last tick — the anchor the mould
    # guard's release margin is keyed on (and, since N1, ``heat_out``'s).
    prev_vent_reason: str = "",
) -> dict[str, object]:
    return compose_climate_band(
        prev_vent_reason=prev_vent_reason,
        mould_index=mould_index,
        mould_wet_hours=mould_wet_hours,
        mould_engaged=mould_engaged,
        mould_binds=mould_binds,
        t_forecast_day=t_forecast_day,
        room_profile=room_profile,
        clo_offset=clo_offset,
        heat_sp=21.0,
        cool_sp=26.0,
        room=room,
        room_decide=room if room_decide is None else room_decide,
        t_rm_eff=18.0,
        t_mrt=22.5,
        rh=rh,
        eff_cool=eff_cool,
        mode="idle",
        window_open=window_open,
        t_out_eff=t_out_eff,
        t_out_measured=(
            t_out_eff if t_out_measured is _MEASURED_MIRRORS_EFF else t_out_measured
        ),
        rh_out=rh_out,
        surface_rh_mean=surface_rh_mean,
        occupied=True,
        presence_level="present",
        absent_min=3.21,
        home_present=True,
        category=Category("II"),
        cool_hard_cap=29.0,
        cool_ac=cool_ac,
        hum=HumidityDecision(action="idle", dry_active=False, reason="rh_ok"),
        abs_humidity_gkg=abs_w,
        hvac_modes=hvac_modes,
        has_fan_modes=has_fan_modes,
        fan_mode=fan_mode,
        hvac_action=hvac_action,
    )


def test_bound_cooling_edge_turns_free_cooling_into_a_mold_guard() -> None:
    """ADR-0066 N2 at the seam (live kitchen case, 2026-08-19).

    23.0 °C room at 66 % RH over a 14 °C outside: the mould floor lands at
    22.37 °C, i.e. ON the effective cooling edge (22.4) — the published band
    collapsed onto the protection value. Surface RH 77.8 % is already past the
    67.8 % safe ceiling. Rule 3t used to read that bound edge as a comfort
    target and advise airing the room down onto the mould floor.
    """
    diag = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],  # window-only zone: no cool, no fan
        rh=75.0,  # N7.1: over the 67.8 % room ceiling — see note below
        room=23.0,
        eff_cool=22.4,
        window_open=True,
        t_out_eff=14.0,
        rh_out=70.0,  # absolutely drier outside — airing would not import water
        surface_rh_mean=72.0,  # 48-h mean still under the rule-1 line
        # ADR-0071: the dose decides THAT the floor applies; the floor value
        # itself is the same 22.36 °C the old inversion produced here, because
        # at a 20.3 °C surface the Ojanen critical line IS 80 %.
        mould_index=2.4,
        mould_engaged=True,
        mould_binds=True,
    )
    assert (diag["vent_action"], diag["vent_reason"], diag["vent_level"]) == (
        "close",
        "mold_guard",
        "warn",
    )
    surface, ceiling = diag["surface_rh"], diag["rh_max_safe"]
    assert isinstance(surface, float) and isinstance(ceiling, float)
    assert surface > ceiling  # the published pair is what drove the advice
    # Control — BOTH halves of the guard matter: lift the edge off the floor
    # AND put the 48-h mean back below the margin, and the old advice returns.
    free = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],
        # N7.1: the control must stay UNDER the room ceiling (67.8 %), or the
        # guard answers on the humidity alone and the control proves nothing.
        rh=66.0,
        room=23.0,
        eff_cool=22.8,
        window_open=True,
        t_out_eff=14.0,
        rh_out=70.0,
        surface_rh_mean=60.0,
        mould_index=2.4,
        mould_engaged=True,
        mould_binds=True,
    )
    assert (free["vent_action"], free["vent_reason"]) == ("open", "heat_out")

    # ADR-0071 split: the SAME wet walls on a zone whose dose has not engaged
    # still produce the guard. The advice reads the psychrometric requirement,
    # the enforced floor stays the dose's business -- otherwise every fresh
    # installation would run its whole ramp-up without this warning.
    fresh = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],
        rh=75.0,  # N7.1: over the 67.8 % room ceiling — see note below
        room=23.0,
        eff_cool=22.4,
        window_open=True,
        t_out_eff=14.0,
        rh_out=70.0,
        surface_rh_mean=72.0,
        mould_index=1.0,  # warm start, nothing earned yet
        mould_engaged=False,
        mould_binds=False,
    )
    assert (fresh["vent_action"], fresh["vent_reason"]) == ("close", "mold_guard")
    assert fresh["mould_engaged"] is False  # no floor enforced ...
    assert fresh["mold_capped"] is False  # ... and none reported as capped
    # N6 (2026-09-14): the SAME zone while an airing episode this axis itself
    # asked for is still running. The guard then holds its tongue rather than
    # reversing the instruction the user is in the middle of following; the
    # moisture rule's own exit hysteresis ends the episode, and the tick after
    # that the guard is free again. Outside air, walls and floor are identical
    # to ``fresh`` above -- the ONLY difference is whose instruction stands.
    mid_airing = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],
        rh=75.0,  # over the 71.7 % room ceiling at this outdoor temperature
        room=23.0,
        eff_cool=22.4,
        window_open=True,
        # 17 °C at 90 % leaves 2.4 g/m³ to gain: below the 3.0 entry, above the
        # 1.5 hold — so only a RUNNING protection episode can keep the window
        # open, which is exactly the stand-down under test.
        t_out_eff=17.0,
        rh_out=90.0,
        surface_rh_mean=72.0,
        mould_index=1.0,
        mould_engaged=False,
        mould_binds=False,
        prev_vent_reason="moisture_protect",
    )
    assert mid_airing["vent_reason"] != "mold_guard"


def test_outdoor_humidity_is_absent_when_the_temperature_is_substituted() -> None:
    """ADR-0066 N4.1 at the seam: the humidity pair needs a MEASUREMENT.

    Same air as the free-cooling control above, except the outdoor thermometer
    is silent and ``t_out_eff`` carries the T_rm substitute. Before N4.1 the
    seam paired that substitute with the CURRENT outdoor RH and published an
    ``abs_humidity_out_gm3`` for an air state that exists nowhere — always on
    the low side, so ``delta`` came out too high and the rules advised airing
    against outside air that may well be wetter. Now ``w_out`` is simply
    absent and the moisture rules say so.

    The mould chain is deliberately NOT affected: it keeps reading
    ``t_out_eff``, where a too-cold substitute errs toward colder surfaces,
    i.e. toward protection. Both halves are asserted here, because "the fix
    silenced the mould advice too" is the way this could go wrong.
    """
    diag = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],
        rh=75.0,  # N7.1: over the 67.8 % room ceiling — see note below
        room=23.0,
        eff_cool=22.4,
        window_open=True,
        t_out_eff=14.0,  # the SUBSTITUTE (T_rm), not a reading
        t_out_measured=None,  # the thermometer is silent
        rh_out=70.0,  # ... while the hygrometer is not
        surface_rh_mean=72.0,
        mould_index=2.4,
        mould_engaged=True,
        mould_binds=True,
    )
    assert diag["abs_humidity_out_gm3"] is None
    assert diag["vent_delta_gm3"] is None
    # N4.2: building protection is not on that data path and still speaks.
    assert (diag["vent_action"], diag["vent_reason"]) == ("close", "mold_guard")
    # ... and the mould chain still computed, from t_out_eff, exactly as before.
    assert isinstance(diag["rh_max_safe"], float)
    assert isinstance(diag["surface_rh"], float)


def test_guard5_reads_the_surfaces_own_limit_at_the_seam() -> None:
    """ADR-0066 N8: the seam hands guard 5 ``critical_rh``, not the room ceiling.

    26 °C room over 21 °C outside: the modelled surface sits at 24.5 °C, its
    critical RH at 80.0 %, the ROOM ceiling at 73.2 %. A smoothed surface mean
    of 72 % is 8 pp away from its own limit — under the old comparison it read
    as inside the 2 pp margin and vetoed free cooling in a window-only zone.
    """
    warm = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],  # window-only zone: rule 3t applies
        rh=45.0,  # well under the room ceiling: no guard, no protection rule
        room=26.0,
        eff_cool=24.0,
        window_open=False,
        t_out_eff=21.0,
        rh_out=40.0,
        surface_rh_mean=72.0,
        mould_index=1.0,
        mould_engaged=False,
        mould_binds=False,
    )
    assert warm["rh_max_safe"] is not None
    assert (warm["vent_action"], warm["vent_reason"]) == ("open", "heat_out")


def test_mold_guard_releases_on_a_wider_margin_than_it_enters() -> None:
    """ADR-0066 N6: the guard's edge comparison is asymmetric.

    Entry is half a display step from the cooling edge — a POINT comparison,
    and in a flat whose rooms sit exactly on that edge a tenth of a gram of
    indoor humidity decides it. On 2026-09-14 that showed as an advice
    flickering between two ticks of one room and between two near-identical
    rooms. Holding the guard therefore uses a wider margin, the same
    enter-narrow / release-wide shape the moisture and free-cooling
    thresholds already have.

    The 24.2 °C edge below sits inside that band: a tick that was NOT already
    advising ``mold_guard`` does not enter it, one that was keeps it.
    """
    muggy: dict[str, object] = {
        "cool_ac": None,
        "hvac_modes": ["heat", "off"],
        "rh": 75.0,  # over the 71.7 % room ceiling at this outdoor temperature
        "room": 23.0,
        "eff_cool": 24.2,
        "window_open": True,
        # 2.4 g/m³ to gain: under the protection rule's 3.0 entry, so rule 2b
        # cannot answer instead and the contrast is purely guard vs. no guard.
        "t_out_eff": 17.0,
        "rh_out": 90.0,
        "surface_rh_mean": 72.0,
        "mould_index": 1.0,
        "mould_engaged": False,
        "mould_binds": False,
    }
    assert _climate_band(**muggy)["vent_reason"] != "mold_guard"
    holding = _climate_band(prev_vent_reason="mold_guard", **muggy)
    assert (holding["vent_action"], holding["vent_reason"]) == ("close", "mold_guard")


def test_free_cooling_edge_is_judged_on_the_operative_temperature() -> None:
    """ADR-0066 N5 at the seam: ``eff_cool`` is the comfort solver's edge.

    Every other consumer in this composition compares that edge against
    ``room_decide`` — ``in_deadband`` two dozen lines up does exactly that.
    Rule 3t compared it against the air temperature, so a room the solver calls
    too warm (operative 26.0 over a 25.0 edge) could get no free-cooling advice
    at all because its air sat at 24.5. The air keeps the dT hysteresis: a
    window exchanges air, not radiation.
    """
    warm_surfaces = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],  # window-only zone
        room=24.5,  # air
        room_decide=26.0,  # operative — warm surfaces, sunlit room
        eff_cool=25.0,
        rh=50.0,
        t_out_eff=22.0,
        rh_out=55.0,  # delta +0.5 g/m³: no moisture rule in play
    )
    assert (warm_surfaces["vent_action"], warm_surfaces["vent_reason"]) == (
        "open",
        "heat_out",
    )
    # Same zone without a radiant estimate: operative == air, 24.5 is under
    # the 25.0 edge, and the advice is correctly silent.
    air_only = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],
        room=24.5,
        eff_cool=25.0,
        rh=50.0,
        t_out_eff=22.0,
        rh_out=55.0,
    )
    assert air_only["vent_reason"] != "heat_out"


def test_compose_climate_band_publishes_the_dose_state() -> None:
    """ADR-0071: the index, the engage verdict, the reason and the substrate
    are what a field report needs to tell "this wall is chronically wet" from
    "somebody took a shower"."""
    clear = _climate_band(cool_ac=None, hvac_modes=["heat", "off"], t_out_eff=5.0)
    assert clear["mould_index"] == 0.0
    assert clear["mould_engaged"] is False
    assert clear["mould_reason"] == "clear"
    assert clear["mould_substrate"] == "sensitive"  # DEFAULT_SUBSTRATE
    assert clear["mold_capped"] is False

    # The acute backstop is distinguishable from the dose branch: the index is
    # still under INDEX_ENGAGE, only the 48 h wet counter engaged the floor.
    acute = _climate_band(
        cool_ac=None,
        hvac_modes=["heat", "off"],
        t_out_eff=5.0,
        mould_index=1.2,
        mould_wet_hours=50.0,
        mould_engaged=True,
    )
    assert acute["mould_reason"] == "acute"

    # A humidity dropout freezes the dose and says so — the floor is off, but
    # the reason distinguishes "blind" from "clear" (the repair issue stays the
    # glue's job either way).
    blind = _climate_band(cool_ac=None, hvac_modes=["heat", "off"], rh=None)
    assert blind["mould_reason"] == "no_humidity"
    assert blind["mould_engaged"] is False


def test_compose_climate_band_safe_rh_ceiling_follows_the_critical_line() -> None:
    """ADR-0071 §4.4: ``max_safe_rh`` is solved for the LIVE critical humidity
    (``MouldRisk.critical_rh``), not for a fixed 80 %. Above a 20 °C surface
    the Ojanen line IS the class floor, so the warm case is byte-identical to
    the old behaviour; on a cold wall the line rises and the ceiling with it."""
    warm = _climate_band(cool_ac=None, hvac_modes=["heat", "off"], t_out_eff=14.0)
    cold = _climate_band(cool_ac=None, hvac_modes=["heat", "off"], t_out_eff=-10.0)
    warm_ceiling, cold_ceiling = warm["rh_max_safe"], cold["rh_max_safe"]
    assert isinstance(warm_ceiling, float) and isinstance(cold_ceiling, float)
    # colder wall -> lower absolute ceiling, but relaxed by the higher critical
    # line compared with what a flat 80 % would have produced.
    assert cold_ceiling < warm_ceiling
    assert cold_ceiling > max_safe_rh(22.0, -10.0, limit=0.80)


def test_compose_climate_band_key_order_is_the_published_contract() -> None:
    diag = _climate_band(cool_ac=None, hvac_modes=["cool", "heat", "off"])
    assert list(diag.keys()) == _CLIMATE_KEY_ORDER


def test_compose_climate_band_matches_the_inline_kernels() -> None:
    """Equivalence anchor: every published value must equal the historical
    inline composition of the comfort kernels over the same inputs."""
    diag = _climate_band(
        cool_ac=None,
        hvac_modes=["cool", "fan_only", "off"],
        fan_mode="low",
        hvac_action="fan",
    )
    fr = free_running_widen(
        heat_op=21.0, cool_op=26.0, room=22.0, t_rm=18.0, category=Category("II")
    )
    fan = fan_circulation(
        occupied=True,
        in_deadband=True,  # 21.0 <= 22.0 <= 26.5
        active_mode="idle",
        window_open=False,
        can_recirculate=True,  # "fan_only" advertised
        policy=FAN_ONLY_LOW,
        presence_optin=True,
    )
    fan_v = fan_velocity(fan_mode="low", hvac_action="fan", can_recirculate=True)
    fan_cool_sp, fan_ce = fan_cool_setpoint(
        cool_sp=26.5, air_speed=fan_v, fan_running=True, upper_cap=29.0
    )
    pmv = pmv_ppd(
        t_air=22.0, t_mrt=22.5, rh=55.0, velocity=fan_v, clo=predictive_clo(18.0)
    )
    assert diag["cool_sp_eff"] == 26.0  # no cool_ac -> falls back to cool_sp
    assert diag["cool_sp_active"] == 26.5
    assert diag["cool_raised"] is False
    assert diag["cool_raise_reason"] == "n/a"
    assert diag["en_cool_upper"] == 0.0
    assert diag["humidity_action"] == "idle"
    assert diag["dry_active"] is False
    assert diag["humidity_reason"] == "rh_ok"
    assert diag["abs_humidity_gkg"] == 8.3  # round(8.34, 1)
    assert diag["rh_high_used"] == rh_high_for_category(Category("II"))
    assert diag["fr_active"] == fr.active
    assert diag["fr_heat_sp"] == round(fr.heat_op, 1)
    assert diag["fr_cool_sp"] == round(fr.cool_op, 1)
    assert diag["fr_adaptive_lower"] == round(fr.adaptive_lower, 1)
    assert diag["fr_adaptive_upper"] == round(fr.adaptive_upper, 1)
    assert diag["fan_circ_shadow"] == fan.action
    assert diag["fan_ce_k"] == fan_ce
    assert diag["fan_cool_sp_shadow"] == fan_cool_sp
    assert diag["fan_velocity_ms"] == round(fan_v, 2)
    assert diag["fan_circ_reason"] == fan.reason
    assert diag["occupied"] is True
    assert diag["presence_level"] == "present"
    assert diag["room_absent_min"] == 3.2  # round(3.21, 1)
    assert diag["home_present"] is True
    assert diag["pmv"] == pmv.pmv
    assert diag["ppd"] == pmv.ppd
    assert diag["pmv_category"] == pmv.category
    assert diag["clo_used"] == round(predictive_clo(18.0), 2)
    assert diag["clo_source"] == "rm"
    assert diag["met_used"] == 1.2  # office default = historical assumption
    assert diag["pmv_valid"] is True
    assert diag["clo_offset"] == 0.0  # no learned bias -> plain "rm" source


def test_compose_climate_band_room_profile_shifts_met_and_clo() -> None:
    """ADR-0054 Nachtrag V2: the room profile drives met, the clothing
    surcharge and the ASHRAE dynamic-insulation correction."""
    still = fan_velocity(fan_mode=None, hvac_action=None, can_recirculate=False)
    # kitchen: met 1.8 -> dynamic correction shrinks the effective clo.
    diag = _climate_band(
        cool_ac=None, hvac_modes=["cool", "off"], room_profile="kitchen"
    )
    prof = resolve_room_profile("kitchen")
    clo_eff = clo_dynamic(predictive_clo(18.0) + prof.clo_add, prof.met)
    assert diag["met_used"] == 1.8
    assert diag["clo_used"] == round(clo_eff, 2)
    pmv = pmv_ppd(t_air=22.0, t_mrt=22.5, rh=55.0, velocity=still, clo=clo_eff, met=1.8)
    assert diag["pmv"] == pmv.pmv
    # living: sofa surcharge, met 1.1 -> no dynamic correction.
    diag = _climate_band(
        cool_ac=None, hvac_modes=["cool", "off"], room_profile="living"
    )
    assert diag["met_used"] == 1.1
    assert diag["clo_used"] == round(predictive_clo(18.0) + 0.21, 2)


def test_compose_climate_band_household_offset_shifts_clo() -> None:
    """ADR-0067 §3: the learned bias shifts the prior and is surfaced both as
    its own key and as a clo_source suffix."""
    diag = _climate_band(cool_ac=None, hvac_modes=["cool", "off"], clo_offset=0.2)
    assert diag["clo_offset"] == 0.2
    assert diag["clo_source"] == "rm+offset"
    assert diag["clo_used"] == round(predictive_clo(18.0, household_offset=0.2), 2)


def test_compose_climate_band_bedroom_pmv_flagged_not_validated() -> None:
    """ADR-0054 Nachtrag V3: sleeping (0.7 met) is outside the ISO 7730
    domain — no PMV number is published (card lamp goes silent), only the
    flag plus the clo/met inputs for field plausibility."""
    diag = _climate_band(
        cool_ac=None, hvac_modes=["cool", "off"], room_profile="bedroom"
    )
    assert diag["pmv_valid"] is False
    assert diag["pmv"] is None
    assert diag["ppd"] is None
    assert diag["pmv_category"] is None
    assert diag["met_used"] == 0.7
    assert diag["clo_used"] == round(predictive_clo(18.0), 2)  # still published


def test_compose_climate_band_forecast_blends_the_clo_input() -> None:
    """ADR-0054 Nachtrag V1: a forecast daily mean shifts the clo input
    direction-symmetrically; the source is surfaced for field plausibility."""
    diag = _climate_band(cool_ac=None, hvac_modes=["cool", "off"], t_forecast_day=28.0)
    assert diag["clo_source"] == "forecast_blend"
    assert diag["clo_used"] == round(predictive_clo(18.0, 28.0), 2)
    pmv = pmv_ppd(
        t_air=22.0,
        t_mrt=22.5,
        rh=55.0,
        velocity=fan_velocity(fan_mode=None, hvac_action=None, can_recirculate=False),
        clo=predictive_clo(18.0, 28.0),
    )
    assert diag["pmv"] == pmv.pmv


def test_compose_climate_band_cool_ac_fields_pass_through() -> None:
    ac = AdaptiveCool(
        cool_sp_eff=27.5, raised=True, en_upper=28.1, upper_clamp=28.1, reason="hot_day"
    )
    diag = _climate_band(cool_ac=ac, hvac_modes=["cool", "off"])
    assert diag["cool_sp_eff"] == 27.5
    assert diag["cool_raised"] is True
    assert diag["cool_raise_reason"] == "hot_day"
    assert diag["en_cool_upper"] == 28.1


def test_compose_climate_band_recirc_via_fan_modes_attribute() -> None:
    """No fan_only hvac mode, but a fan_modes attribute -> still recirc-capable
    (the historical ``or bool(attributes.get("fan_modes"))`` arm)."""
    no_fan = _climate_band(cool_ac=None, hvac_modes=["cool", "off"])
    assert no_fan["fan_circ_reason"] == "no_fan_capability"
    with_attr = _climate_band(
        cool_ac=None, hvac_modes=["cool", "off"], has_fan_modes=True
    )
    assert with_attr["fan_circ_reason"] != "no_fan_capability"


def test_compose_climate_band_none_defaults_for_rh_and_abs_humidity() -> None:
    diag = _climate_band(cool_ac=None, hvac_modes=["cool", "off"], rh=None, abs_w=None)
    assert diag["abs_humidity_gkg"] is None
    # PMV falls back to 50 % RH — identical to computing the kernel directly
    pmv = pmv_ppd(
        t_air=22.0,
        t_mrt=22.5,
        rh=50.0,
        velocity=fan_velocity(fan_mode=None, hvac_action=None, can_recirculate=False),
        clo=predictive_clo(18.0),
    )
    assert diag["pmv"] == pmv.pmv


# ---------------------------------------------------------------------------
# outcome_diag assembly (second boundary's healthy payload)
# ---------------------------------------------------------------------------

_OUTCOME_KEY_ORDER = [
    "outcome_last_score",
    "outcome_ts_avg",
    "outcome_obs_avg",
    "outcome_n",
    "savings_kwh_month",
    "savings_eur_month",
    "savings_pct",
    "ca_deviation_k",
    "ca_time_in_band",
    "ca_cycles_per_h",
    "ca_minutes",
    "ca_ppd",
    "ca_ppd_minutes",
    "ref_offset",
    "ref_offset_dev",
    "ref_offset_trusted",
    "ref_offset_conditioning",
    "tau_confidence",
    "tau_settled",
    "tau_settle_minutes",
    "cool_sp_compensated",
]


def test_build_outcome_diag_fresh_state_and_key_order() -> None:
    diag = build_outcome_diag(
        outcome_stats=OutcomeStats(),
        hdh=HdhSavings(),
        hdh_cfg=HdhConfig(),
        regq=RegulationQuality(),
        ref_offset=None,
        ref_conditioning=False,
        tau_settle=None,
        eff_cool=26.0,
    )
    assert list(diag.keys()) == _OUTCOME_KEY_ORDER
    # None-state degradations: every ref_*/tau_* detail key stays None
    assert diag["outcome_last_score"] is None
    assert diag["outcome_n"] == 0
    assert diag["savings_kwh_month"] == 0.0
    assert diag["ref_offset"] is None
    assert diag["ref_offset_dev"] is None
    assert diag["ref_offset_trusted"] is None
    assert diag["ref_offset_conditioning"] is False
    assert diag["tau_confidence"] == round(settle_confidence(None), 3)
    assert diag["tau_settled"] is None
    assert diag["tau_settle_minutes"] is None
    assert diag["cool_sp_compensated"] is None


def test_build_outcome_diag_matches_the_inline_assembly_on_live_state() -> None:
    stats = OutcomeStats().observe(0.8, "ts").observe(0.6, "obs")
    regq = RegulationQuality().observe(
        room=21.4, heat_sp=21.0, cool_sp=26.0, mode="heat", dt_min=1.0
    )
    ref = update_offset(
        None, actuator_temp=23.0, room_temp=21.0, dt_min=1.0, conditioning=True
    )
    tau = update_settle(None, alpha=0.2, dt_min=1.0, learn_active=True)
    hdh = HdhSavings()
    cfg = HdhConfig(annual_kwh=10_000.0, price_eur_kwh=0.25)
    diag = build_outcome_diag(
        outcome_stats=stats,
        hdh=hdh,
        hdh_cfg=cfg,
        regq=regq,
        ref_offset=ref,
        ref_conditioning=True,
        tau_settle=tau,
        eff_cool=26.0,
    )
    rep = hdh.report(cfg)
    assert diag["outcome_last_score"] == stats.last_score
    assert diag["outcome_ts_avg"] == stats.ts_avg
    assert diag["outcome_obs_avg"] == stats.obs_avg
    assert diag["outcome_n"] == stats.ts_n + stats.obs_n
    assert diag["savings_kwh_month"] == rep["kwh"]
    assert diag["savings_eur_month"] == rep["eur"]
    assert diag["savings_pct"] == rep["pct"]
    assert diag["ca_deviation_k"] == round(regq.deviation_k, 3)
    assert diag["ca_time_in_band"] == regq.time_in_band_pct
    assert diag["ca_cycles_per_h"] == round(regq.cycles_per_hour, 2)
    assert diag["ca_minutes"] == round(regq.minutes, 0)
    assert ref is not None
    assert diag["ref_offset"] == round(ref.offset, 2)
    assert diag["ref_offset_dev"] == round(ref.deviation, 2)
    assert diag["ref_offset_trusted"] == ref.trusted
    assert diag["ref_offset_conditioning"] is True
    assert diag["tau_confidence"] == round(settle_confidence(tau), 3)
    assert diag["tau_settled"] == tau.settled
    assert diag["tau_settle_minutes"] == round(tau.minutes, 0)
    assert diag["cool_sp_compensated"] == compensated_setpoint(26.0, ref, enabled=True)


# ---------------------------------------------------------------------------
# DiagnosticsCollector — the ONE broad boundary (plan 5.6)
# ---------------------------------------------------------------------------


def test_safe_collect_success_returns_collect_result_untouched() -> None:
    collector = DiagnosticsCollector(logging.getLogger("poise.test.collector"))
    payload = {"outcome_n": 3}
    defaults = {"outcome_n": 0}
    result = collector.safe_collect(lambda: payload, defaults)
    assert result is payload  # replace-on-success, never merged
    assert defaults == {"outcome_n": 0}  # defaults never mutated


def test_safe_collect_failure_returns_the_same_defaults_object_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Degradation semantics: any exception inside the boundary swallows into
    the UNTOUCHED defaults object; one DEBUG record with the exact historical
    text + traceback on the INJECTED channel (5A lesson: the channel is
    behaviour — the coordinator passes its own logger)."""
    channel = "custom_components.poise.coordinator"
    collector = DiagnosticsCollector(logging.getLogger(channel))
    defaults = {"outcome_n": 0}
    partial: list[str] = []

    def failing_collect() -> dict[str, object]:
        partial.append("fold-1 ran")  # folds BEFORE the raise stay applied
        raise RuntimeError("injected fold failure")

    with caplog.at_level(logging.DEBUG, logger=channel):
        result = collector.safe_collect(failing_collect, defaults)
    assert result is defaults
    assert partial == ["fold-1 ran"]
    records = [
        r
        for r in caplog.records
        if r.getMessage() == "Poise outcome/savings diagnostics failed"
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG
    assert records[0].name == channel
    assert records[0].exc_info is not None  # exc_info=True: traceback attached


def test_safe_collect_swallows_non_runtime_errors_too() -> None:
    collector = DiagnosticsCollector(logging.getLogger("poise.test.collector"))
    defaults: dict[str, object] = {}

    def raising() -> dict[str, object]:
        raise KeyError("kwh")  # e.g. a malformed report dict

    assert collector.safe_collect(raising, defaults) is defaults


def test_the_idle_cause_inputs_are_decided_on_unrounded_values() -> None:
    """#26 review: the episode shadow's idle cause reads the rules' own line,
    not the one-decimal display copy of ``rh_max_safe``."""

    def over(rh: float) -> tuple[bool, float]:
        diag = _climate_band(
            cool_ac=None,
            hvac_modes=["heat", "off"],
            rh=rh,
            room=23.0,
            t_out_eff=14.0,
            rh_out=70.0,
        )
        inputs = diag["vent_idle_inputs"]
        assert isinstance(inputs, dict)
        assert inputs["outside_drier"] is True
        limit = diag["rh_max_safe"]
        assert isinstance(limit, float)
        return bool(inputs["room_over_safe"]), limit

    lo, hi = 60.0, 75.0
    assert (over(lo)[0], over(hi)[0]) == (False, True)
    for _ in range(40):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if over(mid)[0] else (mid, hi)
    # the flag flips at the exact line; the display rounds that line
    assert over(hi + 1e-6) == (True, round(hi, 1))
    assert over(lo - 1e-6)[0] is False
