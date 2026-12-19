"""Pure composition wrappers for the diagnostics shadows.

Every evaluation *kernel* is already a pure function in its established module
(``predict_peak_operative``/``shading_target_position`` in
``control/cover_shading.py``, ``evaluate_shadow`` in ``control/mpc_shadow.py``,
``evaluate_thermal_shadow`` in ``multi/shadow.py``, the comfort indices in
``comfort/*``, the outcome/savings folds in ``control``/``estimation``).  This
module therefore holds only COMPOSITION: the argument preparation and dict
assemblies the tick orchestrator's finalize/climate segments performed
inline.  The *call sites* stay in the tick orchestrator, each inside its OWN
narrow error boundary (ADR-0065: the finalize domain is six independent
segments, the climate band is the live humidity decision plus the pure
shadows).  That is why the ``objs`` helpers below come in per-segment
fragments instead of one flat assembly: a failing segment contributes nothing
and every other segment still publishes its own keys.

PATCH SURFACES: of the finalize kernels only ``predict_peak_operative`` is one
(``test_phase0_fault_shadow_domain``), and since plan O.4 it is patched on the
module that OWNS it — ``control.cover_shading`` — which is also where the
orchestrator reads it at call time.  ``shading_target_position`` and the
``_lifecycle`` members are plain imports there now.  Every composition that
moved such a call still takes it as a ``*_fn`` parameter; nothing here binds
those names at import time.  The MPC/TPI/PI kernels
(``evaluate_shadow``/``evaluate_tpi_shadow``/``evaluate_pi_shadow``) and the
kernels no test patches (comfort indices, ``rh_high_for_category``,
``settle_confidence``, ``compensated_setpoint``) are imported directly by the
orchestrator and are not a patch surface.

Error-path residual: ``evaluate_cover_shadow`` fuses the peak forecast +
shading decision + binding classification into one call, so a raise in
``shading_target_position_fn`` AFTER a successful peak forecast leaves the
caller's peak default in place.  ``shading_target_position`` is total for every
finite or NaN float input (only comparisons, ``abs``, ``min`` and ``int()`` on
the literal ``0.0``/finite products; a NaN peak falls through to the "hold"
branch) — the sole raising input is a ``+inf`` peak (``int(inf)`` →
``OverflowError``), which requires a degenerate ``+inf``-producing EKF model
while identified.  The window is therefore practically unreachable; recorded
here instead of splitting the mandated composition.

Hass-free, mypy --strict, py310-clean; measured by the PURE coverage gate
(``tests/test_phase8_shadows.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from ..comfort.dual_setpoint import published_lower_cause
from ..comfort.fan_circulation import FAN_ONLY_LOW, fan_circulation
from ..comfort.fan_cooling import fan_cool_setpoint, fan_velocity
from ..comfort.free_running import free_running_widen
from ..comfort.humidity import rh_high_for_category
from ..comfort.mold import (
    DEFAULT_F_RSI,
    max_safe_rh,
    surface_relative_humidity,
    surface_temperature,
)
from ..comfort.mould_risk import (
    DEFAULT_SUBSTRATE,
    INDEX_ENGAGE,
    SUBSTRATES,
    acute_wet,
    critical_rh,
    required_air_temperature,
)
from ..comfort.pmv import (
    clo_dynamic,
    pmv_ppd,
    pmv_validity,
    predictive_clo,
    resolve_room_profile,
)
from ..comfort.ventilation import (
    DEFAULT_DRY_WARN_GM3,
    VentConfig,
    evaluate_ventilation,
    resolve,
)
from ..control.reference_offset import compensated_setpoint
from ..estimation.psychrometrics import absolute_humidity
from ..estimation.tau_settle import settle_confidence
from ..multi.discovery import EntitySnapshot
from ..multi.resolvers import ThermalDemand

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from ..comfort.en16798 import Category
    from ..comfort.humidity import HumidityDecision
    from ..comfort.thermal_shock import AdaptiveCool
    from ..control.hdh_savings import HdhConfig, HdhSavings
    from ..control.mpc_shadow import MpcShadow
    from ..control.outcome_scoring import OutcomeStats
    from ..control.pi_shadow import PiShadow
    from ..control.reference_offset import OffsetEstimate
    from ..control.regulation_quality import RegulationQuality
    from ..control.tpi_shadow import TpiShadow
    from ..estimation.tau_settle import TauSettle
    from ..estimation.thermal_ekf import ThermalModel
    from ..multi.lifecycle import DeviceLifecycle, LifecyclePolicy
    from ..multi.model import Direction
    from ..multi.resolvers import DeviceRuntime
    from ..multi.shadow import ThermalShadow

# ADR-0066 N2: how close the mould floor must come to the effective cooling
# edge before that edge counts as protection-BOUND [K]. Half a display step:
# the edge travels on the published 0.1 grid while the floor is continuous, so
# an exact ">=" would miss the very case the guard exists for.
_PROTECTED_EDGE_TOL_K = 0.05

# ADR-0066 N6: the RELEASE margin of the same comparison, once ``mold_guard``
# is the advice that stands. The entry tolerance above is half a display step
# and therefore a POINT comparison — in a flat whose rooms sit exactly on their
# cooling edge (bedroom and kitchen, 2026-09-14: room 22.0, edge 22.0, indoor
# humidity 0.2 g/m³ under its own safe ceiling) a tenth of a gram flips it, and
# the advice flickered between two neighbouring rooms and between two ticks of
# the same one. The release is therefore asymmetric, like every other threshold
# pair in the axis: enter within 0.05 K of the edge, let go only 0.35 K below
# it. That is roughly three display steps — enough that the released state is
# visibly different from the entered one, not so much that a real recovery is
# held back for long.
_GUARD_RELEASE_TOL_K = 0.35

# ADR-0071: the substrate the dose model runs on. Not a configuration option in
# this release (``mould_risk.ROOM_PROFILE_SUBSTRATE`` is the prepared map for
# the later config step), so the diagnostics resolve the same default the
# floors stage uses rather than inventing a second source of truth.
_MOULD_SPEC = SUBSTRATES[DEFAULT_SUBSTRATE]


def _mould_reason(
    *, rh: float | None, engaged: bool, index: float, wet_hours: float
) -> str:
    """The tick's mould verdict label, re-derived from the advanced dose.

    Mirrors the engage ladder of ``mould_risk.evaluate`` exactly — index over
    ``INDEX_ENGAGE`` first, then the acute 48 h backstop, hysteresis holds
    otherwise — over the THREE numbers that ladder reads. Re-deriving instead
    of transporting ``MouldRisk.reason`` is forced, not preferred: the tick's
    verdict object has no route into this composition (see the ``mould_*``
    parameters of :func:`compose_climate_band`). Re-running ``evaluate`` here
    is NOT an option — it would advance the dose a second time in one tick.
    """
    if rh is None:
        return "no_humidity"
    if not engaged:
        return "clear"
    if index < INDEX_ENGAGE and acute_wet(wet_hours):
        return "acute"
    return "index"


class PredictPeakOperativeFn(Protocol):
    """Call shape of ``control.cover_shading.predict_peak_operative``."""

    def __call__(
        self,
        t_now: float,
        t_out: float,
        q_series: list[float],
        *,
        alpha: float,
        beta_s: float,
        dt_h: float,
        confident: bool,
    ) -> float: ...


class ShadingTargetPositionFn(Protocol):
    """Call shape of ``control.cover_shading.shading_target_position``."""

    def __call__(
        self,
        *,
        peak: float,
        t_upper: float,
        current_position: float,
        oriented_q: float,
    ) -> tuple[int, str]: ...


class EvaluateThermalShadowFn(Protocol):
    """Call shape of ``multi.shadow.evaluate_thermal_shadow``."""

    def __call__(
        self,
        snapshot: EntitySnapshot,
        demand: ThermalDemand,
        *,
        runtime: DeviceRuntime | None,
    ) -> ThermalShadow: ...


def neutral_shadow_objs(lifecycle_health: str) -> dict[str, Any]:
    """The neutral shadow seed every segment overwrites with its own keys.

    Deliberately WITHOUT the ``compressor_gate_would_block`` /
    ``compressor_mode_hold_remaining`` keys: they exist only once the
    lifecycle segment folded, so the published key set shrinks by exactly
    those two when THAT segment fails (since F-LIFECYCLE nothing else can
    suppress them).  ``lifecycle_health`` is the pre-tick lifecycle's health,
    which therefore survives a failing fold (pinned by
    test_phase0_fault_shadow_domain).
    """
    return {
        "pi_active": False,
        "pi_setpoint": None,
        "pi_offset": None,
        "multi_active_source": None,
        "multi_reason": "shadow_error",
        "multi_severity": "info",
        "multi_blocked": [],
        "multi_min_off_remaining": 0,
        "multi_device_health": lifecycle_health,
        "tpi_active": False,
        "tpi_duty": None,
        "tpi_valve_percent": None,
        "mpc_active": False,
        "mpc_power": None,
        "mpc_weight": None,
        "mpc_setpoint": None,
        "mpc_regime": "hold",
    }


def evaluate_cover_shadow(
    *,
    operative: float,
    t_out_eff: float,
    q_solar: float,
    cool_sp: float,
    lower_cause: str,
    model: ThermalModel,
    identified: bool,
    temperature_std: float,
    predict_peak_operative_fn: PredictPeakOperativeFn,
    shading_target_position_fn: ShadingTargetPositionFn,
) -> tuple[float, int, str, str]:
    """Predictive solar-shading shadow (ADR-0043) + binding classification.

    Forecasts the peak operative temperature (Tier-2 linear while the EKF is
    not identified, e.g. summer) and what a cover *would* do — diagnostic
    only, no cover is moved.  Returns ``(peak, position, reason, binding)``.
    The two kernels arrive as ``*_fn`` parameters; the orchestrator resolves
    ``predict_peak_operative`` off ``control.cover_shading`` at call time
    (the patched fault-injection surface) and imports the other plainly.

    ADR-0071 §4.4/§4.5: ``binding`` used to be RECONSTRUCTED here, as
    ``"mold" if mold_min and mold_min >= heat_sp else "en16798"`` — an
    unrounded floor compared against the ROUNDED ``heat_sp``, which mislabelled
    every case where the 0.1 K rounding moved the setpoint across the floor,
    and which additionally read a legitimate 0.0 °C floor as "no floor" through
    the truthiness test.  A cause cannot be recovered from a rounded result; it
    has to be recorded where the ``max()`` is taken.  ``comfort.dual_setpoint``
    now does exactly that and publishes ``ComfortDecision.lower_cause``, and
    this function is simply told the answer (``lower_cause``).  Both
    ``mold_min`` and ``heat_sp`` are gone from the signature: they existed only
    to feed that broken reconstruction.  N1: the whole cause is handed over,
    not just "is it mould" — the yes/no form had flattened every other cause
    to "en16798".
    """
    peak = predict_peak_operative_fn(
        operative,
        t_out_eff,
        [q_solar] * 36,
        alpha=model.alpha,
        beta_s=model.beta_s,
        dt_h=5.0 / 60.0,
        confident=identified and temperature_std < 0.5,
    )
    pos, reason = shading_target_position_fn(
        peak=peak,
        t_upper=cool_sp,
        current_position=0.0,
        oriented_q=q_solar,
    )
    # ADR-0071 N1: the decided cause, published as such ("mold" keeps its
    # spelling for ``control/hub_aggregate`` and the card).
    binding = published_lower_cause(lower_cause)
    return peak, pos, reason, binding


def capped_elapsed_min(last_mono: float | None, now: float, tick_min: float) -> float:
    """Real elapsed minutes since ``last_mono``, capped at two ticks.

    Event-driven refreshes book < 60 s, not a flat tick; the cap keeps a masked
    gap at ~2 ticks instead of silently over/under-crediting the
    HDH/outcome/CA/offset/tau folds.  First observation (``last_mono is None``)
    books exactly one tick.  The anchors themselves stay owned by the caller.
    """
    if last_mono is not None:
        elapsed = (now - last_mono) / 60.0
        return min(max(elapsed, 0.0), 2.0 * tick_min)
    return tick_min


def evaluate_multi_shadow(
    *,
    entity_id: str,
    hvac_modes: Iterable[object],
    available: bool,
    direction: Direction | None,
    target: float | None,
    runtime: DeviceRuntime,
    evaluate_thermal_shadow_fn: EvaluateThermalShadowFn,
) -> ThermalShadow:
    """Thermal-arbitration shadow (ADR-0046): transient ZoneDevice.

    Builds the ``EntitySnapshot``/``ThermalDemand`` inputs and dispatches the
    kernel via ``*_fn`` (the coordinator resolves ``evaluate_thermal_shadow``
    from its globals at call time).  Runs in the LAST finalize segment: it
    consumes the folded lifecycle's ``DeviceRuntime``, so it is the one
    segment with a real data dependency on its predecessor.
    """
    return evaluate_thermal_shadow_fn(
        EntitySnapshot(
            entity_id=entity_id,
            domain="climate",
            hvac_modes=tuple(str(m) for m in hvac_modes),
            available=available,
        ),
        ThermalDemand(direction, target),
        runtime=runtime,
    )


def mpc_shadow_objs(shadow: MpcShadow) -> dict[str, Any]:
    """The MPC segment's five ``shadow_objs`` keys (ADR-0033)."""
    return {
        "mpc_active": shadow.active,
        "mpc_power": shadow.power,
        "mpc_weight": shadow.weight,
        "mpc_setpoint": shadow.setpoint,
        "mpc_regime": shadow.regime,
    }


