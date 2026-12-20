"""Home Assistant coordinator — wires the pure pipeline to HA (ADR-0006/0013/0023).

Each tick reads the zone's entities, builds the capability-aware dual-setpoint
comfort decision (ADR-0023), applies the comfort schedule / night setback and
optimal-start preheat (ADR-0025), and writes exactly one capability-correct
command to the actuator (single writer). The EKF (ADR-0002/0024) learns in the
background and is persisted per room (ADR-0007). Live safety: window-open pause
and heating-failure notification (ADR-0012).

The tick program itself lives in ``ha/tick_orchestrator.py``; this module
keeps the HA coupling (config parsing, store, repair issues, bus events) and
the instance-dispatched facades the tests patch.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .clock import MonotonicClock
from .comfort.vent_episode import episode_to_dict
from .const import (
    CONF_CLIMATE_MODE,
    CONF_ENTRY_TYPE,
    DEFAULT_OVERRIDE_POLICY,
    DEVICE_MAX_C,
    DOMAIN,
    EKF_SAVE_EVERY_TICKS,
    ENTRY_TYPE_SYSTEM,
    FROST_FLOOR_C,
    TICK_INTERVAL_S,
)
from .control import override_runtime
from .control.feedback import CloSuggestion
from .control.mpc import MpcParams
from .control.override import (
    OverrideConfig,
    OverrideMode,
)
from .control.suggestion import OverrideSuggestion
from .control.tick_budget import TickBudget
from .control.window_auto import (
    WindowAutoConfig,
)
from .diagnostics.collector import DiagnosticsCollector
from .ha import actuator_lifecycle
from .ha.actuator_executor import ActuatorExecutor
from .ha.actuator_lifecycle import CalibrationRestoreResult
from .ha.forecast_provider import ForecastProvider
from .ha.health_reporter import HealthReporter
from .ha.input_reader import InputReader
from .ha.phase_actuate import ActuatePhase
from .ha.phase_prepare import PreparePhase
from .ha.phase_report import ReportPhase
from .ha.phase_shadow import ShadowPhase
from .ha.tick_orchestrator import TickOrchestrator
from .ha.tick_ports import CoordinatorSnapshotSource, CoordinatorTickPorts
from .ha.tick_snapshot import TickConfigSnapshot, ZoneBindings
from .persistence import codec as _codec
from .persistence.migrations import migrate_v0_bare_ekf
from .runtime.config import (
    HoldTuning,
    HotApplyConfig,
    MissingStructuralFieldError,
    ZoneConfig,
)
from .runtime.input_registry import build_input_registry, immediate_entities
from .runtime.issue_ledger import IssueLedger
from .runtime.tick_result import (
    CommitResult,
    ExecutionReport,
    OverrideEnded,
    PostExecutionAction,
)
from .runtime.zone_runtime import ZoneRuntime
from .storage import PoiseStore

_LOGGER = logging.getLogger(__name__)


def _utcnow_ts() -> float:
    """Wall-clock epoch for the override-lifecycle commands.

    Injected into ``control.override_runtime`` as ``now_utc_fn`` so the pure
    lifecycle functions read ``dt_util.utcnow()`` only on the paths that
    consult the clock (never, e.g., on a hold clear).
    """
    return float(dt_util.utcnow().timestamp())


def _local_schedule_time_now() -> tuple[int, int]:
    """Atomic out-of-tick schedule clock: ``(weekday, minute-of-day)`` from
    ONE ``dt_util.now()`` read, evaluated at call time.

    Feeds the switchpoint lookup and the ADR-0059 §5 stat's schedule phase
    (P2.2). Two separate reads -- weekday, then minute -- could straddle a
    midnight rollover mid-call and pair Sunday 23:59's weekday with Monday's
    minute (or vice versa); reading both from the same ``local_now`` instant
    keeps the pair internally consistent, mirroring the in-tick
    ``TickInputs.local_weekday``/``local_minute`` snapshot pairing."""
    _lnow = dt_util.now()
    return (_lnow.weekday(), int(_lnow.hour * 60 + _lnow.minute))


class _ReaderClock:
    """Live view of the coordinator's injectable clock.

    The ``InputReader`` is constructed once in ``__init__``, but integration
    tests swap ``coord.runtime.clock`` for a fake after setup — so the reader
    gets this forwarder instead of a snapshot of the reference, and the
    snapshot instants follow the live clock exactly like every direct clock
    read.
    """

    __slots__ = ("_coordinator",)

    def __init__(self, coordinator: PoiseCoordinator) -> None:
        self._coordinator = coordinator

    def monotonic(self) -> float:
        return self._coordinator.runtime.clock.monotonic()


class PoiseCoordinator(DataUpdateCoordinator[dict[str, Any]]):  # type: ignore[misc]
    """One coordinator per room; capability-aware dual-setpoint each tick."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, *, trace_slug: str | None = None
    ) -> None:
        # ADR-0022: setup passes the salted slug (async helper, so the caller
        # computes it); the raw-entry-id fallback keeps direct test builds.
        self._trace_slug_override = trace_slug
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=TICK_INTERVAL_S),
            # Available snapshots carry a per-tick monotonic heartbeat
            # ("mono_ts", ADR-0038 hub staleness), but the degraded payload is
            # the pristine ``{"available": False}`` contract — identical tick
            # to tick. always_update=True keeps listeners notified during a
            # sustained outage too. (Refresh storms from input churn are cut
            # by the _on_change filter.)
            always_update=True,
        )
        # One ZoneRuntime owns the long-lived domain-state groups
        # (runtime/state.py) plus the injectable clock; the moved fields are
        # reached through the read-only container properties below
        # (``coord.runtime.<group>.<field>``). ``climate_mode`` is Store-owned
        # user intent, deliberately OUTSIDE the shared parser: the
        # options/data value only seeds the very first start, async_bootstrap
        # restores the live selection, and async_apply_options never
        # re-applies the stale options form — so it is injected here instead
        # of taking the dataclass default.
        self._zone_runtime = ZoneRuntime(
            MonotonicClock(),
            climate_mode={**entry.data, **entry.options}.get(CONF_CLIMATE_MODE, "auto"),
        )
        # ADR-0041 window-auto config (config-owned, stays an adapter
        # attribute); ``WindowRuntime.wa_open_threshold`` defaults to this
        # config's ``open_threshold``.
        self._window_auto_cfg = WindowAutoConfig()
        # The dirty flag (override/enabled/mode changed -> persist next save)
        # is owned by ``ZoneRuntime.dirty``: the pure bodies
        # (commit/teardown/mark_actuated/observe) mutate it, so the runtime
        # seeds it False and ``_maybe_save`` reads ``runtime.dirty``.
        self._store = PoiseStore(hass, entry.entry_id)
        self._save_counter = 0
        # Silver log-when-unavailable: log the loss/recovery of the room sensor
        # exactly once each, not every 60 s tick.
        self._unavailable_logged = False
        self._entry_id = entry.entry_id
        self._data_snapshot: dict[str, Any] = dict(entry.data)  # reconfigure guard
        self._save_failures = 0  # consecutive store-save failures
        self._tick_failures = 0  # consecutive _run_once failures
        # The repair issues this entry owns. A real object, not a bare set:
        # ``async_bootstrap`` re-adopts its content IN PLACE, so the health
        # reporter keeps working without a coordinator backreference (S.3).
        self._issues = IssueLedger()
        self._lock = asyncio.Lock()
        self._override_policy: str = DEFAULT_OVERRIDE_POLICY
        self._climate_entity_id: str | None = None  # for the ended-event payload
        self._override_cfg = OverrideConfig()
        # One parser (runtime/config.py) feeds __init__ and
        # async_apply_options: a single merged read, options over data, also
        # for structural keys; this adapter only assigns the parsed values
        # onto its attributes. HoldTuning parses first, mirroring the read
        # order (override options before the structural require reads).
        hold = HoldTuning.from_entry(entry)  # ADR-0059 §1/§2 hold/Boost tuning
        try:
            cfg = ZoneConfig.from_entry(entry)
        except MissingStructuralFieldError as err:
            # A corrupt entry missing a structural field must fail setup
            # cleanly (ConfigEntryError -> SETUP_ERROR + repair flow), not
            # raise an uncaught KeyError; the pure parser signals it and only
            # this adapter knows the entry id for the message.
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="missing_required_setting",
                translation_placeholders={
                    "title": entry.title or entry.entry_id,
                    "key": err.key,
                },
            ) from err
        structure = cfg.structure
        self.zone_name: str = structure.zone_name
        self._tick_budget = TickBudget()  # ADR-0020 per-tick compute-time budget
        self._temp: str = structure.temperature_sensor
        self._actuator: str = structure.actuator
        self._trm: str | None = structure.trm
        self._outdoor: str | None = structure.outdoor
        self._humidity: str | None = structure.humidity
        # ADR-0066 B.3: outdoor-RH ladder stage 1 (dedicated sensor).
        self._outdoor_humidity: str | None = structure.outdoor_humidity
        self._mrt: str | None = structure.mrt
        # window: multiple=True, structural (data) -> re-read only on reload.
        self._windows: list[str] = list(structure.windows)
        # ADR-0052: ``_mpc_params`` is per-tick derived tuning state (defaults
        # until the first tick derives it from the live actuator; an options
        # hot-apply never resets it) — config-shaped, so it stays an adapter
        # attribute; the sibling ``_dynamics`` profile lives in
        # ``CompressorRuntime``.
        self._mpc_params = MpcParams()
        self._weather: str | None = structure.weather
        self._irradiance: str | None = structure.irradiance
        self._trv_ext_temp: str | None = structure.trv_ext_temp
        # State-change subscription over the registry's IMMEDIATE set. Held as
        # an unsub handle (not only via ``entry.async_on_unload``) because the
        # hot-applied presence lists can change the watched set at runtime —
        # see ``attach_listeners``/``_subscribe_inputs``.
        self._unsub_listeners: Callable[[], None] | None = None
        self._watched: tuple[str, ...] = ()
        # The single READING HA adapter: owns every ``states.get`` primitive
        # plus the device-guard discovery state. Constructed BEFORE the
        # hot-tuning apply so the apply can sync the options-owned presence
        # lists into the reader unconditionally, and handed a live clock
        # forwarder so a test-swapped ``coord.runtime.clock`` governs the
        # snapshot instants too.
        self._input_reader = InputReader(hass, structure, _ReaderClock(self))
        # The single WRITING HA adapter: owns the four bare call primitives
        # (exact payloads, blocking=False, context passthrough) and the run_*
        # sequence methods with the per-effect try boundaries. This module's
        # ``_LOGGER`` is injected so every boundary record keeps the channel
        # ``custom_components.poise.coordinator`` (the logger channel is
        # behaviour).
        self._actuator_executor = ActuatorExecutor(hass, logger=_LOGGER)
        # Forecast fetch + TTL cache; the cache state lives in the provider.
        # Same live clock forwarder as the reader, so a test-swapped
        # ``coord.runtime.clock`` keeps governing the TTL/backoff instants.
        # This module's
        # ``_LOGGER`` is passed in so the failure-path debug record keeps the
        # logger name ``custom_components.poise.coordinator`` (channel
        # identity for per-module logger configs).
        self._forecast_provider = ForecastProvider(hass, _ReaderClock(self), _LOGGER)
        # The ONE broad boundary for the pure outcome/savings diagnostics.
        # This module's ``_LOGGER`` is injected so the swallow record keeps
        # the channel ``custom_components.poise.coordinator``, with identical
        # text/level/exc_info.
        self._diag_collector = DiagnosticsCollector(_LOGGER)
        # The repair-issue surface (``ha/health_reporter.py``): the
        # transition-only ``issue`` primitive, the ``emit`` checkpoint the tick
        # flow drives, the heating-failure notify and the setup-time ext-temp
        # validation. It owns nothing of the coordinator any more (S.3): the
        # ledger it shares, the identity it stamps into issue ids and the
        # actuator it may hand back to internal are handed over here, and the
        # one field that mutates within a run (``_trv_ext_temp``) travels per
        # call. This module's ``_LOGGER`` is injected so the two debug records
        # keep the channel ``custom_components.poise.coordinator``.
        self._health = HealthReporter(
            hass=hass,
            logger=_LOGGER,
            input_reader=self._input_reader,
            issues=self._issues,
            entry_id=self._entry_id,
            zone_name=self.zone_name,
            actuator=self._actuator,
        )
        # Every hot-applyable field flows through the ONE shared apply method,
        # so the init and options paths can never drift. The already parsed
        # pieces are bundled without a re-parse: __init__ keeps its
        # require-before-tuning throw order, while async_apply_options parses
        # HotApplyConfig directly (no structural reads).
        self._apply_hot_tuning(HotApplyConfig.from_zone_config(cfg, hold))
        # THE COMPOSITION ROOT of the per-tick program (plan O.5). The tick
        # runs in five objects: the sequencer in ``ha/tick_orchestrator.py``
        # (order, seams, checkpoints, trace ownership) and the four phase
        # classes that hold the stage bodies, cut along the AWAIT TOPOLOGY —
        # ``PreparePhase``/``ShadowPhase``/``ReportPhase`` are await-free,
        # ``ActuatePhase`` carries every executor await and every commit.
        # Built LAST, so every collaborator handed over already exists.
        #
        # CAPABILITY NARROWING: THIS is the only place allowed to create and
        # wire the ``ActuatorExecutor``, and it hands it to ``ActuatePhase``
        # alone — no other tick object can even reach the writer. Likewise the
        # forecast provider goes only to ``PreparePhase`` (for its ``.forecast``
        # cache READ; the forecast AWAIT keeps running through
        # ``_forecast_outdoor`` behind the ``forecast_outdoor`` port) and the
        # diagnostics collector only to ``ReportPhase``.
        #
        # ONE port adapter serves all five, each typed against just its own
        # view: it re-resolves every capability on this instance at call time,
        # so no checkpoint is ever frozen as a bound method — exactly as the
        # pre-move ``self._maybe_save()`` / ``self._emit_health_updates()``
        # behaved. Plan O.4: the fault-injection patch surface is not routed
        # through THIS module either — each of those nine functions is called
        # through its OWNING module, which is where the tests patch.
        tick_ports = CoordinatorTickPorts(self)
        self._tick = TickOrchestrator(
            tick_ports,
            source=CoordinatorSnapshotSource(self),
            hass=hass,
            logger=_LOGGER,
            runtime=self._zone_runtime,
            input_reader=self._input_reader,
            prepare=PreparePhase(
                runtime=self._zone_runtime,
                reader=self._input_reader,
                forecast=self._forecast_provider,
                hass=hass,
                ports=tick_ports,
                logger=_LOGGER,
            ),
            actuate=ActuatePhase(
                runtime=self._zone_runtime,
                reader=self._input_reader,
                executor=self._actuator_executor,
                ports=tick_ports,
                logger=_LOGGER,
            ),
            shadow=ShadowPhase(
                runtime=self._zone_runtime,
                reader=self._input_reader,
                ports=tick_ports,
                logger=_LOGGER,
            ),
            report=ReportPhase(
                runtime=self._zone_runtime,
                reader=self._input_reader,
                diag=self._diag_collector,
                ports=tick_ports,
                logger=_LOGGER,
            ),
            trace_slug=self._trace_slug_override or entry.entry_id,
        )

    # Public read-only accessors onto the injected runtime containers. Tests
    # reach the migrated domain-state fields through these
    # (``coord.runtime.<group>.<field>``, ``coord.forecast_provider.<field>``,
    # ``coord.input_reader.<field>``). No setter is needed: the ZoneRuntime
    # groups are plain mutable dataclasses, so callers mutate the leaf field
    # and never rebind the container itself.

    @property
    def runtime(self) -> ZoneRuntime:
        return self._zone_runtime

    @property
    def forecast_provider(self) -> ForecastProvider:
        return self._forecast_provider

    @property
    def input_reader(self) -> InputReader:
        return self._input_reader

    @property
    def enabled(self) -> bool:
        return self._zone_runtime.user.enabled

    def set_enabled(self, value: bool) -> None:
        result = override_runtime.set_enabled(self._zone_runtime.user, value)
        if result.dirty:
            self._zone_runtime.dirty = True

    def set_override(self, value: float | None, *, reason: str | None = None) -> None:
        """Set or clear the manual hold.

        The pure lifecycle body lives in ``control.override_runtime``
        (sanitize, the §4 set-time expiry announcement, the §5 stat hook and
        the hold origin). The immediate ``poise_override_ended`` on an
        explicit clear of an active hold arrives as ``CommandResult.events``
        and is fired RIGHT HERE, synchronously, before the dirty mark.
        """
        result = override_runtime.set_override(
            self._zone_runtime.user,
            value,
            reason=reason,
            policy=self._override_policy,
            timer_h=self._override_timer_h,
            max_h=self._override_max_h,
            frost_floor=FROST_FLOOR_C,
            device_max=DEVICE_MAX_C,
            now_utc_fn=_utcnow_ts,
            minutes_to_switchpoint_fn=self._minutes_to_switchpoint,
            record_stat_fn=self._record_override_stat,
        )
        for event in result.events:
            self._fire_override_ended(event.reason)
        if result.dirty:
            self._zone_runtime.dirty = True

    def _set_mode_override(self, mode: str | None) -> None:
        """Adopt (or clear) a device-side hvac_mode as a manual mode-hold.

        Shares the setpoint hold's lifecycle: if no hold is running yet it
        starts one (set-time expiry via ``resolve_hold_expiry`` + the zone
        policy). A setpoint hold already active this frame keeps its announced
        expiry -- the common case where an IR remote sends mode + temperature
        in one frame, adopted together. Cleared by ``_end_hold`` alongside the
        setpoint hold; never a safety layer. Body in
        ``control.override_runtime.set_mode_override``.
        """
        result = override_runtime.set_mode_override(
            self._zone_runtime.user,
            mode,
            policy=self._override_policy,
            timer_h=self._override_timer_h,
            max_h=self._override_max_h,
            now_utc_fn=_utcnow_ts,
            minutes_to_switchpoint_fn=self._minutes_to_switchpoint,
        )
        if result.dirty:
            self._zone_runtime.dirty = True

    def _apply_hot_tuning(self, hot: HotApplyConfig) -> None:
        """Fill the hot-applyable tuning attributes from a parsed config.

        The ONE write path shared by ``__init__`` and ``async_apply_options``
        — exactly the fields both paths re-read. Deliberately NOT here: the
        structural wiring, ``climate_mode`` (store-owned) and the per-tick
        derived ``_dynamics``/``_mpc_params``/PI profile (re-derived every tick
        in ``_run_once``; an options submit must never reset them).
        ``HotApplyConfig`` carries no structural fields at all, so this method
        cannot even reach for one.
        """
        tuning = hot.tuning
        hold = hot.hold
        # ADR-0059 §1/§2 hold/Boost tuning (hot-applyable; options>data).
        self._override_policy = tuning.override_policy
        self._override_timer_h = hold.override_timer_h
        self._override_max_h = hold.override_max_h
        self._override_end_on_presence = hold.override_end_on_presence
        self._boost_duration_min = hold.boost_duration_min
        self._comfort_base = tuning.comfort_base
        self._hdh_cfg = tuning.hdh_cfg  # ADR-0045 savings-report inputs
        # ADR-0052: the raw dynamics override; ``_dynamics`` itself is derived
        # from it (plus the live capabilities) each tick.
        self._dynamics_override = tuning.dynamics_override
        # ADR-0046 §8 (live): single-AC compressor guard — kill switch + timers
        # (option over the dynamics-profile default).
        self._compressor_guard = tuning.compressor_guard
        self._comp_min_off_opt = tuning.comp_min_off_opt
        self._comp_mode_hold_opt = tuning.comp_mode_hold_opt
        # ADR-0054 V2: met/clo room profile for the PMV shadow (hot-applied).
        self._room_profile = tuning.room_profile
        self._norm_basis = tuning.norm_basis  # ADR-0050 N1 (hot-applied)
        # ADR-0060 L2: gate for the suggestion EMISSION (detection always runs).
        self._override_suggestions = tuning.override_suggestions
        # ADR-0067: learned household clo bias (config-owned, fix-flow-written).
        self._clo_offset = tuning.clo_offset
        # ADR-0069: the "Aktive Behaglichkeit" mechanism toggle (hot-applied);
        # the tier gates release the individual building blocks.
        self._active_comfort = tuning.active_comfort
        self._trace_enabled = tuning.trace_enabled
        # ADR-0066 B.5: opt-in ventilation-advice notification (hot-applied).
        self._vent_notify = tuning.vent_notify
        # ADR-0058 presence coupling — options-owned and hot-applied although
        # modelled structurally; the coordinator keeps its list attributes.
        self._presence_home_entities = list(hot.presence_home_entities)
        self._occupancy_entities = list(hot.occupancy_entities)
        # The presence lists are the ONE options-owned, hot-applied piece of
        # the otherwise reload-only structure — the reader's structure
        # snapshot must follow, or read_presence() would keep reading the
        # setup-time lists after an options submit.
        self._input_reader.set_presence_entities(
            hot.presence_home_entities, hot.occupancy_entities
        )
        # The presence lists are part of the WATCHED set (ADR-0058), so an
        # options submit that changes them must re-point the state-change
        # listener too — otherwise the new sensor would only be seen by the
        # scheduled tick. Guarded on a real
        # change so the common no-op apply does not churn the subscription;
        # ``__init__`` runs this before ``attach_listeners``, where
        # ``_watched`` is still empty and no subscription exists yet.
        if self._unsub_listeners is not None and self._watched_entities() != (
            self._watched
        ):
            self._detach_listeners()
            self._subscribe_inputs()
        self._presence_cfg = tuning.presence_cfg
        # ADR-0051: heat-day cooling raise (live, rate-limited, cooling-only).
        self._thermal_shock_delta = tuning.thermal_shock_delta
        self._cool_hard_cap = tuning.cool_hard_cap
        self._adaptive_cool_cfg = tuning.adaptive_cool_cfg
        self._category = tuning.category  # fallback in the parser
        self._cool_min_outdoor = tuning.cool_min_outdoor
        self._heat_max_outdoor = tuning.heat_max_outdoor
        # Outdoor-lockout enable toggles. When off, None is passed into the
        # pure decide so that lockout edge is dropped (None already = "off" there).
        self._heat_lockout_enabled = tuning.heat_lockout_enabled
        self._cool_lockout_enabled = tuning.cool_lockout_enabled
        self._priority = tuning.priority
        self._schedule = tuning.schedule
        # P2.3: mirror unrecognised comfort_days(_N) tokens as a transition-
        # only repair issue — config-derived (not tick-derived), so this is
        # the one write path (like everything else in this method) rather
        # than a per-tick check. ``issue()`` is idempotent on an unchanged
        # flag, so a no-op options submit stays a no-op here too.
        self._health.issue(
            f"schedule_days_invalid_{self._entry_id}",
            bool(tuning.schedule_days_invalid),
            translation_key="schedule_days_invalid",
            placeholders={
                "zone": self.zone_name,
                "tokens": ", ".join(tuning.schedule_days_invalid),
            },
        )
        self._optimal_start = tuning.optimal_start
        # optimal-stop coasts to the lower comfort edge before window end; for
        # now coupled to optimal-start (predictive scheduling), splittable later.
        self._optimal_stop = tuning.optimal_stop
        self._operative_input = tuning.operative_input
        # ADR-0059 §8: adopt device-side setpoint/mode changes as manual holds.
        # Hot-applyable since schema 2.3 — pure GATES inside ``observe_setpoint``
        # /``observe_mode``, while every baseline they consult is maintained by
        # stages that run on EVERY tick regardless of the gate. Flipping one
        # therefore only opens/closes the gate from the next tick: nothing that
        # happened while it was off is adopted late, and a hold already running
        # is untouched (nor did the reload this replaces end one).
        self._adopt_external_setpoint = tuning.adopt_external_setpoint
        self._adopt_external_mode = tuning.adopt_external_mode
        # ADR-0015 / D6: opt-in TRV local-offset calibration gate (P1.3b
        # plumbing only — nothing reads this yet; P1.4 wires the behavior).
        self._trv_calibration = tuning.trv_calibration

    def set_climate_entity_id(self, entity_id: str) -> None:
        """Record the room's climate entity_id for the ended-event payload."""
        self._climate_entity_id = entity_id

    def _minutes_to_switchpoint(self) -> float | None:
        """Minutes to the next schedule switchpoint for a hold's expiry (§1).

        Pure lookup in ``control.override_runtime``; the one ``dt_util.now()``
        read stays here (evaluated at the call position inside the lifecycle
        commands / the restore recompute).
        """
        return override_runtime.minutes_to_switchpoint(
            self._schedule, _local_schedule_time_now()
        )

    def _record_override_stat(self, clamped: float) -> None:
        """Append one L1 override observation (ADR-0059 §5; diagnostic only).

        The stat body is pure (``control.override_runtime``); the broad
        swallow boundary stays HERE so the debug record keeps its exact
        channel (``custom_components.poise.coordinator``) and text — the log
        channel is observable diagnosis.
        """
        try:
            override_runtime.record_override_stat(
                self._zone_runtime.user,
                clamped,
                presence_level=self._zone_runtime.presence.last_presence_level,
                window_open=self._zone_runtime.window.last_window_open,
                comfort_base=self._comfort_base,
                override_cfg=self._override_cfg,
                schedule=self._schedule,
                local_schedule_time_fn=_local_schedule_time_now,
                now_utc_fn=_utcnow_ts,
            )
        except Exception:  # noqa: BLE001 - a diagnostic stat must never break a set
            _LOGGER.debug("Poise override-stat record failed", exc_info=True)

    def _fire_override_ended(self, reason: str) -> None:
        """Announce a manual-hold end on the HA bus (ADR-0059 §4).

        Reasons: expired_timer | schedule_point | presence_change | user_resume |
        mode_change. The Card/automations subscribe to surface "Auto wieder aktiv".
        """
        payload: dict[str, Any] = {
            "zone": self.zone_name,
            "entry_id": self._entry_id,
            "reason": reason,
        }
        if self._climate_entity_id is not None:
            payload["entity_id"] = self._climate_entity_id
        self.hass.bus.async_fire("poise_override_ended", payload)

    def _teardown_hold(self, reason: str) -> OverrideEnded:
        """Clear the hold state WITHOUT firing the bus event.

        The body lives in ``ZoneRuntime.teardown_hold`` (state teardown is
        domain mutation); ``_end_hold`` keeps calling this facade so teardown
        + immediate fire stay one adapter step.
        """
        return self._zone_runtime.teardown_hold(reason)

    def _end_hold(self, reason: str) -> None:
        """Tear down an active manual hold and announce why (ADR-0059 §1/§3)."""
        self._teardown_hold(reason)
        self._fire_override_ended(reason)

    def commit_execution(
        self,
        report: ExecutionReport,
        # Sequence (not an inline variadic tuple) on purpose: an ellipsis in
        # the def signature would match the coverage exclude regex ``\.\.\.``
        # (meant for protocol stubs) and silently exclude this whole method
        # from the glue coverage gate. Callers pass ``TickPlan.post_actions``
        # (a tuple) unchanged.
        post_actions: Sequence[PostExecutionAction] = (),
        *,
        now: float | None = None,
    ) -> CommitResult:
        """Fold an ordered ``ExecutionReport`` into the domain state.

        The fold lives in ``ZoneRuntime.commit_execution`` — the single
        mutation path after I/O belongs to the runtime; this facade keeps the
        pinned call surface for the write sites. The adapter still fires
        ``CommitResult.events`` on the bus AFTER the commit returns (and
        before the ``_maybe_save`` checkpoint).
        """
        return self._zone_runtime.commit_execution(report, post_actions, now=now)

    def _expire_timed_states(self, home: bool | None) -> None:
        """Expire the timed Boost + manual hold on a tick (ADR-0059 §1/§2).

        Lifecycle body in ``control.override_runtime`` (Boost restore + hold
        expiry + reason derivation). The hold-end event arrives as
        ``CommandResult.events`` and fires RIGHT HERE at the in-stage
        position, after the dirty mark: teardown sets dirty BEFORE the fire,
        and a synchronous bus listener observing ``runtime.dirty`` at event
        time must keep seeing ``True`` (pinned by the phase-0 frost matrix).
        """
        result = override_runtime.expire_timed_states(
            self._zone_runtime.user,
            self._zone_runtime.presence,
            home,
            end_on_presence=self._override_end_on_presence,
            boost_duration_min=self._boost_duration_min,
            now_utc_fn=_utcnow_ts,
        )
        if result.dirty:
            self._zone_runtime.dirty = True
        for event in result.events:
            self._fire_override_ended(event.reason)

    def set_climate_mode(self, mode: str) -> None:
        result = override_runtime.set_climate_mode(self._zone_runtime.user, mode)
        if result.dirty:
            self._zone_runtime.dirty = True

    def set_window_bypass(self, on: bool) -> None:
        result = override_runtime.set_window_bypass(self._zone_runtime.user, on)
        if result.dirty:
            self._zone_runtime.dirty = True

    def set_preset(self, mode: OverrideMode) -> None:
        """Select a preset; Boost timer logic (ADR-0059 §2, VT#1961) is the
        pure ``control.override_runtime.set_preset``."""
        result = override_runtime.set_preset(
            self._zone_runtime.user,
            mode,
            boost_duration_min=self._boost_duration_min,
            now_utc_fn=_utcnow_ts,
        )
        if result.dirty:
            self._zone_runtime.dirty = True

    def submit_comfort_feedback(self, direction: str) -> None:
        """Fold one explicit "too warm/cold" feedback (ADR-0067 F1, observe-only).

        Context comes from the last published tick; masked feedback is
        DISCARDED with a debug log (the mask reasons are the ADR-0067 §F1
        list), accepted feedback lands in the persisted L1-style statistic
        and is checkpointed at the next tick end (ADR-0064).
        """
        from .control.feedback import feedback_mask_reason, record_feedback

        data = self.data or {}
        user = self._zone_runtime.user

        def _num(key: str) -> float | None:
            v = data.get(key)
            return float(v) if isinstance(v, (int, float)) else None

        reason = feedback_mask_reason(
            window_open=bool(data.get("window_open")),
            override_active=(
                user.override is not None or user.mode_override is not None
            ),
            is_comfort=data.get("schedule_state") == "comfort",
            occupied=bool(data.get("occupied")),
            frozen=bool(data.get("sensor_frozen")),
            pmv_valid=bool(data.get("pmv_valid")),
            pmv=_num("pmv"),
            t_rm=_num("t_rm"),
            t_forecast_day=self._zone_runtime.diagnostics.clo_forecast_day,
        )
        if reason is not None:
            _LOGGER.debug(
                "Poise %s: comfort feedback '%s' discarded (%s)",
                self.zone_name,
                direction,
                reason,
            )
            return
        record_feedback(
            user.feedback_stats,
            direction=direction,
            now_ts=_utcnow_ts(),
            pmv=_num("pmv"),
            ppd=_num("ppd"),
            clo_used=_num("clo_used"),
            met_used=_num("met_used"),
            clo_source=(
                str(data.get("clo_source")) if data.get("clo_source") else None
            ),
            phase="comfort",
            presence_level=str(data.get("presence_level", "")),
        )
        self._zone_runtime.dirty = True

    def record_suggestion_decision(self, key: str) -> None:
        """Stamp the 30-day cool-down for one pattern key (ADR-0060 L2 /
        ADR-0067 F2 - routed by key prefix into the family's own slot).

        Used for a REJECTION and equally after an ACCEPT: the old evidence
        stays in the statistic, so without the stamp the just-applied pattern
        would immediately re-raise itself.
        """
        user = self._zone_runtime.user
        if key.startswith("clo_offset:"):
            user.clo_suggestion_rejected_key = key
            user.clo_suggestion_rejected_at = _utcnow_ts()
        else:
            user.suggestion_rejected_key = key
            user.suggestion_rejected_at = _utcnow_ts()
        self._zone_runtime.dirty = True

    # The three suggestion-issue mirrors are thin facades since review
    # 2026-08-19 P3: the bodies live on the HealthReporter (the owner of the
    # repair-issue surface), while the PORT names stay here — the O.2/O.3
    # census and the ports adapter (``tick_ports``) bind ``_sync_*`` on the
    # coordinator, and the coordinator-owned gate/readings travel per call.

    def _sync_clo_suggestion_issue(self, suggestion: CloSuggestion | None) -> None:
        """ADR-0067 F2 facade — body in ``HealthReporter``."""
        self._health.sync_clo_suggestion_issue(
            suggestion, enabled=self._override_suggestions
        )

    def _sync_suggestion_issue(
        self, suggestion: OverrideSuggestion | None, suppressed: bool
    ) -> None:
        """ADR-0060 L2 facade — body in ``HealthReporter``."""
        self._health.sync_suggestion_issue(
            suggestion, suppressed, enabled=self._override_suggestions
        )

    def _sync_season_hint_issue(self, hint: str | None) -> None:
        """ADR-0060 §2 facade — body in ``HealthReporter``."""
        self._health.sync_season_hint_issue(
            hint,
            enabled=self._override_suggestions,
            threshold=(
                self._heat_max_outdoor
                if hint == "heat_only_in_cooling"
                else self._cool_min_outdoor
            ),
            t_rm=(self.data or {}).get("t_rm"),
        )

    def _sync_calibration_available_issue(
        self, *, ext_temp_reserved: bool, enabled: bool
    ) -> None:
        """P1.5 D1 facade — body in ``HealthReporter``.

        The two coordinator-owned inputs travel per call like the other
        mirrors' gates: whether an external-temp input structurally reserves
        the path this tick, and the current opt-in state.
        """
        self._health.sync_calibration_available_issue(
            ext_temp_reserved=ext_temp_reserved, enabled=enabled
        )

    @property
    def preset(self) -> OverrideMode:
        return self._zone_runtime.user.preset

    @property
    def window_bypass(self) -> bool:
        return self._zone_runtime.user.window_bypass

    @property
    def capability(self) -> tuple[bool, bool]:
        """(can_heat, can_cool) of the actuator."""
        return self._input_reader.capability()

    @property
    def hub_identifier(self) -> tuple[str, str] | None:
        """Device-registry link from this zone to the system hub.

        Returns the hub device identifier when a system entry is configured, so
        zones nest under the Poise System device; ``None`` (no link) otherwise.
        """
        for e in self.hass.config_entries.async_entries(DOMAIN):
            if e.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SYSTEM:
                return (DOMAIN, e.entry_id)
        return None

    @property
    def via_device_info(self) -> dict[str, Any]:
        """``DeviceInfo`` keys for the hub link; HA 2026.8 replaced the
        ``via_device`` identifier by the hub's registry id ``via_device_id``."""
        link = self.hub_identifier
        reg = dr.async_get(self.hass)
        devs = dr.async_entries_for_config_entry(reg, link[1]) if link else []
        hub = next((d.id for d in devs if link in d.identifiers), None)
        if hub is None:  # no hub device yet: the hub links the zone later (#11)
            return {}
        if (MAJOR_VERSION, MINOR_VERSION) < (2026, 8):
            return {"via_device": link}
        return {"via_device_id": hub}

    @property
    def climate_mode(self) -> str:
        return self._zone_runtime.user.climate_mode

    async def async_bootstrap(self) -> None:
        """Restore the learned EKF before the first control tick (ADR-0007)."""
        # Re-adopt any repair issues this entry already owns so a coordinator
        # rebuilt after a crash/setup-retry can still clear them (otherwise they
        # are instance-local and orphaned once the condition resolves).
        try:
            _reg = ir.async_get(self.hass)
            # adopt(), not a rebind: the health reporter holds this very
            # ledger and must observe the re-adopted ids (S.3).
            self._issues.adopt(
                iid
                for (dom, iid) in _reg.issues
                if dom == DOMAIN and iid.endswith(self._entry_id)
            )
        except Exception:  # noqa: BLE001 - registry read must never block setup
            pass
        # Keep store I/O and parsing failures separate. A transient load
        # error must NOT be mistaken for "no saved state" (which would silently
        # start fresh and overwrite the learned model on the next save) — fail
        # setup so HA retries. Only genuinely *corrupt* data is recovered below.
        try:
            data = await self._store.load()
        except Exception as err:  # noqa: BLE001 - transient I/O -> retry, don't wipe
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="persisted_state_unreadable",
                translation_placeholders={"zone": self.zone_name},
            ) from err
        # Corruption recovery (narrowly scoped): the store FORMAT is owned by
        # ``persistence.codec``. ``decode()`` reproduces the pinned restore
        # gate (``isinstance(data, dict) and "ekf" in data``), the per-key
        # defensive coercions, the hold gates and the sequential prefix parse
        # of the model tail, so the cheap user-intent keys can never be lost
        # to a failure in the heavier learned-model parsing. The DOMAIN
        # restore semantics (echo re-stamping, hold-expiry recompute, section
        # application order) stay here, in ``_apply_decoded_state``.
        try:
            decoded = _codec.decode(data, now_wall=dt_util.utcnow().timestamp())
            if decoded.kind == "v1":
                self._apply_decoded_state(decoded)
                if decoded.model_error is not None:
                    # A structural throw stopped the model parse mid-tail:
                    # every model parsed BEFORE the throwing key was applied
                    # above, matching the sequential restore. Re-raise the
                    # ORIGINAL exception into the broad boundary below so the
                    # recovery log keeps its shape: ONE ``_LOGGER.exception``
                    # record with the caplog-pinned text, the exception class
                    # and traceback.
                    raise decoded.model_error
            elif decoded.kind == "legacy_bare_ekf":
                # Legacy: bare EKF dict (persistence/migrations.py). "corrupt
                # -> fresh" deliberately stays with the boundary below.
                self._zone_runtime.learning.ekf = migrate_v0_bare_ekf(data)
        except Exception:  # noqa: BLE001 - corrupt state must not block setup
            _LOGGER.exception("Poise: failed to restore learned model; starting fresh")
        # cold-start prior (ADR-0004): seed beta_h from the seasonless estimate
        # only while the EKF has never observed heating. The domain hook
        # ``ZoneRuntime.seed_ekf_cold_start`` runs UNCONDITIONALLY after the
        # recovery boundary, also on the fresh/legacy/corrupt paths; the
        # calendar lookup stays adapter-side, injected as a callable and
        # evaluated only under the seed condition.
        self._zone_runtime.seed_ekf_cold_start(
            comfort_base=self._comfort_base,
            day_ordinal_fn=lambda: dt_util.now().toordinal(),
        )
        # Vet the configured external-temp number once, now that the issue
        # ledger has been re-adopted so a stale issue can be cleared on
        # recovery. The reporter REPORTS; dropping the feed is this method's
        # write, which keeps ``_trv_ext_temp`` at one writer per scope (S.3).
        if not await self._health.validate_configured_ext_temp(self._trv_ext_temp):
            self._trv_ext_temp = None

    def _apply_decoded_state(self, decoded: _codec.DecodedPersistence) -> None:
        """Apply a decoded v1 store onto the live state.

        The DOMAIN restore semantics live in ``ZoneRuntime.restore`` together
        with the domain hooks — the echo-window re-stamping (runtime clock)
        and the hold-expiry recompute (config policy/timers as parameters;
        the schedule switchpoint lookup is injected as a callable because it
        reads the wall clock, and stays evaluated only under the recompute
        condition). This facade feeds it the config-owned hold tuning.
        """
        self._zone_runtime.restore(
            decoded,
            override_policy=self._override_policy,
            override_timer_h=self._override_timer_h,
            override_max_h=self._override_max_h,
            minutes_to_switchpoint=self._minutes_to_switchpoint,
        )

    async def async_apply_options(self, entry: ConfigEntry) -> None:
        """Apply changed tuning options in place, without a reload.

        Re-reads the volatile tuning fields (options over data) and updates the
        live state, so an options change does **not** discard the learned EKF
        transient that a full reload would. Structural inputs are not options.

        The same parser + apply method as ``__init__``, so the two paths can
        never drift. ``HotApplyConfig`` reads NO structural key, so a merged
        mapping missing ``name``/``temp_sensor``/``actuator`` — a legacy entry
        holding the key only in ``options``, dropped by an options submit —
        still hot-applies cleanly instead of raising into the update listener.
        The parse is atomic: a corrupt value fails the whole hot-apply up
        front instead of tearing the tuning mid-sequence. ``climate_mode``
        stays store-owned: the climate entity sets it live via
        ``set_climate_mode()`` and it is persisted in the payload —
        re-applying the (stale) options form value here would clobber the
        live selection on every submit.
        """
        # The field mutations below race a concurrent tick (``_run_once``
        # reads many of these same attributes without any lock of its own) --
        # an options submit landing mid-tick could observe a torn mix of old and
        # new tuning. Take the same lock ``_async_update_data`` holds across a
        # tick to make this update atomic with respect to any tick. This MUST
        # NOT include ``async_request_refresh()`` below: ``asyncio.Lock`` is not
        # reentrant, and ``async_request_refresh`` awaits ``_async_update_data``,
        # which acquires this same lock -- held across that call, it would
        # deadlock immediately.
        async with self._lock:
            self._apply_hot_tuning(HotApplyConfig.from_entry(entry))
        await self.async_request_refresh()

    def attach_listeners(self, entry: ConfigEntry) -> None:
        """React promptly to input changes, not only on the 60 s tick.

        Subscribes to every ``Reaction.IMMEDIATE`` entity of the input registry
        (``runtime/input_registry.py``, the single source of truth): the room
        sensor, the window sensors, the actuator and the presence/occupancy
        entities. Any real change requests a refresh (coalesced by
        the coordinator's own debounce). The tick still owns learning/safety;
        this only cuts *reaction* latency (an open window, someone entering the
        room) from up to a tick to near-instant.

        The presence lists are the one hot-applied part of the watched set, so
        ``_apply_hot_tuning`` re-subscribes when they change; the subscription
        is torn down on unload via ``entry.async_on_unload``.
        """
        entry.async_on_unload(self._detach_listeners)
        self._subscribe_inputs()

    def _watched_entities(self) -> tuple[str, ...]:
        """The registry's IMMEDIATE set, in registration order."""
        return immediate_entities(
            build_input_registry(
                temp=self._temp,
                windows=self._windows,
                actuator=self._actuator,
                presence_entities=self._presence_home_entities,
                occupancy_entities=self._occupancy_entities,
                outdoor=self._outdoor,
                humidity=self._humidity,
                trm=self._trm,
                mrt=self._mrt,
                irradiance=self._irradiance,
                weather=self._weather,
                trv_ext_temp=self._trv_ext_temp,
            )
        )

    def _subscribe_inputs(self) -> None:
        """(Re)subscribe the state-change listener to the current watched set."""
        from homeassistant.core import Event
        from homeassistant.helpers.event import async_track_state_change_event

        watched = self._watched_entities()
        self._watched = watched
        if not watched:
            self._unsub_listeners = None
            return

        async def _on_change(event: Event) -> None:
            # Skip pure attribute churn. A watched entity may emit many
            # state-change events per tick while the value Poise reacts to is
            # unchanged; refresh only on a real change (the state itself, or --
            # for the actuator -- its hvac_action attribute).
            new = event.data.get("new_state")
            if new is None:
                return
            old = event.data.get("old_state")
            if old is not None and old.state == new.state:
                old_action = old.attributes.get("hvac_action")
                new_action = new.attributes.get("hvac_action")
                is_actuator = event.data.get("entity_id") == self._actuator
                if not (is_actuator and old_action != new_action):
                    return
            await self.async_request_refresh()

        self._unsub_listeners = async_track_state_change_event(
            self.hass, list(watched), _on_change
        )

    def _detach_listeners(self) -> None:
        """Drop the current subscription (unload, or before a re-subscribe)."""
        if self._unsub_listeners is not None:
            self._unsub_listeners()
            self._unsub_listeners = None

    async def _forecast_outdoor(self, horizon_min: float, fallback: float) -> float:
        """Mean forecast outdoor temp over the preheat window (ADR-0025).

        The body lives in ``ForecastProvider.mean_outdoor`` (fetch payload,
        TTL, backoff + last-good-cache fallback). It only awaits real I/O on
        a COLD cache; a stale-but-present cache is
        served immediately and refreshed in the background. Kept as a method
        because integration tests drive it directly (test_forecast_backoff,
        test_glue_coverage4).
        """
        return await self._forecast_provider.mean_outdoor(
            self._weather, horizon_min, fallback
        )

    async def _maybe_record_trace(
        self,
        data: dict[str, Any],
        *,
        room: float,
        t_out: float,
        rh: float | None,
        t_rm: float | None,
        now: float,
        config: TickConfigSnapshot,
    ) -> None:
        """Append this tick to the opt-in field trace (ADR-0011 golden-file
        replay).

        The body lives in ``TickOrchestrator._maybe_record_trace`` (gate,
        swallow boundary, lazy recorder, record build + append). It stays a
        coordinator method because ``finalize_tick`` dispatches it through the
        coordinator INSTANCE: test_phase8_presenter replaces
        ``coord._maybe_record_trace`` with a spy that wraps the original, and
        that replacement must be seen at the call site.

        ``config`` is the tick's ``TickConfigSnapshot`` (plan O.2): the
        ``trace_enabled`` gate reads it from the per-tick view instead of the
        live attribute, and this facade only forwards it.
        """
        await self._tick._maybe_record_trace(
            data, room=room, t_out=t_out, rh=rh, t_rm=t_rm, now=now, config=config
        )

    def _notify_failure(self, failed: bool) -> None:
        """Surface a persistent heating failure as a translated repair issue.

        The body lives in ``HealthReporter.notify_failure``. It stays a
        coordinator method because ``_stage_failure_detect`` dispatches it
        through the coordinator INSTANCE and test_review_write_floor drives
        ``coord._notify_failure`` directly; it must stay SYNCHRONOUS (an
        in-stage checkpoint emission, never deferred to the stage end).
        """
        self._health.notify_failure(failed)

    def _notify_cooling_failure(self, failed: bool) -> None:
        """Cooling pendant to ``_notify_failure`` (review C.8); body in
        ``HealthReporter.notify_cooling_failure``, same instance-dispatch and
        synchronous-checkpoint reasons."""
        self._health.notify_cooling_failure(failed)

    def _notify_convergence(self, active: bool) -> None:
        """Surface persistent write non-convergence as a repair issue (C.8).

        Body in ``HealthReporter.notify_convergence``; a coordinator method
        for the same reasons as ``_notify_failure`` (instance dispatch from
        the tick flow, driven directly by the glue tests, synchronous
        checkpoint emission).
        """
        self._health.notify_convergence(active)

    def _notify_quantization(
        self, settle_delta: float | None, *, declared_step: float | None
    ) -> None:
        """Surface a possible declared-step mismatch as advice (M3, 2026-09-12).

        Body in ``HealthReporter.notify_quantization``; a coordinator method
        for the same reasons as ``_notify_convergence`` above, and emitted at
        the same checkpoint so the two setpoint verdicts cannot drift apart.
        """
        self._health.notify_quantization(settle_delta, declared_step=declared_step)

    def _save_payload(self) -> dict[str, Any]:
        """The v1 store payload — the FORMAT is owned by ``persistence.codec``.

        This adapter only snapshots the attribute values into the typed
        ``PersistedZoneState``; key set/order, the per-key transforms and the
        deliberate omissions (monotonic stamps like ``_window_open_since`` and
        the echo timestamps, and any ``_pi`` state) are documented and pinned
        in the codec. ``override_policy`` is the CONFIG value: stored for
        diagnostics, never applied on restore.
        """
        return _codec.encode(
            _codec.PersistedZoneState(
                ekf=self._zone_runtime.learning.ekf,
                trm_tracker=self._zone_runtime.learning.trm_tracker,
                seasonless=self._zone_runtime.learning.seasonless,
                window_auto=self._zone_runtime.window.window_auto,
                multi_lifecycle=self._zone_runtime.compressor.multi_lifecycle,
                ref_offset=self._zone_runtime.learning.ref_offset,
                tau_settle=self._zone_runtime.learning.tau_settle,
                outcome_stats=self._zone_runtime.diagnostics.outcome_stats,
                regq=self._zone_runtime.diagnostics.regq,
                comfort_activation=(self._zone_runtime.diagnostics.comfort_activation),
                hdh=self._zone_runtime.diagnostics.hdh,
                dry_active=self._zone_runtime.humidity.dry_active,
                vent_comfort_latch=self._zone_runtime.humidity.vent_comfort_latch,
                surface_rh_mean=self._zone_runtime.humidity.surface_rh_mean,
                mould_index=self._zone_runtime.humidity.mould_index,  # ADR-0071
                mould_wet_hours=self._zone_runtime.humidity.mould_wet_hours,
                mould_dry_hours=self._zone_runtime.humidity.mould_dry_hours,
                mould_engaged=self._zone_runtime.humidity.mould_engaged,
                vent_episode=episode_to_dict(self._zone_runtime.humidity.vent_episode),
                vent_episode_stats=dict(self._zone_runtime.humidity.vent_episode_stats),
                enabled=self._zone_runtime.user.enabled,
                preset=self._zone_runtime.user.preset,
                climate_mode=self._zone_runtime.user.climate_mode,
                window_bypass=self._zone_runtime.user.window_bypass,
                has_actuated=self._zone_runtime.actuator.has_actuated,
                override=self._zone_runtime.user.override,
                mode_override=self._zone_runtime.user.mode_override,
                override_set_wall=self._zone_runtime.user.override_set_wall,
                override_requested=self._zone_runtime.user.override_requested,
                override_policy=self._override_policy,
                override_expires_at=self._zone_runtime.user.override_expires_at,
                override_expiry_is_switchpoint=self._zone_runtime.user.override_expiry_is_switchpoint,
                boost_expires_at=self._zone_runtime.user.boost_expires_at,
                boost_prev_preset=self._zone_runtime.user.boost_prev_preset,
                override_stats=self._zone_runtime.user.override_stats,
                feedback_stats=self._zone_runtime.user.feedback_stats,
                suggestion_rejected_key=self._zone_runtime.user.suggestion_rejected_key,
                suggestion_rejected_at=self._zone_runtime.user.suggestion_rejected_at,
                clo_suggestion_rejected_key=(
                    self._zone_runtime.user.clo_suggestion_rejected_key
                ),
                clo_suggestion_rejected_at=(
                    self._zone_runtime.user.clo_suggestion_rejected_at
                ),
                season_hint_last_active_ts=(
                    self._zone_runtime.user.season_hint_last_active_ts
                ),
                override_reason=self._zone_runtime.user.override_reason,
                last_written_sp=self._zone_runtime.external.last_written_sp,
                prev_device_sp=self._zone_runtime.external.prev_device_sp,
                last_commanded_hvac=self._zone_runtime.external.last_commanded_hvac,
                prev_device_mode=self._zone_runtime.external.prev_device_mode,
                last_commanded_fan=self._zone_runtime.external.last_commanded_fan,
                prev_device_fan=self._zone_runtime.external.prev_device_fan,
                cal_baseline=self._zone_runtime.actuator.cal_baseline,
                cal_entity=self._zone_runtime.actuator.cal_entity,
            )
        )

    async def _maybe_save(self) -> None:
        self._save_counter += 1
        if self._save_counter >= EKF_SAVE_EVERY_TICKS or self._zone_runtime.dirty:
            self._save_counter = 0
            try:
                await self._store.save(self._save_payload())
                # Only clear the dirty flag on a SUCCESSFUL save. Clearing it
                # unconditionally would mark a fresh override/preset/enabled
                # change as "persisted" even when the write itself failed, so
                # a crash/restart in that window would silently lose the
                # user's intent until the next periodic (30-tick) save
                # happened to succeed.
                self._zone_runtime.dirty = False
                self._note_save_result(ok=True)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Poise: failed to persist learned model")
                self._note_save_result(ok=False)

    def _mark_actuated(self) -> None:
        """Set the teardown-park gate, persisting the flip.

        The body lives in ``ZoneRuntime.mark_actuated`` (success-state commit
        mutation); facade kept for the pinned name.
        """
        self._zone_runtime.mark_actuated()

    def _note_save_result(self, *, ok: bool) -> None:
        """Escalate a persistently failing store to a repair issue.

        A single transient failure is only logged; N in a row means the store is
        broken and the learned model is silently not being persisted — surface it.
        """
        self._save_failures = 0 if ok else self._save_failures + 1
        self._health.issue(
            f"persistence_failed_{self._entry_id}",
            self._save_failures >= 5,
            translation_key="persistence_failed",
        )

    async def async_prepare_actuator_handoff(self) -> CalibrationRestoreResult:
        """D3 hand-back before an actuator swap (reconfigure, P1.5).

        Under the tick lock: restore + state confirmation + runtime ownership
        clear + calibration disarm + input-listener detach of THIS instance
        (the AR-46 assessment inside). The WARN-vs-form-error
        decision is the calling flow's, made from the returned enum (§0.6
        point 2); the flow also snapshots ``cal_entity``/``cal_baseline``
        BEFORE this call, because a successful port clears them (§0.6a
        point 2). Awaiting the restore INSIDE the lock is intended — it
        blocks a concurrent tick for the duration, which is the point.

        The later final save of this coordinator then automatically persists
        the cleared state — a bare store write would be overwritten by the
        final save of the still-running runtime (F27).
        """
        # INVARIANT (review Rev. 2.5 / §0.6a point 1): EVERY successful call
        # of this port (RESTORED/GONE, including "no ownership present")
        # disarms the calibration path of this old coordinator instance
        # BEFORE the lock is released — otherwise a tick between handoff and
        # reload re-acquires (first or new) ownership that the final save
        # then persists. Live-instance-only: the entry option stays
        # untouched (this instance is about to be replaced anyway).
        async with self._lock:
            act = self._zone_runtime.actuator
            if act.cal_baseline is None:
                self._trv_calibration = False  # disarm even without ownership
                # AR-46 assessment (review 2026-08-26): same listener detach
                # as the ownership branch below — see the comment there.
                self._detach_listeners()
                return CalibrationRestoreResult.RESTORED  # nothing to hand off
            # resolve_restore owns the corrupt-shape rule (baseline without
            # an entity -> structurally GONE, same as segment H treats it).
            result = await actuator_lifecycle.resolve_restore(
                self.hass, entity_id=act.cal_entity, baseline=act.cal_baseline
            )
            if result in (
                CalibrationRestoreResult.RESTORED,
                CalibrationRestoreResult.GONE,
            ):
                # THE one clearing site, shared with the observe fold — sets
                # runtime.dirty, so the final save persists the clear.
                self._zone_runtime.clear_calibration_ownership()
                # Re-acquisition lock (§0.6 point 1): between lock release
                # and reload, listeners/refreshes of the OLD coordinator keep
                # running — with trv_calibration=True and an empty baseline
                # segment W would immediately stamp new ownership.
                self._trv_calibration = False
                # AR-46 assessment (review 2026-08-26): the swap flow's park
                # of the OLD actuator runs after this port and its own writes
                # would fire the state listener — one last tick could then
                # re-write the parked setpoint and flip the TRV sensor source
                # back to external (the AR-12 hazard), and unlike the unload
                # case NOTHING re-parks after the reload. A full quiesce is
                # wrong here (this instance must keep serving until the
                # reload replaces it), so only the IMMEDIATE listeners are
                # detached: the same disarm class as _trv_calibration above,
                # and the reload rebuilds the subscription on the successor.
                # Residual, accepted: the 60 s scheduled tick can still land
                # in the seconds-wide park->reload window; it is no longer
                # TRIGGERED by the park itself. FAILED keeps the listeners —
                # the entry stays live with its old config.
                self._detach_listeners()
            # FAILED: ownership and _trv_calibration stay untouched — the
            # flow shows a form error and the old config remains intact.
            return result

    async def async_quiesce(self) -> None:
        """Make this instance inert before the final hand-back I/O (AR-46).

        Order matters: (1) detach the input listeners so no state change can
        trigger a new refresh, (2) shut the ``DataUpdateCoordinator`` down so
        a queued/debounced refresh becomes a no-op (``_async_refresh`` gates
        on ``_shutdown_requested`` and the debouncer swallows further calls —
        verified against HA 2026.8), (3) drain the tick lock so a tick that
        already passed that gate has fully finished. Only after all three may
        the unload's final save, calibration restore and actuator park run —
        otherwise the park's own actuator writes fire the state listener,
        ``async_request_refresh`` runs one last tick of this dying instance,
        and that tick re-writes setpoint/mode (undoing the park) and, on the
        live calibration path, even a fresh offset AFTER the store's
        calibration ownership was cleaned (the disable/unload quiescence
        race, review 2026-08-26). Idempotent, and safe against the base
        class's own on_unload-registered ``async_shutdown`` (it registers
        itself for config-entry coordinators): detach and shutdown both
        tolerate a second call. Deliberately no I/O in here — this port only
        turns things off.
        """
        self._detach_listeners()
        await self.async_shutdown()
        async with self._lock:
            pass

    async def async_persist_and_cleanup(self) -> None:
        """Final save + repair-issue/notification cleanup on unload.

        The final save runs under the same lock as the tick / stop flush. If
        that save fails we KEEP (and raise) the ``persistence_failed`` issue
        instead of clearing it — a failed unload save can lose the last
        learning window, so this is honest, not an unconditional "no learning
        loss".
        """
        saved = False
        async with self._lock:
            try:
                await self._store.save(self._save_payload())
                saved = True
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Poise: final save on unload failed")
        # F-TRACEIO: the tick only enqueues trace lines, so the queue is
        # flushed here — after the lock, which guarantees no tick is still
        # producing. Best-effort; it can never fail the unload.
        await self._tick.flush_traces()
        # F-FORECAST: cancel an in-flight background refresh so no task
        # outlives the entry.
        await self._forecast_provider.async_close()
        keep: set[str] = set()
        if not saved:
            # Surface + retain the persistence issue; it is re-adopted on the
            # next setup and cleared once a save finally succeeds.
            pid = f"persistence_failed_{self._entry_id}"
            self._health.issue(pid, True, translation_key="persistence_failed")
            keep.add(pid)
        for issue_id in self._issues.snapshot():
            if issue_id in keep:
                continue
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._issues.discard(issue_id)

    def structural_unchanged(self, entry: ConfigEntry) -> bool:
        """True if only tuning options changed since setup.

        A change to ``entry.data`` is structural: the update listener — the
        single reload authority (``_async_options_updated``) — schedules a
        reload, so the in-place options hot-apply must NOT run on this
        soon-to-be-discarded coordinator (the reload rebuilds it with the new
        data anyway).

        The data-dict comparison is deliberate: a field-wise ``ZoneStructure``
        comparison is NOT equivalent — room ``entry.data`` still carries the
        installation keys (``controls_boiler``/``compressor_group``/
        ``declared_power``/``design_flow_temp``/``source_policy``), outside
        ``ZoneStructure`` yet structural here, while the options-owned presence
        lists ARE ``ZoneStructure`` fields and must stay OUT of this predicate
        (see ``runtime.config.structures_equal``). The SECOND reason is gone
        since schema 2.3 — fresh entries no longer put ``comfort_base``/
        ``category`` in ``entry.data`` — so a field-wise predicate is thinkable
        now, but it still has to answer the installation keys first: a separate
        deliberate step, not a side effect of the storage change.
        """
        return dict(entry.data) == self._data_snapshot

    async def async_flush_on_stop(self, _event: Any) -> None:
        """Persist learned state on HA shutdown (ADR-0007 flush).

        HA does not call async_unload_entry on a normal stop, so without this the
        last <=30 ticks of EKF learning and any pending user intent are lost.
        """
        async with self._lock:
            try:
                await self._store.save(self._save_payload())
            except Exception:  # noqa: BLE001 - shutdown save is best-effort
                _LOGGER.exception("Poise: save on HA stop failed")

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._lock:
            _t0 = time.perf_counter()
            # A tick that raises out of ``_run_once`` is otherwise invisible
            # beyond DataUpdateCoordinator's own generic "update failed"
            # log/entity unavailability -- no Poise-specific signal, no
            # persistence, nothing to distinguish a one-off transient blip
            # from a zone stuck failing every tick. Track consecutive failures
            # the same way ``_note_save_result`` does for the store, and
            # surface a repair issue after N in a row; the exception itself is
            # always re-raised unchanged so DataUpdateCoordinator's own failure
            # handling is untouched.
            try:
                data = await self._run_once()
            except Exception:
                self._tick_failures += 1
                self._health.issue(
                    f"tick_failing_{self._entry_id}",
                    self._tick_failures >= 3,
                    translation_key="tick_failing",
                )
                raise
            self._tick_failures = 0
            self._health.issue(
                f"tick_failing_{self._entry_id}", False, translation_key="tick_failing"
            )
            # ADR-0020: the tick's wall-time against the budget — an early
            # scaling signal. It measures the CONTROL path only (ADR-0063):
            # the trace append is drained off the tick and the forecast
            # refresh runs in the background, so a slow disk or a slow
            # weather integration does not inflate the number.
            self._tick_budget.observe((time.perf_counter() - _t0) * 1000.0)
            # Attach the timing diagnostics to a normal payload only; the minimal
            # degraded/safe-state dicts ({"available": False, ...}) stay a pristine
            # contract that the entity availability gate and its tests rely on.
            if data.get("available", True) is not False:
                data["tick_ms"] = round(self._tick_budget.last_ms, 1)
                data["tick_ms_ewma"] = round(self._tick_budget.ewma_ms, 1)
                data["tick_ms_max"] = round(self._tick_budget.max_ms, 1)
                data["tick_over_budget"] = self._tick_budget.over_budget
            return data

    async def _write_unavailable_safe_state(self, bindings: ZoneBindings) -> None:
        """Command the frost/mould floor after a sustained room-sensor loss.

        The body lives in ``ActuatePhase.write_unavailable_safe_state``
        (resolve → executor sequence → commit) since plan O.5 — that is the
        sixth executor await, and only the actuation phase may hold the
        executor; ``TickOrchestrator._write_unavailable_safe_state`` is the
        thin facade in between and keeps the POSITION. This method stays a
        coordinator method because ``_run_unavailable_tick`` dispatches it
        through the coordinator INSTANCE: test_phase0_persistence_checkpoint
        replaces ``coord._write_unavailable_safe_state`` to record the
        checkpoint order, and that replacement must be seen at the call site.

        ``bindings`` is the tick's ``ZoneBindings`` (plan O.2): the actuator
        entity id and the zone name come from the per-tick view, so this
        facade forwards it rather than the body reading the coordinator.
        """
        await self._tick._write_unavailable_safe_state(bindings)

    async def _run_once(self) -> dict[str, Any]:
        """One tick under the lock — the whole flow lives in
        ``TickOrchestrator._run_once``.

        It stays a coordinator method because ``_async_update_data`` dispatches
        it through the coordinator INSTANCE (test_tick_failing_issue patches
        ``coord._run_once`` to force the consecutive-failure repair issue), and
        because the tick wall-time measurement in ``_async_update_data`` is
        defined as "around this call".
        """
        return await self._tick._run_once()

    def _set_mpc_params(self, params: MpcParams) -> None:
        """Setter hook for the observe stage's ADR-0052 retune.

        ``_mpc_params`` is config-shaped per-tick derived tuning and stays a
        real adapter attribute; the pure stage mutates it through this
        injected setter so the retune's swallow boundary keeps its exact
        extent.
        """
        self._mpc_params = params
