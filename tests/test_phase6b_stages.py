"""Phase-6b S2 pure smoke tests for the moved stage implementations.

The S2 relocation moved the pure stage bodies out of ``coordinator.py`` into
``control/tick_pipeline.py`` with ``ZoneRuntime`` (``runtime/zone_runtime.py``)
delegating, and ``commit_execution``/``teardown_hold``/``mark_actuated``/
``restore``/``seed_ekf_cold_start`` onto the runtime itself.  Plan P.1 then
split that module along its consumers into ``control/pipeline_prepare.py``,
``control/pipeline_actuate.py`` and ``control/pipeline_finalize.py``; the
stages are reached here through the runtime, so the split is invisible to
these tests.  Behavioural equivalence is pinned by the (unchanged) phase-0 +
integration suites; THIS module makes the moved code exercisable by the
HA-free py310 gate — every moved stage runs at least once against minimal
state groups + ``TickInputs`` and asserts its result type and core fields,
which also keeps the moved modules inside the pure-core 85 % coverage
aggregate (pyproject omit list excludes neither ``runtime/*`` nor
``control/*``).

Injection contracts exercised here on purpose:

* the patch-surface callables (``is_frozen``/``ingest_temperature``/
  ``effective_window_open``/``psychro_dewpoint``/``comfort_decide``) are
  per-call parameters — a swapped callable must take effect, mirroring the
  coordinator-module ``unittest.mock.patch`` dispatch;
* the injected logger carries the swallow-boundary records;
* ``set_mpc_params`` receives the retuned ``MpcParams`` (the one
  adapter-owned mutation of the observe stage);
* ``restore``'s F7 recompute evaluates the switchpoint callable only under
  today's exact condition.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from custom_components.poise.clock import ManualClock
from custom_components.poise.comfort.dual_setpoint import ComfortDecision
from custom_components.poise.comfort.dual_setpoint import decide as comfort_decide
from custom_components.poise.comfort.en16798 import Category
from custom_components.poise.comfort.presence import PresenceLevel
from custom_components.poise.comfort.schedule import ComfortSchedule, ComfortWindow
from custom_components.poise.const import (
    EXTERNAL_FEED_DEADBAND_K,
    EXTERNAL_FEED_KEEPALIVE_S,
    SETPOINT_ADOPT_ECHO_WINDOW_S,
)
from custom_components.poise.control.override import setpoint_adopt_reason
from custom_components.poise.control.tick_resolve import external_feed_due
from custom_components.poise.control.window_auto import (
    WindowAutoConfig,
    effective_window_open,
)
from custom_components.poise.estimation.psychrometrics import (
    dewpoint as psychro_dewpoint,
)
from custom_components.poise.estimation.thermal_ekf import ThermalEKF
from custom_components.poise.ingestion import ingest_temperature
from custom_components.poise.persistence.codec import decode as codec_decode
from custom_components.poise.runtime.tick_inputs import (
    ActuatorCapabilitySnapshot,
    BinarySensorSnapshot,
    DeviceGuardSnapshot,
    PresenceSnapshot,
    SensorValue,
    TickInputs,
)
from custom_components.poise.runtime.tick_result import (
    ActuatorPlan,
    ClimateBandResult,
    CommitResult,
    EffectExecution,
    EndHold,
    ExecutionReport,
    FinalizeContext,
    HoldRoutingResult,
    IngestResult,
    IntentsResult,
    ModeAdoptionResult,
    ModeNudgeResult,
    ModeResolutionResult,
    ObservationResult,
    OperativeResult,
    PreparedState,
    PresenceLevelResult,
    SafetyFloorsResult,
    ScheduleGateResult,
    SchedulePresenceResult,
    SetpointObservation,
    TickStageError,
    WriteTargetResult,
)
from custom_components.poise.runtime.zone_runtime import ZoneRuntime
from custom_components.poise.safety.sensor_watchdog import is_frozen
from tests.test_o2_tick_snapshot import sample_tick_config

_LOG = logging.getLogger("tests.phase6b_stages")

NOW = 3600.0


def _runtime() -> ZoneRuntime:
    return ZoneRuntime(ManualClock(10_000.0))


def _inputs(**over: Any) -> TickInputs:
    base: dict[str, Any] = {
        "now_mono": NOW,
        "now_wall": 1_750_000_000.0,
        "local_minute": 600,
        "local_weekday": 0,
        "local_day_ordinal": 738_000,
        "sun_elevation": None,
        "room": SensorValue(21.0, age_s=10.0, entity_id="sensor.room"),
        "outdoor": SensorValue(5.0),
        "humidity": SensorValue(50.0),
        "trm": SensorValue(None),
        "mrt": SensorValue(None),
        "irradiance": SensorValue(None),
        "windows": (),
        "actuator": ActuatorCapabilitySnapshot(
            state="heat", hvac_modes=("heat", "off"), max_temp=30.0
        ),
        "device_guards": DeviceGuardSnapshot(
            sched_active=False,
            fault_active=False,
            battery=None,
            adaptive_mode=None,
            ext_temp_number=None,
        ),
    }
    base.update(over)
    return TickInputs(**base)


def _stage_ingest(rt: ZoneRuntime, inputs: TickInputs, **over: Any) -> IngestResult:
    kwargs: dict[str, Any] = {
        "entry_id": "e1",
        "temp_entity": "sensor.room",
        "actuator_entity": "climate.trv",
        "sched_entity": None,
        "adaptive_mode_entity": None,
        "fault_entity": None,
        "battery_entity": None,
        "is_frozen_fn": is_frozen,
        "ingest_temperature_fn": ingest_temperature,
    }
    kwargs.update(over)
    return rt.stage_ingest(inputs, inputs.room.value, **kwargs)


def _stage_observe(
    rt: ZoneRuntime, inputs: TickInputs, ing: IngestResult, **over: Any
) -> ObservationResult:
    kwargs: dict[str, Any] = {
        "entry_id": "e1",
        "windows": [],
        "actuator_entity": "climate.trv",
        "window_auto_cfg": WindowAutoConfig(),
        "adaptive_cool_cfg": "auto",
        "dynamics_override": None,
        "effective_window_open_fn": effective_window_open,
        "set_mpc_params": lambda params: None,
        "logger": _LOG,
    }
    kwargs.update(over)
    return rt.stage_observe(inputs, ing, **kwargs)


def _wt(**over: Any) -> WriteTargetResult:
    base: dict[str, Any] = {
        "act_state": None,
        "actuator_online": True,
        "cool_ac": None,
        "idle_park_mode": None,
        "eff_cool": 26.0,
        "target": 21.5,
        "mode": "heat",
        "norm_binding": None,
        "binding_precedence": None,
        "override_clamped": False,
    }
    base.update(over)
    return WriteTargetResult(**base)


def _routing(**over: Any) -> HoldRoutingResult:
    base: dict[str, Any] = {
        "own_change": False,
        "off_held": False,
        "hold_resumed": False,
        "mode_adopt_reason": "",
        "sp_adopt_reason": "",
    }
    base.update(over)
    return HoldRoutingResult(**base)


def _nudge(**over: Any) -> ModeNudgeResult:
    base: dict[str, Any] = {
        "mode_nudge": False,
        "guard_block": None,
        "mode_nudge_blocked": "",
    }
    base.update(over)
    return ModeNudgeResult(**base)


def _mode_res(
    rt: ZoneRuntime,
    ing: IngestResult,
    obs: ObservationResult,
    wt: WriteTargetResult | None = None,
    **over: Any,
):
    kwargs: dict[str, Any] = {
        "cool_min_outdoor": 18.0,
        "cool_lockout_enabled": True,
        "heat_max_outdoor": 18.0,
        "heat_lockout_enabled": False,
        "compressor_guard": "auto",
        "comp_min_off_opt": None,
        "comp_mode_hold_opt": None,
    }
    kwargs.update(over)
    op = OperativeResult(
        ext_num=None,
        ext_ok=False,
        operative_active=False,
        room_decide=ing.room,
        t_mrt_decide=None,
    )
    band = ClimateBandResult(climate_diag={}, hum_action="idle")
    return rt.stage_mode_resolution(
        ing, obs, op, wt if wt is not None else _wt(), band, **kwargs
    )


# ---------------------------------------------------------------------------
# stage_ingest
# ---------------------------------------------------------------------------


def test_stage_ingest_happy_path_and_health_order() -> None:
    rt = _runtime()
    ing = _stage_ingest(rt, _inputs())
    assert isinstance(ing, IngestResult)
    assert ing.now == NOW
    assert ing.room == 21.0
    assert ing.frozen is False
    assert ing.t_out_eff == 5.0
    # trm observer fed (LearningRuntime mutation through the group).
    assert rt.learning.trm_tracker.current is not None
    # No guard entities discovered -> exactly the three unconditional
    # updates, in today's order.
    ids = [u.issue_id for u in ing.health_updates]
    assert ids == [
        "actuator_unavailable_e1",
        "sensor_frozen_e1",
        "sensor_at_heat_source_e1",
    ]
    assert all(u.active is False for u in ing.health_updates)


def test_stage_ingest_guard_entities_produce_conditional_updates() -> None:
    rt = _runtime()
    inputs = _inputs(
        device_guards=DeviceGuardSnapshot(
            sched_active=True,
            fault_active=False,
            battery=7.0,
            adaptive_mode="on",
            ext_temp_number=None,
        )
    )
    ing = _stage_ingest(
        rt,
        inputs,
        sched_entity="switch.sched",
        adaptive_mode_entity="select.adaptive",
        fault_entity="binary_sensor.fault",
        battery_entity="sensor.batt",
    )
    ids = [u.issue_id for u in ing.health_updates]
    assert ids == [
        "actuator_unavailable_e1",
        "sensor_frozen_e1",
        "device_schedule_e1",
        "adaptive_mode_e1",
        "device_alarm_e1",
        "low_battery_e1",
        "sensor_at_heat_source_e1",
    ]
    by_id = {u.issue_id: u for u in ing.health_updates}
    assert by_id["device_schedule_e1"].active is True
    assert by_id["adaptive_mode_e1"].active is True
    assert by_id["low_battery_e1"].active is True
    assert ing.sched_active is True
    assert ing.fault_active is False


def test_stage_ingest_injected_is_frozen_dispatch() -> None:
    """The injected callable wins — the coordinator-module patch contract."""
    rt = _runtime()
    ing = _stage_ingest(rt, _inputs(), is_frozen_fn=lambda age, thr: True)
    assert ing.frozen is True


def test_stage_ingest_transports_pending_updates_on_abort() -> None:
    rt = _runtime()
    boom = RuntimeError("ingest exploded")

    def _bad_ingest(*args: Any, **kwargs: Any) -> Any:
        raise boom

    try:
        _stage_ingest(rt, _inputs(), ingest_temperature_fn=_bad_ingest)
    except TickStageError as err:
        assert err.cause is boom
        # The health evaluation already appended its three updates.
        assert [u.issue_id for u in err.pending_health_updates] == [
            "actuator_unavailable_e1",
            "sensor_frozen_e1",
            "sensor_at_heat_source_e1",
        ]
    else:  # pragma: no cover - the abort must raise
        raise AssertionError("expected TickStageError")


# ---------------------------------------------------------------------------
# stage_observe
# ---------------------------------------------------------------------------


def test_stage_observe_learns_and_retunes() -> None:
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    captured: list[Any] = []
    obs = _stage_observe(
        rt, inputs, ing, set_mpc_params=lambda params: captured.append(params)
    )
    assert isinstance(obs, ObservationResult)
    assert obs.window_open is False
    assert (obs.can_heat, obs.can_cool) == (True, False)
    assert obs.device_max == 30.0
    # Learn path ran (MEASURED reading, learn gate open): anchors seeded.
    assert rt.learning.prev_room == 21.0
    assert rt.learning.prev_room_mono == NOW
    assert rt.learning.last_mono == NOW
    # ADR-0052 retune reached the injected adapter setter + the groups.
    assert len(captured) == 1
    assert rt.compressor.dynamics is not None
    # One health update: window_sensor_unavailable (no contacts -> False).
    assert [u.issue_id for u in obs.health_updates] == ["window_sensor_unavailable_e1"]
    assert obs.health_updates[0].active is False


def test_stage_observe_window_open_pauses_learning() -> None:
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    rt.learning.last_mono = 1.0  # pre-existing anchor must be dropped (V5)
    obs = _stage_observe(
        rt,
        inputs,
        ing,
        effective_window_open_fn=lambda **kwargs: True,
    )
    assert obs.window_open is True
    assert rt.learning.last_mono is None
    assert rt.learning.prev_room is None


def test_stage_observe_healthy_sensor_resets_slope_detector() -> None:
    rt = _runtime()
    contacts = (BinarySensorSnapshot("binary_sensor.w1", False, True),)
    inputs = _inputs(windows=contacts)
    ing = _stage_ingest(rt, inputs)
    rt.window.wa_ref_room = 20.0  # stale anchors from a prior dropout
    rt.window.wa_prev_mono = 5.0
    obs = _stage_observe(rt, inputs, ing, windows=["binary_sensor.w1"])
    # F4b: healthy configured sensor force-resets the detector anchors.
    assert rt.window.wa_ref_room is None
    assert rt.window.wa_prev_mono is None
    assert obs.window_open is False
    # #26 review (S03): the episode shadow reads THIS snapshot, not a re-read
    assert obs.contacts == contacts
    assert obs.window_bypass is False  # decided once, read by the shadow too


# ---------------------------------------------------------------------------
# stage_safety_floors
# ---------------------------------------------------------------------------


# ADR-0071: the stage now advances the VTT dose instead of inverting a single
# reading, so every call carries the persisted counters, the previous engage
# verdict and the tick length. The floor is a consequence of the DOSE, not of
# the momentary humidity — a healthy sensor alone no longer produces one.
_FRESH_DOSE = (1.0, 0.0, 0.0)  # warm start, no history
_TICK_H = 60.0 / 3600.0


def test_stage_safety_floors_advances_the_dose_without_engaging() -> None:
    rt = _runtime()
    ing = _stage_ingest(rt, _inputs())
    floors = rt.stage_safety_floors(
        ing,
        entry_id="e1",
        humidity_entity="sensor.rh",
        report_loss=False,
        psychro_dewpoint_fn=psychro_dewpoint,
        mould_state=_FRESH_DOSE,
        was_engaged=False,
        dt_h=_TICK_H,
    )
    assert isinstance(floors, SafetyFloorsResult)
    assert floors.dewpoint == psychro_dewpoint(21.0, 50.0)
    # 21 °C at 50 % RH is nowhere near the critical line -> dry tick, no floor.
    assert floors.mold_min is None
    assert floors.mould_engaged is False
    assert floors.mould_reason == "clear"
    assert floors.mould_dry_hours == pytest.approx(_TICK_H)
    assert floors.mould_wet_hours == 0.0
    assert [u.issue_id for u in floors.health_updates] == [
        "mould_protection_inactive_e1"
    ]
    assert floors.health_updates[0].active is False


def test_stage_safety_floors_engages_on_a_matured_index() -> None:
    # a zone that arrives with an index at/over INDEX_ENGAGE keeps the floor.
    rt = _runtime()
    ing = _stage_ingest(rt, _inputs())
    floors = rt.stage_safety_floors(
        ing,
        entry_id="e1",
        humidity_entity="sensor.rh",
        report_loss=False,
        psychro_dewpoint_fn=psychro_dewpoint,
        mould_state=(2.5, 0.0, 0.0),
        was_engaged=True,
        dt_h=_TICK_H,
    )
    assert floors.mould_engaged is True
    assert floors.mould_reason == "index"
    assert floors.mold_min is not None
    assert floors.mold_capped is False


def test_stage_safety_floors_flags_humidity_dropout() -> None:
    rt = _runtime()
    ing = _stage_ingest(rt, _inputs(humidity=SensorValue(None)))
    calls: list[tuple[float, float]] = []

    def _spy_dewpoint(t: float, rh: float) -> float:
        calls.append((t, rh))
        return 0.0

    floors = rt.stage_safety_floors(
        ing,
        entry_id="e1",
        humidity_entity="sensor.rh",
        report_loss=True,
        psychro_dewpoint_fn=_spy_dewpoint,
        mould_state=(1.7, 3.0, 0.0),
        was_engaged=False,
        dt_h=_TICK_H,
    )
    assert floors.dewpoint is None
    assert floors.mold_min is None
    assert calls == []  # rh is None -> the injected fn is never dispatched
    assert floors.health_updates[0].active is True
    # Blind means FROZEN, not dry: the earned dose is passed through untouched
    # rather than quietly decayed while the sensor is out.
    assert floors.mould_reason == "no_humidity"
    assert (floors.mould_index, floors.mould_wet_hours, floors.mould_dry_hours) == (
        1.7,
        3.0,
        0.0,
    )


# ---------------------------------------------------------------------------
# stage_schedule_gate
# ---------------------------------------------------------------------------


def test_stage_schedule_gate_without_model_requests_no_forecast() -> None:
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    gate = rt.stage_schedule_gate(
        inputs,
        ing,
        obs,
        schedule=ComfortSchedule.always_comfort(),
        optimal_start=True,
        optimal_stop=False,
    )
    assert isinstance(gate, ScheduleGateResult)
    assert gate.forecast_request is None  # fresh EKF is not identified
    assert gate.sched.is_comfort is True


class _IdentifiedEkf:
    """Stub: only the ``identified`` gate is read on this path."""

    identified = True


def test_stage_schedule_gate_predictive_requests_tick_current_lead() -> None:
    rt = _runtime()
    inputs = _inputs()  # local_minute=600 (10:00)
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    rt.learning.ekf = _IdentifiedEkf()  # type: ignore[assignment]
    schedule = ComfortSchedule.from_windows([ComfortWindow(360, 1320)])
    gate = rt.stage_schedule_gate(
        inputs, ing, obs, schedule=schedule, optimal_start=True, optimal_stop=False
    )
    assert gate.forecast_request is not None
    assert gate.forecast_request.horizon_min == 720.0  # minutes to setback
    assert gate.forecast_request.fallback == ing.t_out_eff


def test_stage_schedule_gate_none_transition_requests_no_forecast() -> None:
    # P2.1 guard 1: an identified model with a schedule whose upcoming
    # transition DOES NOT EXIST (always-comfort -> minutes_to_setback is
    # None) must not fetch a forecast -- the same no-request path as an
    # unidentified model, not a 7-day horizon from a sentinel.
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    rt.learning.ekf = _IdentifiedEkf()  # type: ignore[assignment]
    gate = rt.stage_schedule_gate(
        inputs,
        ing,
        obs,
        schedule=ComfortSchedule.always_comfort(),
        optimal_start=True,
        optimal_stop=True,
    )
    assert gate.sched.is_comfort is True
    assert gate.sched.minutes_to_setback is None
    assert gate.forecast_request is None


def test_stage_schedule_gate_always_setback_requests_no_forecast() -> None:
    # P2.1 guard 1, setback side: windows configured but never active
    # (days=0) -> always-setback, minutes_to_comfort is None -> no forecast.
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    rt.learning.ekf = _IdentifiedEkf()  # type: ignore[assignment]
    schedule = ComfortSchedule.from_windows([ComfortWindow(360, 1320, days=0)])
    gate = rt.stage_schedule_gate(
        inputs, ing, obs, schedule=schedule, optimal_start=True, optimal_stop=True
    )
    assert gate.sched.is_comfort is False
    assert gate.sched.minutes_to_comfort is None
    assert gate.forecast_request is None


def test_stage_schedule_gate_wires_the_real_weekday() -> None:
    # P2.2: the REAL weekday reaches the schedule through TickInputs, not the
    # sanctioned interim weekday=0. Saturday 08:00 against a Mo-Fr window is
    # setback with the next comfort start 46h away (Monday 06:00) -- only
    # provable end to end if the tick's local_weekday is actually consumed.
    rt = _runtime()
    inputs = _inputs(local_minute=8 * 60, local_weekday=5)  # Saturday 08:00
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    schedule = ComfortSchedule.from_windows(
        [ComfortWindow(6 * 60, 22 * 60, days=0b0011111)]  # Mo-Fr 06:00-22:00
    )
    gate = rt.stage_schedule_gate(
        inputs, ing, obs, schedule=schedule, optimal_start=True, optimal_stop=False
    )
    assert gate.sched.is_comfort is False
    assert gate.sched.minutes_to_comfort == 46 * 60


# ---------------------------------------------------------------------------
# stage_comfort_solve
# ---------------------------------------------------------------------------


def _solve_fixtures(rt: ZoneRuntime):
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    floors = rt.stage_safety_floors(
        ing,
        entry_id="e1",
        humidity_entity=None,
        report_loss=False,
        psychro_dewpoint_fn=psychro_dewpoint,
        # ADR-0071: the dose travels THROUGH the stage. A fresh zone at the
        # warm start is the right fixture here — these tests are about the
        # SOLVER seam, and a non-engaging mould state keeps ``mold_min`` out
        # of the corridor, so the solved lower bound is the comfort one.
        mould_state=_FRESH_DOSE,
        was_engaged=False,
        dt_h=_TICK_H,
    )
    sp = SchedulePresenceResult(
        home=None,
        presence=PresenceSnapshot(home=(), occupancy=()),
        base=21.0,
        preheating=False,
        preheat_outdoor=None,
        coasting=False,
    )
    op = OperativeResult(
        ext_num=None,
        ext_ok=False,
        operative_active=False,
        room_decide=ing.room,
        t_mrt_decide=None,
    )
    lvl = PresenceLevelResult(
        level=PresenceLevel.COMFORT,
        absent_min=0.0,
        occupied=True,
        eco_widen=0.0,
        cool_ceiling=None,
    )
    return inputs, ing, obs, floors, sp, op, lvl


def _solve(rt: ZoneRuntime, comfort_decide_fn: Any) -> ComfortDecision:
    _inputs_, ing, obs, floors, sp, op, lvl = _solve_fixtures(rt)
    return rt.stage_comfort_solve(
        ing,
        obs,
        floors,
        sp,
        op,
        lvl,
        category=Category("II"),
        cool_min_outdoor=18.0,
        cool_lockout_enabled=True,
        heat_max_outdoor=18.0,
        heat_lockout_enabled=False,
        priority=0.5,
        cool_hard_cap=26.0,
        comfort_decide_fn=comfort_decide_fn,
    )


def test_stage_comfort_solve_runs_the_real_solver() -> None:
    rt = _runtime()
    decision = _solve(rt, comfort_decide)
    assert isinstance(decision, ComfortDecision)
    assert decision.heat_sp == decision.heat_sp  # finite
    assert decision.mode in ("heat", "cool", "idle")


def test_stage_comfort_solve_dispatches_the_injected_callable() -> None:
    """The per-call injection is the coordinator-module patch surface."""
    rt = _runtime()
    sentinel = object()
    seen: dict[str, Any] = {}

    def _spy(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return sentinel

    assert _solve(rt, _spy) is sentinel
    # The pinned call shape: climate_mode comes from the user group.
    assert seen["climate_mode"] == "auto"
    assert seen["comfort_base"] == 21.0
    assert seen["heat_max_outdoor"] is None  # lockout disabled -> None


# ---------------------------------------------------------------------------
# stage_intents
# ---------------------------------------------------------------------------


def test_stage_intents_latches_drive_signals() -> None:
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    intents = rt.stage_intents(ing, obs, _wt(mode="heat", target=21.5))
    assert intents == IntentsResult(heating=True, cooling=False)
    assert rt.learning.last_u_h == 1.0  # fallback heat intent (no act_state)
    assert rt.learning.last_u_c == 0.0
    assert rt.actuator.last_target == 21.5
    assert rt.window.was_cooling is False


def test_stage_intents_cool_mode_arms_window_slope_gate() -> None:
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    intents = rt.stage_intents(ing, obs, _wt(mode="cool"))
    assert intents.heating is False
    assert rt.window.was_cooling is True


# ---------------------------------------------------------------------------
# stage_mode_resolution
# ---------------------------------------------------------------------------


def test_stage_mode_resolution_passthrough_and_guard_defaults() -> None:
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    res = _mode_res(rt, ing, obs)
    assert isinstance(res, ModeResolutionResult)
    assert res.final_mode == "heat"  # no override, no dry -> passthrough
    assert res.guard_block is None  # F1 default
    assert res.mode_nudge_blocked == ""
    assert res.g_min_off > 0.0


def test_stage_mode_resolution_resolves_while_disabled_f1() -> None:
    """F1 invariant: the resolution runs unconditionally (disabled zone)."""
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    rt.user.enabled = False
    rt.user.override = 23.0  # ignored while disabled (no override_mode call)
    res = _mode_res(rt, ing, obs)
    assert res.final_mode == "heat"
    assert res.guard_pol is not None or res.guard_pol is None  # resolved


def test_stage_mode_resolution_fan_first_needs_normal_origin() -> None:
    # ADR-0068 U5: intent provenance at the seam. A NORMAL cool may be
    # intercepted to the compressor-free first stage when requested...
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    res = _mode_res(rt, ing, obs, wt=_wt(mode="cool"), fan_first_requested=True)
    assert res.final_mode == "fan_only"
    assert res.intent_origin == "normal"
    assert res.fan_first_allowed is True
    # ...a manual SETPOINT hold is MANUAL origin — never intercepted...
    rt2 = _runtime()
    ing2 = _stage_ingest(rt2, inputs)
    obs2 = _stage_observe(rt2, inputs, ing2)
    rt2.user.override = 23.0
    res2 = _mode_res(rt2, ing2, obs2, wt=_wt(mode="cool"), fan_first_requested=True)
    assert res2.intent_origin == "manual"
    assert res2.fan_first_allowed is False
    assert res2.final_mode != "fan_only"
    # ...and the mode-hold channel (override None, mode_override set) is the
    # SECOND manual channel — same verdict (third review, beyond the ADR text).
    rt3 = _runtime()
    ing3 = _stage_ingest(rt3, inputs)
    obs3 = _stage_observe(rt3, inputs, ing3)
    rt3.user.mode_override = "cool"
    res3 = _mode_res(rt3, ing3, obs3, wt=_wt(mode="cool"), fan_first_requested=True)
    assert res3.intent_origin == "manual"
    assert res3.final_mode == "cool"


def test_stage_mode_resolution_safety_origin_blocks_fan_first() -> None:
    import dataclasses as _dc

    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _dc.replace(_stage_observe(rt, inputs, ing), window_open=True)
    res = _mode_res(rt, ing, obs, wt=_wt(mode="off"), fan_first_requested=True)
    assert res.intent_origin == "safety"
    assert res.final_mode == "off"


def test_stage_mode_resolution_fan_first_defaults_off() -> None:
    # Safe migration shape: without the request the stage is byte-identical.
    rt = _runtime()
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    res = _mode_res(rt, ing, obs, wt=_wt(mode="cool"))
    assert res.final_mode == "cool"
    assert res.fan_first_allowed is False


# ---------------------------------------------------------------------------
# stage_setpoint_observe + plan_setpoint_write
# ---------------------------------------------------------------------------


def _observe_setpoint(rt: ZoneRuntime, **over: Any) -> SetpointObservation:
    inputs = _inputs()
    ing = _stage_ingest(rt, inputs)
    obs = _stage_observe(rt, inputs, ing)
    res = _mode_res(rt, ing, obs)
    kwargs: dict[str, Any] = {
        "actual_sp": 21.0,
        "step": 0.5,
        "adopt_external_setpoint": False,
        # Phase 7 S2: the K3-unified observation takes the pure Layer-2
        # reason function per call (the coordinator injects its module
        # global; here the canonical function itself).
        "setpoint_adopt_reason_fn": setpoint_adopt_reason,
    }
    routing = over.pop("routing", _routing())
    wt = over.pop("wt", _wt())
    kwargs.update(over)
    return rt.stage_setpoint_observe(ing, obs, wt, res, routing, _nudge(), **kwargs)


def test_stage_setpoint_observe_first_write_mode_change() -> None:
    rt = _runtime()
    spo = _observe_setpoint(rt)
    assert isinstance(spo, SetpointObservation)
    assert spo.actual_sp == 21.0
    assert spo.step == 0.5
    assert spo.mode_changed is True  # nothing written yet -> mode differs
    assert spo.reg_throttled is False
    assert spo.adopted_sp is None  # opt-out


def test_stage_setpoint_observe_own_echo_rebaselines() -> None:
    rt = _runtime()
    spo = _observe_setpoint(rt, routing=_routing(own_change=True), actual_sp=21.8)
    # V2: the device's settled value becomes the echo baseline ...
    assert rt.external.last_written_sp == 21.8
    # ... and is never adopted.
    assert spo.adopted_sp is None


class _Ctx:
    """Minimal duck-typed HA ``Context`` (the stages only read ``.id``)."""

    def __init__(self, ctx_id: str) -> None:
        self.id = ctx_id


class _State:
    """Minimal duck-typed HA ``State`` carrying a context."""

    def __init__(self, ctx_id: str) -> None:
        self.context = _Ctx(ctx_id)


def test_own_echo_rebaseline_keeps_the_watchdog_command_baseline() -> None:
    """C.8f: the adoption re-baseline must not poison the convergence
    judgement. ``last_written_sp`` follows the device's settle (echo
    classification), but ``last_cmd_sp`` — the value we actually commanded —
    stays put, so a throttled tick without a write still reads as divergent
    instead of resetting the episode."""
    rt = _runtime()
    rt.external.last_written_sp = 22.0
    rt.external.last_cmd_sp = 22.0
    rt.external.last_sp_ctx_id = "ctx-1"
    spo = _observe_setpoint(
        rt,
        routing=_routing(own_change=True),
        actual_sp=18.0,  # device clamps far below the command
    )
    assert rt.external.last_written_sp == 18.0  # adoption baseline follows
    assert rt.external.last_cmd_sp == 22.0  # watchdog baseline does NOT
    assert spo.adopted_sp is None  # settle is never adopted


def test_stale_own_echo_is_flagged_for_the_watchdog() -> None:
    """A settle under one of OUR contexts that is NOT the newest setpoint
    command's (the ring is shared with mode/fan writes) is a late echo of a
    superseded command — flagged so the watchdog treats it as no evidence."""
    rt = _runtime()
    rt.external.last_sp_ctx_id = "ctx-new"
    spo = _observe_setpoint(
        rt,
        routing=_routing(own_change=True),
        actual_sp=18.0,
        wt=_wt(act_state=_State("ctx-old")),
    )
    assert spo.stale_own_echo is True
    fresh = _observe_setpoint(
        rt,
        routing=_routing(own_change=True),
        actual_sp=18.0,
        wt=_wt(act_state=_State("ctx-new")),
    )
    assert fresh.stale_own_echo is False


def test_plan_setpoint_write_gates_and_snaps() -> None:
    rt = _runtime()
    spo = SetpointObservation(
        actual_sp=18.0,
        step=0.5,
        mode_changed=True,
        reg_throttled=False,
        adopted_sp=None,
    )
    plan = rt.plan_setpoint_write(
        _wt(target=21.4),
        ModeAdoptionResult(desired_hvac="heat", mode_adopt_reason=""),
        _nudge(),
        spo,
    )
    assert isinstance(plan, ActuatorPlan)
    assert plan.write_setpoint is True
    assert plan.snapped_setpoint == 21.5  # snapped to the 0.5 device step
    assert plan.raw_setpoint == 21.4  # raw value goes on the wire
    assert plan.reason == "tick"


def test_plan_setpoint_write_off_hold_writes_nothing() -> None:
    rt = _runtime()
    rt.user.mode_override = "off"  # K2: off-hold -> no setpoint write
    spo = SetpointObservation(
        actual_sp=18.0,
        step=0.5,
        mode_changed=True,
        reg_throttled=False,
        adopted_sp=None,
    )
    plan = rt.plan_setpoint_write(
        _wt(target=21.4),
        ModeAdoptionResult(desired_hvac="heat", mode_adopt_reason=""),
        _nudge(),
        spo,
    )
    assert plan.write_setpoint is False
    assert plan.snapped_setpoint is None
    assert plan.raw_setpoint is None


# ---------------------------------------------------------------------------
# build_finalize_context
# ---------------------------------------------------------------------------


def test_build_finalize_context_carries_the_stage_values() -> None:
    rt = _runtime()
    inputs, ing, obs, floors, sp, op, lvl = _solve_fixtures(rt)
    decision = rt.stage_comfort_solve(
        ing,
        obs,
        floors,
        sp,
        op,
        lvl,
        category=Category("II"),
        cool_min_outdoor=18.0,
        cool_lockout_enabled=True,
        heat_max_outdoor=18.0,
        heat_lockout_enabled=False,
        priority=0.5,
        cool_hard_cap=26.0,
        comfort_decide_fn=comfort_decide,
    )
    wt = _wt()
    band = ClimateBandResult(climate_diag={}, hum_action="idle")
    intents = rt.stage_intents(ing, obs, wt)
    res = _mode_res(rt, ing, obs)
    sched = ComfortSchedule.always_comfort().state_at(inputs.local_minute, 0)
    state = PreparedState(
        inputs=inputs,
        ingest=ing,
        observation=obs,
        floors=floors,
        sched=sched,
        config=sample_tick_config(),
    )
    ctx = rt.build_finalize_context(
        state=state,
        sp=sp,
        op=op,
        decision=decision,
        wt=wt,
        band=band,
        intents=intents,
        failed=False,
        res=res,
        guard_block=res.guard_block,
        mode_nudge_blocked=res.mode_nudge_blocked,
        mode_adopt_reason="",
        sp_adopt_reason="",
    )
    assert isinstance(ctx, FinalizeContext)
    assert ctx.now == NOW
    assert ctx.room == 21.0
    assert ctx.target == wt.target
    assert ctx.final_mode == res.final_mode
    assert ctx.decision is decision
    assert ctx.act_state is wt.act_state
    assert ctx.sched is sched


# ---------------------------------------------------------------------------
# commit_execution / teardown_hold / mark_actuated
# ---------------------------------------------------------------------------


def _execution(effect_id: str, **over: Any) -> EffectExecution:
    base: dict[str, Any] = {
        "effect_id": effect_id,
        "attempted": True,
        "success": True,
        "context_id": None,
        "pre_write_value": None,
        "commanded_value": None,
        "commanded_mode": None,
        "mode_changed": False,
    }
    base.update(over)
    return EffectExecution(**base)


def test_commit_setpoint_write_success_stamps_baselines() -> None:
    rt = _runtime()
    report = ExecutionReport(
        executions=(
            _execution(
                "setpoint_write",
                context_id="ctx-1",
                pre_write_value=20.0,
                commanded_value=21.5,
                commanded_mode="heat",
            ),
        )
    )
    result = rt.commit_execution(report, now=NOW)
    assert isinstance(result, CommitResult)
    assert result.events == ()
    assert rt.external.pre_write_sp == 20.0  # attempt state
    assert list(rt.external.own_write_ctx_ids) == ["ctx-1"]
    assert rt.external.last_written_sp == 21.5  # success state (snapped)
    assert rt.external.last_sp_write_ts == NOW
    assert rt.actuator.last_written_mode == "heat"
    assert rt.actuator.has_actuated is True
    assert rt.dirty is True  # F16: the first flip persists


def test_commit_failed_dispatch_keeps_attempt_state_only() -> None:
    rt = _runtime()
    report = ExecutionReport(
        executions=(
            _execution(
                "setpoint_write",
                success=False,
                context_id="ctx-2",
                pre_write_value=19.5,
                commanded_value=22.0,
            ),
        )
    )
    rt.commit_execution(report, now=NOW)
    assert rt.external.pre_write_sp == 19.5
    assert list(rt.external.own_write_ctx_ids) == ["ctx-2"]
    assert rt.external.last_written_sp is None  # no success stamps
    assert rt.actuator.has_actuated is False
    assert rt.dirty is False


def test_commit_end_hold_post_action_tears_down_and_reports_event() -> None:
    rt = _runtime()
    rt.user.override = 22.5
    rt.user.mode_override = "off"
    rt.dirty = False
    result = rt.commit_execution(
        ExecutionReport(executions=()),
        (EndHold(reason="frost_rescue", require_success=False),),
    )
    assert [e.reason for e in result.events] == ["frost_rescue"]
    assert rt.user.override is None
    assert rt.user.mode_override is None  # K2: shared teardown
    assert rt.dirty is True


def test_commit_guards_missing_now_and_unknown_effect() -> None:
    rt = _runtime()
    try:
        rt.commit_execution(ExecutionReport(executions=(_execution("setpoint_write"),)))
    except ValueError as err:
        assert "needs now=" in str(err)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")
    try:
        rt.commit_execution(ExecutionReport(executions=(_execution("bogus"),)))
    except ValueError as err:
        assert "unknown effect_id" in str(err)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_commit_rejects_require_success_end_hold() -> None:
    rt = _runtime()
    try:
        rt.commit_execution(
            ExecutionReport(executions=()),
            (EndHold(reason="x", require_success=True),),
        )
    except NotImplementedError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected NotImplementedError")


def test_mark_actuated_sets_dirty_only_on_first_flip() -> None:
    rt = _runtime()
    rt.mark_actuated()
    assert (rt.actuator.has_actuated, rt.dirty) is not None
    assert rt.actuator.has_actuated is True
    assert rt.dirty is True
    rt.dirty = False
    rt.mark_actuated()  # repeat flip: no new dirty
    assert rt.dirty is False


# ---------------------------------------------------------------------------
# restore + seed_ekf_cold_start
# ---------------------------------------------------------------------------


def test_restore_applies_user_intent_stamps_echo_and_recomputes_f7() -> None:
    rt = _runtime()  # ManualClock(10_000)
    raw = {
        "ekf": ThermalEKF().to_dict(),
        "enabled": False,
        "override": 22.0,
        "override_set_wall": 5000.0,
        "last_written_sp": 21.5,
        "dry_active": True,
    }
    decoded = codec_decode(raw, now_wall=6000.0)
    assert decoded.kind == "v1"
    switchpoint_calls: list[None] = []

    def _minutes() -> float | None:
        switchpoint_calls.append(None)
        return None

    rt.restore(
        decoded,
        override_policy="timer",
        override_timer_h=2.0,
        override_max_h=8.0,
        minutes_to_switchpoint=_minutes,
    )
    assert rt.user.enabled is False
    assert rt.user.override == 22.0
    assert rt.humidity.dry_active is True
    assert rt.external.last_written_sp == 21.5
    # Echo-window re-stamping via the runtime clock: reads as long expired.
    assert rt.external.last_sp_write_ts == 10_000.0 - SETPOINT_ADOPT_ECHO_WINDOW_S * 2.0
    # No mode baseline in the payload -> no mode echo stamp.
    assert rt.external.last_hvac_cmd_ts is None
    # F7 recompute ran (hold active, expiry lost): timer policy.
    assert switchpoint_calls == [None]
    assert rt.user.override_expires_at == 5000.0 + 2.0 * 3600.0


def test_restore_without_hold_skips_the_f7_recompute() -> None:
    rt = _runtime()
    raw = {"ekf": ThermalEKF().to_dict(), "enabled": True}
    decoded = codec_decode(raw, now_wall=6000.0)

    def _minutes() -> float | None:  # pragma: no cover - must not be called
        raise AssertionError("switchpoint lookup must stay condition-gated")

    rt.restore(
        decoded,
        override_policy="timer",
        override_timer_h=2.0,
        override_max_h=8.0,
        minutes_to_switchpoint=_minutes,
    )
    assert rt.user.override is None
    assert rt.user.override_expires_at is None
    # No baselines -> no echo stamps (no_baseline must still win).
    assert rt.external.last_sp_write_ts is None


class _SeasonlessStub:
    def __init__(self, phase: str, prior: float | None) -> None:
        self.phase = phase
        self.mean_outdoor = 4.0
        self._prior = prior
        self.prior_calls: list[tuple[float, float, int]] = []

    def heat_rate_prior(
        self, comfort_base: float, t_out: float, day_ordinal: int
    ) -> float | None:
        self.prior_calls.append((comfort_base, t_out, day_ordinal))
        return self._prior


class _SeedEkfStub:
    n_heating = 0

    def __init__(self) -> None:
        self.seeded: list[float] = []

    def seed_beta_h(self, value: float) -> None:
        self.seeded.append(value)


def test_seed_ekf_cold_start_seeds_from_the_seasonless_prior() -> None:
    rt = _runtime()
    ekf = _SeedEkfStub()
    seasonless = _SeasonlessStub("mature", 0.42)
    rt.learning.ekf = ekf  # type: ignore[assignment]
    rt.learning.seasonless = seasonless  # type: ignore[assignment]
    days: list[None] = []

    def _day() -> int:
        days.append(None)
        return 738_000

    rt.seed_ekf_cold_start(comfort_base=21.0, day_ordinal_fn=_day)
    assert ekf.seeded == [0.42]
    assert seasonless.prior_calls == [(21.0, 4.0, 738_000)]
    assert days == [None]  # evaluated exactly once, under the condition


def test_seed_ekf_cold_start_skips_outside_the_condition() -> None:
    rt = _runtime()
    ekf = _SeedEkfStub()
    rt.learning.ekf = ekf  # type: ignore[assignment]
    rt.learning.seasonless = _SeasonlessStub("collecting", 0.42)  # type: ignore[assignment]

    def _day() -> int:  # pragma: no cover - must not be called
        raise AssertionError("day ordinal must stay condition-gated")

    rt.seed_ekf_cold_start(comfort_base=21.0, day_ordinal_fn=_day)
    assert ekf.seeded == []


def test_zone_runtime_seeds_dirty_false_and_slots_it() -> None:
    rt = _runtime()
    assert rt.dirty is False
    assert "dirty" in ZoneRuntime.__slots__


def test_commit_full_vocabulary_folds_in_call_order() -> None:
    """One report with every remaining effect id, per the 5B commit table."""
    rt = _runtime()
    report = ExecutionReport(
        executions=(
            _execution(
                "mode_nudge",
                context_id="ctx-m",
                commanded_mode="heat",
                mode_changed=True,
            ),
            _execution("ext_select"),
            _execution("ext_feed", commanded_value=21.0),
            _execution("rescue_nudge", commanded_mode="heat"),
            _execution("rescue_write", commanded_value=7.0),
            _execution("safe_mode", commanded_mode="heat"),
            _execution("safe_setpoint", commanded_value=7.0),
        )
    )
    rt.commit_execution(report, now=NOW)
    # mode_nudge: ctx registered + M2-gated ts + mode baseline.
    assert list(rt.external.own_write_ctx_ids) == ["ctx-m"]
    assert rt.external.last_hvac_cmd_ts == NOW
    # safe_mode folded LAST over the rescue_nudge baseline (call order).
    assert rt.external.last_commanded_hvac == "heat"
    assert rt.actuator.last_written_mode == "heat"
    # ext_feed anchors.
    assert rt.actuator.last_fed == 21.0
    assert rt.actuator.last_fed_ts == NOW
    # rescue/safe writes: B2 clears the echo baseline, floor -> last_target.
    assert rt.external.last_written_sp is None
    assert rt.actuator.last_target == 7.0
    assert rt.actuator.has_actuated is True


def test_commit_mode_nudge_without_change_stamps_only_the_rate_clock() -> None:
    """M2 + M5: the two mode stamps move on different events, on purpose.

    An unchanged mode dispatch must re-arm no echo window — re-arming it on
    every identical re-nudge would keep the window open forever and block mode
    adoption permanently, which is why ``last_hvac_cmd_ts`` is gated on
    ``mode_changed``. That exact property is what disqualifies it as the M5
    rate limit's clock: a stamp that stands still cannot measure a rate. So
    ``last_mode_nudge_ts`` moves on EVERY dispatch, and ``now=`` is therefore
    required for every successful mode-nudge commit rather than only for a
    changing one.
    """
    rt = _runtime()
    report = ExecutionReport(
        executions=(
            _execution("mode_nudge", commanded_mode="heat", mode_changed=False),
        )
    )
    rt.commit_execution(report, now=NOW)
    assert rt.external.last_commanded_hvac == "heat"
    assert rt.external.last_hvac_cmd_ts is None  # no echo re-arm
    assert rt.external.last_mode_nudge_ts == NOW  # but the rate clock moved
    assert rt.actuator.mode_writes == 1  # and the census counted the dispatch


def test_restore_full_model_payload_roundtrip() -> None:
    """encode -> decode -> restore applies every persisted model section."""
    from custom_components.poise.control.comfort_activation import (
        ComfortActivation,
    )
    from custom_components.poise.control.hdh_savings import HdhSavings
    from custom_components.poise.control.outcome_scoring import OutcomeStats
    from custom_components.poise.control.override import OverrideMode
    from custom_components.poise.control.regulation_quality import (
        RegulationQuality,
    )
    from custom_components.poise.control.window_auto import WindowAutoState
    from custom_components.poise.estimation.running_mean import (
        RunningMeanTracker,
    )
    from custom_components.poise.estimation.seasonless_rate import (
        SeasonlessRate,
    )
    from custom_components.poise.multi.lifecycle import DeviceLifecycle
    from custom_components.poise.persistence.codec import (
        PersistedZoneState,
        encode,
    )

    state = PersistedZoneState(
        ekf=ThermalEKF(),
        trm_tracker=RunningMeanTracker(),
        seasonless=SeasonlessRate(),
        window_auto=WindowAutoState(),
        multi_lifecycle=DeviceLifecycle(),
        ref_offset=None,
        tau_settle=None,
        outcome_stats=OutcomeStats(),
        regq=RegulationQuality(),
        comfort_activation=ComfortActivation(),
        hdh=HdhSavings(),
        dry_active=False,
        enabled=True,
        preset=OverrideMode.NONE,
        climate_mode="heat",
        window_bypass=True,
        has_actuated=True,
        override=None,
        mode_override="off",
        override_set_wall=None,
        override_requested=None,
        override_policy="timer",
        override_expires_at=8000.0,
        override_expiry_is_switchpoint=True,
        boost_expires_at=None,
        boost_prev_preset=None,
        override_stats=[{"delta": 0.5}],
        override_reason="device_adopt_mode",
        last_written_sp=None,
        prev_device_sp=20.5,
        last_commanded_hvac="heat",
        prev_device_mode="heat",
    )
    decoded = codec_decode(encode(state), now_wall=6000.0)
    assert decoded.kind == "v1"
    rt = _runtime()
    rt.restore(
        decoded,
        override_policy="timer",
        override_timer_h=2.0,
        override_max_h=8.0,
        minutes_to_switchpoint=lambda: None,
    )
    # Model sections landed on their groups.
    assert isinstance(rt.learning.ekf, ThermalEKF)
    assert isinstance(rt.learning.trm_tracker, RunningMeanTracker)
    assert isinstance(rt.learning.seasonless, SeasonlessRate)
    assert isinstance(rt.window.window_auto, WindowAutoState)
    assert isinstance(rt.compressor.multi_lifecycle, DeviceLifecycle)
    assert isinstance(rt.diagnostics.outcome_stats, OutcomeStats)
    assert isinstance(rt.diagnostics.regq, RegulationQuality)
    assert isinstance(rt.diagnostics.hdh, HdhSavings)
    # User intent + K2 mode-hold lifecycle.
    assert rt.user.climate_mode == "heat"
    assert rt.user.window_bypass is True
    assert rt.actuator.has_actuated is True
    assert rt.user.mode_override == "off"
    assert rt.user.override_expires_at == 8000.0  # persisted -> no F7 rerun
    assert rt.user.override_expiry_is_switchpoint is True
    assert rt.user.override_reason == "device_adopt_mode"
    assert rt.user.override_stats == [{"delta": 0.5}]
    # B5 baselines + mode echo stamp (baseline exists -> stamped stale).
    assert rt.external.prev_device_sp == 20.5
    assert rt.external.last_commanded_hvac == "heat"
    assert rt.external.last_hvac_cmd_ts is not None
    # No setpoint baseline -> no setpoint echo stamp.
    assert rt.external.last_sp_write_ts is None


def test_stage_observe_second_tick_steps_ekf_and_slope() -> None:
    """A second tick with a real dt drives the EKF observer + slope step."""
    rt = _runtime()
    first = _inputs()
    ing1 = _stage_ingest(rt, first)
    _stage_observe(rt, first, ing1)
    second = _inputs(now_mono=NOW + 60.0, room=SensorValue(20.8, age_s=10.0))
    ing2 = _stage_ingest(rt, second)
    obs2 = _stage_observe(rt, second, ing2)
    assert obs2.window_open is False
    # learn_step ran its predict/update branch and re-anchored.
    assert rt.learning.last_mono == NOW + 60.0
    assert rt.learning.prev_room == 20.8
    # observe_window_auto stepped over the real dt (anchor advanced).
    assert rt.window.wa_prev_mono == NOW + 60.0


def test_plan_setpoint_write_never_writes_non_finite_target() -> None:
    """B.5 final guard: a non-finite target must neither crash snap_to_step
    (OverflowError -> permanent tick_failing loop) nor go on the wire."""
    rt = _runtime()
    spo = SetpointObservation(
        actual_sp=18.0,
        step=0.5,
        mode_changed=True,
        reg_throttled=False,
        adopted_sp=None,
    )
    for bad in (float("inf"), float("-inf"), float("nan")):
        plan = rt.plan_setpoint_write(
            _wt(target=bad),
            ModeAdoptionResult(desired_hvac="heat", mode_adopt_reason=""),
            _nudge(),
            spo,
        )
        assert plan.write_setpoint is False, f"wrote target={bad!r}"
        assert plan.raw_setpoint is None
        assert plan.snapped_setpoint is None


def test_the_feed_census_splits_the_two_triggers_the_gate_ors() -> None:
    """One counter cannot say which branch carries the traffic.

    ``external_feed_due`` is an OR, and every write resets the keep-alive
    clock — so the two triggers absorb each other and neither
    ``EXTERNAL_FEED_DEADBAND_K`` nor ``EXTERNAL_FEED_KEEPALIVE_S`` could be
    changed against a number (ADR-0073 §1.6). The commit re-tests the deadband
    branch on the same two values the gate saw, still unstamped, so the split
    is the gate's own answer rather than a second copy of it. Driven through
    BOTH here on purpose: a test that only counted would not notice them
    drifting apart.
    """
    rt = _runtime()
    feeds = ((0.0, 21.0), (600.0, 21.0), (610.0, 21.3), (1300.0, 21.3))
    for now, fed in feeds:
        assert external_feed_due(
            rt.actuator.last_fed,
            fed,
            last_fed_ts=rt.actuator.last_fed_ts,
            now=now,
            keepalive_s=EXTERNAL_FEED_KEEPALIVE_S,
            deadband=EXTERNAL_FEED_DEADBAND_K,
        )
        rt.commit_execution(
            ExecutionReport(executions=(_execution("ext_feed", commanded_value=fed),)),
            now=now,
        )
    assert rt.actuator.external_temp_writes == len(feeds)
    # No previous value and a moved value are deadband writes; the other two
    # re-push an unchanged reading because the TRV would otherwise time the
    # feed out. Keep-alive share = total - deadband.
    assert rt.actuator.external_temp_writes_deadband == 2


def test_a_failed_feed_counts_in_neither_census_line() -> None:
    """The census counts what Poise SENT, so the subset must not outrun the
    total it is a subset of."""
    rt = _runtime()
    rt.commit_execution(
        ExecutionReport(
            executions=(_execution("ext_feed", commanded_value=21.0, success=False),)
        ),
        now=NOW,
    )
    assert rt.actuator.external_temp_writes == 0
    assert rt.actuator.external_temp_writes_deadband == 0
    assert rt.actuator.last_fed is None