def tpi_shadow_objs(tpi: TpiShadow) -> dict[str, Any]:
    """The TPI segment's three ``shadow_objs`` keys (ADR-0036)."""
    return {
        "tpi_active": tpi.active,
        "tpi_duty": tpi.duty,
        "tpi_valve_percent": tpi.valve_percent,
    }


def pi_shadow_objs(pi: PiShadow) -> dict[str, Any]:
    """The PI segment's three ``shadow_objs`` keys (ADR-0037)."""
    return {
        "pi_active": pi.active,
        "pi_setpoint": pi.setpoint,
        "pi_offset": pi.offset,
    }


def lifecycle_shadow_objs(
    *,
    lifecycle: DeviceLifecycle,
    now_wall: float,
    multi_policy: LifecyclePolicy,
    comp_pol: LifecyclePolicy,
    comp_block: str | None,
    min_off_remaining_fn: Callable[[DeviceLifecycle, float, LifecyclePolicy], float],
    mode_hold_remaining_fn: Callable[[DeviceLifecycle, float, LifecyclePolicy], float],
) -> dict[str, Any]:
    """The lifecycle segment's four keys, incl. both ``compressor_gate_*``.

    ``lifecycle`` is the freshly folded ``DeviceLifecycle``; the two
    remaining-time kernels arrive as ``*_fn`` parameters so the coordinator
    keeps dispatching them through its ``_lifecycle`` module-global alias at
    call time.  These are the two keys the neutral fallback deliberately omits
    — since F-LIFECYCLE the fold is independent of the other shadows, so they
    are absent only when the fold ITSELF fails.
    """
    return {
        "multi_min_off_remaining": round(
            min_off_remaining_fn(lifecycle, now_wall, multi_policy)
        ),
        "multi_device_health": lifecycle.health,
        "compressor_gate_would_block": comp_block or "",
        "compressor_mode_hold_remaining": round(
            mode_hold_remaining_fn(lifecycle, now_wall, comp_pol)
        ),
    }


def arbitration_shadow_objs(multi_shadow: ThermalShadow) -> dict[str, Any]:
    """The thermal-arbitration segment's four keys (ADR-0046)."""
    return {
        "multi_active_source": multi_shadow.active_source,
        "multi_reason": multi_shadow.reason,
        "multi_severity": multi_shadow.severity,
        "multi_blocked": list(multi_shadow.blocked),
    }


def compose_climate_band(
    *,
    heat_sp: float,
    cool_sp: float,
    room: float,
    room_decide: float,
    t_rm_eff: float,
    t_mrt: float,
    rh: float | None,
    eff_cool: float,
    mode: str,
    window_open: bool,
    occupied: bool,
    presence_level: str,
    absent_min: float,
    home_present: bool | None,
    category: Category,
    cool_hard_cap: float,
    cool_ac: AdaptiveCool | None,
    hum: HumidityDecision,
    abs_humidity_gkg: float | None,
    hvac_modes: list[str],
    has_fan_modes: bool,
    fan_mode: str | None,
    hvac_action: str | None,
    t_out_eff: float | None = None,
    t_out_measured: float | None = None,
    rh_out: float | None = None,
    # #16: the FINAL mean, advanced by the caller (``advance_surface_mean``);
    # the band only consumes and publishes it, None included.
    surface_rh_mean: float | None = None,
    co2: float | None = None,
    prev_vent_active: bool = False,
    prev_vent_reason: str = "",
    prev_vent_blocked: str = "",
    t_forecast_day: float | None = None,
    room_profile: str | None = None,
    clo_offset: float = 0.0,
    # --- ADR-0071 VTT mould dose (advanced by ``stage_safety_floors``) ------
    # These arrive from ``runtime.humidity`` because the tick's ``MouldRisk``
    # itself has no transport into this composition: ``PreparePhase`` may not
    # grow a collaborator (its ``__slots__`` are pinned by the structure gate)
    # and ``_stage_climate_band``'s parameter list is fixed by the orchestrator
    # that calls it.  The floors stage writes the advanced dose back onto the
    # humidity runtime EARLIER IN THE SAME TICK, so these are that tick's real
    # values, not a stale copy.
    mould_index: float = 0.0,
    mould_wet_hours: float = 0.0,
    mould_engaged: bool = False,
    # ADR-0071 §4.5: the mould floor's binding verdict, decided at the source
    # in ``dual_setpoint.decide`` (``lower_cause == "mould"``) rather than
    # re-derived from a rounded setpoint.
    mould_binds: bool = False,
) -> dict[str, object]:
    """Pure climate-band shadow composition + ``climate_diag`` assembly.

    The free-running (ADR-0023 §1), idle-recirculation fan (ADR-0053),
    elevated-air-speed cool setpoint (ASHRAE 55) and PMV/PPD (ADR-0054,
    ISO 7730) shadows over the *effective* (raised) cool band, plus the
    assembled diagnostics dict.  The humidity decision itself (and the
    ``dry_active`` latch) stays LIVE in ``TickOrchestrator._climate_humidity``
    behind its own boundary; this composition runs in the SEPARATE
    ``_climate_shadows`` boundary (ADR-0065), so a failing shadow costs only
    the published ``climate_diag`` keys and never the dry nudge.

    ``fan_velocity`` estimates the occupied-zone air speed from the actuator's
    real fan state (still air unless the indoor fan actually moves air) — feeds
    the fan-CE + PMV SHADOW only; the write path keeps the 0.1 baseline.  No
    presence entity yet for the fan preview → the presence-less opt-in path
    with the policy forced on.
    """
    # ADR-0023 §1 free-running widening (shadow): the EN adaptive band
    # widens the dead-band only while the room floats in the fixed band.
    fr = free_running_widen(
        heat_op=heat_sp,
        cool_op=cool_sp,
        room=room_decide,
        t_rm=t_rm_eff,
        category=category,
    )
    # ADR-0053 idle-recirculation SHADOW (preview, no writes).
    can_recirc = "fan_only" in hvac_modes or has_fan_modes
    fan = fan_circulation(
        occupied=occupied,
        in_deadband=heat_sp <= room_decide <= eff_cool,
        active_mode=mode,
        window_open=window_open,
        can_recirculate=can_recirc,
        policy=FAN_ONLY_LOW,
        presence_optin=True,
    )
    # Elevated air speed (ASHRAE 55) SHADOW.
    fan_v = fan_velocity(
        fan_mode=fan_mode, hvac_action=hvac_action, can_recirculate=can_recirc
    )
    fan_cool_sp, fan_ce = fan_cool_setpoint(
        cool_sp=eff_cool,
        air_speed=fan_v,
        fan_running=can_recirc,
        upper_cap=cool_hard_cap,
    )
    # ADR-0054 SHADOW: ISO 7730 PMV/PPD — humidity and the (estimated) fan
    # velocity finally enter the comfort evaluation; diagnostic only.  clo is
    # the graded ASHRAE 55 predictive model on the running mean, blended with
    # today's forecast daily mean when the glue provides one (Nachtrag V1),
    # plus the room profile's surcharge and its met with the ASHRAE dynamic-
    # insulation correction (Nachtrag V2).
    prof = resolve_room_profile(room_profile)
    clo_val = clo_dynamic(
        predictive_clo(t_rm_eff, t_forecast_day, household_offset=clo_offset)
        + prof.clo_add,
        prof.met,
    )
    # V3: outside the ISO 7730 domain (sleeping at 0.7 met) no PMV number is
    # published — the absent value silences the card lamp (ADR-0049 §6), the
    # flag says why, and clo/met stay visible for field plausibility.
    # V5: the REAL RH (never the 50 % display fallback) adds the
    # near-saturation domain edge — a just-used shower masks the PMV, and with
    # it the PPD fold, the offset readiness and the tier-2 dwell.
    valid = pmv_validity(met=prof.met, clo=clo_val, rh=rh)
    pmv_out: float | None = None
    ppd_out: float | None = None
    cat_out: str | None = None
    if valid:
        pmv = pmv_ppd(
            t_air=room,
            t_mrt=t_mrt if t_mrt is not None else room,
            rh=rh if rh is not None else 50.0,
            velocity=fan_v,
            clo=clo_val,
            met=prof.met,
        )
        pmv_out, ppd_out, cat_out = pmv.pmv, pmv.ppd, pmv.category
    # ADR-0066 humidity axis (all monitor/advice-only, never the write path).
    # A: absolute humidity in the ecosystem unit; B: surface-RH EWMA (the mould
    # CAUSE) + ventilation advice; C: mould-safe RH ceiling + fabric conflict.
    w_in = absolute_humidity(room, rh) if rh is not None else None
    # ADR-0066 N4.1: the outdoor humidity pairs the CURRENT outdoor RH with the
    # MEASURED outdoor temperature — never with ``t_out_eff``, which substitutes
    # T_rm or a 5 °C fallback when the sensor is silent. Those two belong to
    # different moments (or to no moment at all), and the product is an air
    # state that never existed. Measured against a mild outdoor spell the
    # substitute runs ~5 g/m³ too dry, which inverts the sign of ``delta`` and
    # turns "outside is muggier" into "open the window". Without the
    # measurement the moisture rules stay silent — the per-rule gates in
    # ``ventilation_advise`` keep the building-protection rules running
    # regardless. The mould chain below is untouched and keeps ``t_out_eff``:
    # there the substitute is a THERMAL boundary and errs toward colder
    # surfaces, i.e. toward protection.
    w_out = (
        absolute_humidity(t_out_measured, rh_out)
        if t_out_measured is not None and rh_out is not None
        else None
    )
    surface_pct = (
        100.0 * surface_relative_humidity(room, rh, t_out_eff)
        if rh is not None and t_out_eff is not None
        else None
    )
    surface_mean = surface_rh_mean
    # ADR-0071: the safe-RH ceiling is solved for the LIVE critical humidity of
    # the surface, not for a fixed 80 %. ``critical_rh`` is a pure function of
    # the surface temperature and the substrate class — no dose state enters it
    # — so evaluating it here yields exactly the ``MouldRisk.critical_rh`` of
    # this tick. Below ~20 °C surface it rises above 80 %, which correctly
    # RELAXES the published ceiling on a cold wall instead of alarming on a
    # value at which nothing can grow.
    rh_crit = (
        critical_rh(surface_temperature(room, t_out_eff), _MOULD_SPEC)
        if t_out_eff is not None
        else None
    )
    rh_max = (
        max_safe_rh(room, t_out_eff, limit=rh_crit / 100.0)
        if t_out_eff is not None and rh_crit is not None
        else None
    )
    abs_max = absolute_humidity(room, rh_max) if rh_max is not None else None
    # Recomputed with the SAME pure function + inputs as the floors stage
    # (pipeline_prepare), so this is by construction the undisturbed DIAGNOSTIC
    # mould value — never the window-suppressed write value (design B.2 note).
    # ``required_air_temperature`` is stateless: the DOSE decided whether the
    # floor applies at all (``mould_engaged``), the floor itself is pure
    # psychrometry over the current reading and can be re-derived safely.
    # TWO values, because ADR-0071 split what used to be one. ``required`` is
    # the psychrometric answer to "how warm must the air be to keep these
    # surfaces safe" — always available, dose or no dose. ``mold_min`` is the
    # ENFORCED floor and exists only once the dose engaged it. Heating and
    # guard 5 (which vetoes a real comfort decision) read the enforced value;
    # the mould GUARD advice reads the requirement, because a recommendation
    # costs nothing and must not wait weeks for the dose to mature.
    required: float | None = None
    required_capped = False
    if rh is not None and t_out_eff is not None:
        required, required_capped = required_air_temperature(
            t_out=t_out_eff,
            rh_room=rh,
            t_room=room,
            f_rsi=DEFAULT_F_RSI,
            spec=_MOULD_SPEC,
        )
    # #17: ``mould_engaged`` is the hysteresis CARRY; held while the humidity
    # is unknown it is no floor, so it is published only with a reading.
    mould_engaged = mould_engaged and rh is not None
    mold_min = required if mould_engaged else None
    mold_capped = required_capped if mould_engaged else False
    mould_reason = _mould_reason(
        rh=rh, engaged=mould_engaged, index=mould_index, wet_hours=mould_wet_hours
    )
    edge_protected = (
        mold_min is not None and mold_min >= eff_cool - _PROTECTED_EDGE_TOL_K
    )
    evaluation = evaluate_ventilation(
        w_in_gm3=w_in,
        w_out_gm3=w_out,
        surface_rh_mean_pct=surface_mean,
        # ADR-0071 §4.5: the SAME source-decided verdict the cover shadow
        # gets, instead of a second unrounded-vs-rounded comparison.
        mold_floor_binding=mould_binds,
        mold_capped=mold_capped,
        room_at_thermal_floor=mold_min is not None and room <= mold_min + 0.2,
        co2_ppm=co2,
        window_open=window_open,
        occupied=occupied,
        prev_moisture_comfort=prev_vent_active,
        # N5: the room's own relative humidity — the same reading ``w_in``
        # above was computed from, so it is present whenever ``w_in`` is. The
        # humidity limits are paired with it because a gram count means a
        # different RH at every room temperature (ADR-0066 N5).
        rh_pct=rh,
        # Rule 3t (free-cooling, v0.188.0): thermal inputs + capability gate.
        # cool/fan capability from the device's advertised surfaces — the
        # window-only zones this rule exists for have neither.
        # N5: TWO room temperatures. ``room_c`` is the AIR, for the dT
        # hysteresis (a window exchanges air); ``room_decide_c`` is what the
        # comfort solver judges by — operative when the MRT model is on — and
        # it is what ``eff_cool`` is compared against everywhere else in this
        # composition (see ``in_deadband`` above). Feeding the air temperature
        # into BOTH was the defect: with warm surfaces the solver said "too
        # warm" while rule 3t saw no cooling need.
        room_c=room,
        room_decide_c=room_decide,
        cool_edge_c=eff_cool,
        # N5: the MEASURED outdoor temperature, not ``t_out_eff``. This is not
        # a behaviour change but the structural form of an invariant N4.1
        # created: rule 3t requires ``delta``, ``delta`` requires ``w_out``,
        # ``w_out`` requires ``t_out_measured`` — and whenever that is present
        # ``t_out_eff`` IS it (the substitute only appears when the reading is
        # absent). Passing the measurement directly means a later change to
        # the fallback cannot reach this rule by accident.
        t_out_c=t_out_measured,
        cool_capable="cool" in hvac_modes,
        fan_capable=has_fan_modes,
        prev_heat_out=prev_vent_reason == "heat_out",
        # N6: an airing episode THIS axis asked for is still running. Both
        # open-advices that argue from moisture count; ``heat_out`` does not —
        # that one is the thermal rule and carries its own guards.
        prev_moisture_airing=prev_vent_reason == "moisture_out",
        # N7: the protection entry holds on its OWN reason, so the axis can
        # grow cause-specific hysteresis one rule at a time.
        # #15 D: ``mold_risk`` is the protection episode, escalated.
        prev_moisture_protect=prev_vent_reason in ("moisture_protect", "mold_risk"),
        # N2: the mould guard. The EDGE is what matters, not which value the
        # floor happened to raise: a floor under the setpoint (the winter
        # normal case, floor 22.1 / edge 25.0) leaves free-cooling perfectly
        # sound, while a floor that has reached the cooling edge turns that
        # edge into a protection value nobody should air the room down to.
        surface_rh_pct=surface_pct,
        rh_max_safe_pct=rh_max,
        # N8: guard 5 compares the SURFACE mean, so it needs the surface's own
        # limit. Same precondition as ``rh_max`` above — both need t_out.
        critical_rh_pct=rh_crit,
        cool_edge_protected=edge_protected,
        # ADR-0071: the same comparison on the UNGATED requirement — "the
        # fabric would need it warmer than the cooling edge", whether or not
        # the dose has earned the right to heat for it yet.
        # N6: asymmetric, keyed on the advice that stood last tick. Both
        # numbers live here and never reach the pure rule, so the hysteresis
        # belongs here too — the same place ``cool_edge_protected`` is decided.
        surface_needs_warmer=(
            required is not None
            and required
            >= eff_cool
            - (
                _GUARD_RELEASE_TOL_K
                if prev_vent_reason == "mold_guard"
                else _PROTECTED_EDGE_TOL_K
            )
        ),
        # #15 D: the dose says how long the fabric has been wet (escalation to
        # ``mold_risk``); the comfort entry uses the zone's own RH bound.
        mould_wet_hours=mould_wet_hours,
        mould_engaged=mould_engaged,
        prev_protect_blocked=prev_vent_blocked in ("moisture_protect", "mold_risk"),
        cfg=VentConfig(moist_rh_pct=rh_high_for_category(category)),
    )
    vent = resolve(evaluation)
    return {
        "abs_humidity_gm3": round(w_in, 1) if w_in is not None else None,
        "abs_humidity_out_gm3": round(w_out, 1) if w_out is not None else None,
        "surface_rh": round(surface_pct, 1) if surface_pct is not None else None,
        "surface_rh_mean": (
            round(surface_mean, 2) if surface_mean is not None else None
        ),
        "mold_capped": mold_capped,
        # ADR-0071: what the dose model actually knows, published so a field
        # report can distinguish "wall is chronically wet" from "shower peak".
        "mould_index": round(mould_index, 2),
        "mould_engaged": mould_engaged,
        "mould_reason": mould_reason,
        "mould_substrate": DEFAULT_SUBSTRATE.value,
        "rh_max_safe": round(rh_max, 1) if rh_max is not None else None,
        "abs_max_safe": round(abs_max, 1) if abs_max is not None else None,
        "fabric_conflict": (abs_max is not None and abs_max < DEFAULT_DRY_WARN_GM3),
        "vent_action": vent.action,
        "vent_reason": vent.reason,
        "vent_level": vent.level,
        "vent_delta_gm3": vent.delta_gm3,
        "vent_blocked_reason": vent.blocked,
        # #15 D review: the comfort reason's own hysteresis latch — valid this
        # tick even when a higher reason won (payload key, not an attribute).
        "vent_comfort_latch": "moisture_out" in evaluation.open_reasons,
        # #26 review: the idle-cause inputs as the rules saw them (unrounded);
        # transient — the episode shadow reads and drops them.
        "vent_idle_inputs": {
            "room_over_safe": rh is not None and rh_max is not None and rh > rh_max,
            "outside_drier": w_in is not None and w_out is not None and w_in > w_out,
            "cool_edge_protected": edge_protected,
        },
        "cool_sp_eff": cool_ac.cool_sp_eff if cool_ac else cool_sp,
        "cool_sp_active": round(eff_cool, 1),
        "cool_raised": cool_ac.raised if cool_ac else False,
        "cool_raise_reason": cool_ac.reason if cool_ac else "n/a",
        "en_cool_upper": cool_ac.en_upper if cool_ac else 0.0,
        "humidity_action": hum.action,
        "dry_active": hum.dry_active,
        "humidity_reason": hum.reason,
        "abs_humidity_gkg": (
            round(abs_humidity_gkg, 1) if abs_humidity_gkg is not None else None
        ),
        "rh_high_used": rh_high_for_category(category),
        "fr_active": fr.active,
        "fr_heat_sp": round(fr.heat_op, 1),
        "fr_cool_sp": round(fr.cool_op, 1),
        "fr_adaptive_lower": round(fr.adaptive_lower, 1),
        "fr_adaptive_upper": round(fr.adaptive_upper, 1),
        "fan_circ_shadow": fan.action,
        "fan_ce_k": fan_ce,
        "fan_cool_sp_shadow": fan_cool_sp,
        "fan_velocity_ms": round(fan_v, 2),
        "fan_circ_reason": fan.reason,
        "occupied": occupied,
        "presence_level": presence_level,
        "room_absent_min": round(absent_min, 1),
        "home_present": home_present,
        "pmv": pmv_out,
        "ppd": ppd_out,
        "pmv_category": cat_out,
        "clo_used": round(clo_val, 2),
        "clo_source": (
            ("forecast_blend" if t_forecast_day is not None else "rm")
            + ("+offset" if clo_offset else "")
        ),
        "met_used": prof.met,
        "pmv_valid": valid,
        "clo_offset": round(clo_offset, 2),
    }


def build_outcome_diag(
    *,
    outcome_stats: OutcomeStats,
    hdh: HdhSavings,
    hdh_cfg: HdhConfig,
    regq: RegulationQuality,
    ref_offset: OffsetEstimate | None,
    ref_conditioning: bool,
    tau_settle: TauSettle | None,
    eff_cool: float,
) -> dict[str, Any]:
    """The healthy-path ``outcome_diag`` assembly over freshly folded state.

    Pure read-only assembly (ADR-0044/0045/0055/0056) — the state folds
    themselves stay with the caller inside the one
    ``DiagnosticsCollector.safe_collect`` boundary, in order.
    """
    rep = hdh.report(hdh_cfg)
    return {
        "outcome_last_score": outcome_stats.last_score,
        "outcome_ts_avg": outcome_stats.ts_avg,
        "outcome_obs_avg": outcome_stats.obs_avg,
        "outcome_n": outcome_stats.ts_n + outcome_stats.obs_n,
        "savings_kwh_month": rep["kwh"],
        "savings_eur_month": rep["eur"],
        "savings_pct": rep["pct"],
        "ca_deviation_k": round(regq.deviation_k, 3),
        "ca_time_in_band": regq.time_in_band_pct,
        "ca_cycles_per_h": round(regq.cycles_per_hour, 2),
        "ca_minutes": round(regq.minutes, 0),
        # ADR-0055 N1: the comfort-flip gate component (valid-PMV ticks only).
        "ca_ppd": round(regq.ppd, 1),
        "ca_ppd_minutes": round(regq.ppd_minutes, 0),
        "ref_offset": (round(ref_offset.offset, 2) if ref_offset is not None else None),
        "ref_offset_dev": (
            round(ref_offset.deviation, 2) if ref_offset is not None else None
        ),
        "ref_offset_trusted": (ref_offset.trusted if ref_offset is not None else None),
        "ref_offset_conditioning": ref_conditioning,
        "tau_confidence": round(settle_confidence(tau_settle), 3),
        "tau_settled": (tau_settle.settled if tau_settle is not None else None),
        "tau_settle_minutes": (
            round(tau_settle.minutes, 0) if tau_settle is not None else None
        ),
        "cool_sp_compensated": (
            compensated_setpoint(eff_cool, ref_offset, enabled=True)
            if ref_offset is not None
            else None
        ),
    }
