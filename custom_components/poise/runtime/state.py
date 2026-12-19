"""Grouped mutable runtime state owned by ``ZoneRuntime``.

Groups the long-lived, mutable domain state into eleven typed dataclasses so
ownership is explicit: long-lived persisted state always lives here, never "in
the pipeline".  The classes are deliberately *mutable* — they model state that
is updated tick over tick — in contrast to the frozen per-tick contracts in
``tick_inputs``/``tick_result``.

Each class carries ``PERSISTED_FIELDS``: the exact subset of its field names
that the persistence codec serialises; everything not listed is transient and
must be rebuilt or re-latched after a restart.  Field names drop the leading
underscore of the coordinator attribute they replace (``_override`` ->
``override``); where the storage key differs from the field name the class
docstring maps it.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, ClassVar, Final

from ..comfort.vent_episode import EpisodeState
from ..control.comfort_activation import ComfortActivation
from ..control.dynamics import DeviceDynamics
from ..control.fan_first import FanFirstState
from ..control.hdh_savings import HdhSavings
from ..control.outcome_scoring import OutcomeSession, OutcomeStats
from ..control.override import OverrideMode
from ..control.pi import PiCompensator
from ..control.reference_offset import OffsetEstimate
from ..control.regulation_quality import RegulationQuality
from ..control.window_auto import WindowAutoConfig, WindowAutoState
from ..estimation.heatup_rate import HeatupAccumulator
from ..estimation.running_mean import RunningMeanTracker
from ..estimation.seasonless_rate import SeasonlessRate
from ..estimation.tau_settle import TauSettle
from ..estimation.thermal_ekf import ThermalEKF
from ..multi.lifecycle import DeviceLifecycle
from ..safety.heating_failure import CoolingFailureDetector, HeatingFailureDetector
from ..safety.write_convergence import WriteConvergenceWatchdog

# The own-write context ring is bounded so it can never grow without limit.
_OWN_WRITE_CTX_CAPACITY: Final = 16

# The adaptive open threshold starts at the *default* window-auto config value;
# the owner re-seeds it from the zone's tuned ``WindowAutoConfig`` when one is
# configured.
_DEFAULT_WA_OPEN_THRESHOLD: Final[float] = WindowAutoConfig().open_threshold


def _own_ctx_ring() -> deque[str]:
    """Fresh bounded ring of HA ``Context`` ids for own-write echo detection."""
    return deque(maxlen=_OWN_WRITE_CTX_CAPACITY)


@dataclass(slots=True)
class UserControlState:
    """Store-owned user intention: enable, preset, holds, Boost (ADR-0059).

    Persisted: every field except ``last_adopt_log`` (a pure log-debounce
    latch).  ``climate_mode`` lives here (not in ``ZoneTuning``) because it is
    store-owned, not config-owned.  ``override_policy`` is config-owned
    (``ZoneTuning``) and therefore *not* a field here even though the payload
    stores a copy of it.
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "enabled",
            "preset",
            "climate_mode",
            "window_bypass",
            "override",
            "mode_override",
            "override_set_wall",
            "override_requested",
            "override_expires_at",
            "override_expiry_is_switchpoint",
            "override_reason",
            "boost_expires_at",
            "boost_prev_preset",
            "override_stats",
            "feedback_stats",
            "suggestion_rejected_key",
            "suggestion_rejected_at",
            "clo_suggestion_rejected_key",
            "clo_suggestion_rejected_at",
            "season_hint_last_active_ts",
        }
    )

    enabled: bool = True
    preset: OverrideMode = OverrideMode.NONE
    climate_mode: str = "auto"
    window_bypass: bool = False  # ignore window reaction (ADR-0041 stage 2)
    override: float | None = None
    # A device-side hvac_mode the user set, adopted as a manual mode-hold
    # sharing the setpoint hold's lifecycle.
    mode_override: str | None = None
    override_set_wall: float | None = None
    override_requested: float | None = None  # pre-clamp user ask
    override_expires_at: float | None = None  # announced at set-time (ADR-0059)
    # ADR-0059 §1: was the announced expiry the switchpoint (not the timer
    # fallback / max_h cap)? -> expiry-reason accuracy.
    override_expiry_is_switchpoint: bool = False
    override_reason: str | None = None  # origin of the active hold
    boost_expires_at: float | None = None
    boost_prev_preset: OverrideMode | None = None  # pre-Boost preset, restored
    override_stats: list[dict[str, Any]] = field(default_factory=list)  # §5 stats
    # ADR-0067 F1: explicit comfort-feedback statistic (observe only, cap 50).
    feedback_stats: list[dict[str, Any]] = field(default_factory=list)
    # ADR-0060 L2: a rejected suggestion suppresses exactly that pattern key
    # for 30 days — wall-clock stamped, restart-proof.
    suggestion_rejected_key: str | None = None
    suggestion_rejected_at: float | None = None
    # ADR-0067 F2: own cool-down slot for the clo family — a clo rejection
    # must not overwrite a remembered L2 rejection.
    clo_suggestion_rejected_key: str | None = None
    clo_suggestion_rejected_at: float | None = None
    # ADR-0060 §3 season gate: wall-clock of the last tick the season-mode
    # hint stood.  Floors the L2 emission detection (mismatch-era overrides
    # are mode signals, not comfort evidence) — persisted, because a mode
    # switch or a restart clears the HINT without clearing the contamination.
    season_hint_last_active_ts: float | None = None
    last_adopt_log: str = ""  # transient: debounces the adoption-suppression log


@dataclass(slots=True)
class ExternalOverrideRuntime:
    """Echo/adoption baselines for external-change detection.

    All baselines live in ONE object.  The six value baselines persist (B5,
    ADR-0059 §9; the fan pair per ADR-0068 U3) so the first device-side
    intervention after a restart has something to compare against; the
    monotonic stamps and the attempt-state context ring stay transient — they
    are process-local, so the restore path stamps the echo windows stale
    instead of resurrecting them.
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "last_written_sp",
            "prev_device_sp",
            "last_commanded_hvac",
            "prev_device_mode",
            "last_commanded_fan",
            "prev_device_fan",
        }
    )

    last_written_sp: float | None = None  # last commanded (snapped)
    # Device setpoint at the previous tick — a genuine user change *moves* it,
    # a device re-quantise of our own write does not.
    prev_device_sp: float | None = None
    last_commanded_hvac: str | None = None  # mode echo baseline
    prev_device_mode: str | None = None  # mode move-guard
    # ADR-0068 U3: fan-stage echo baselines (B5-analog value baselines).
    last_commanded_fan: str | None = None
    prev_device_fan: str | None = None
    last_sp_write_ts: float | None = None  # ADR-0052 §4 nudge throttle
    last_hvac_cmd_ts: float | None = None
    last_fan_cmd_ts: float | None = None  # ADR-0068 fan echo window (transient)
    # Attempt-state: device setpoint captured immediately before our last
    # write — updated even when the write call fails.
    pre_write_sp: float | None = None
    # Attempt-state: HA Context ids of our own actuator service calls.
    own_write_ctx_ids: deque[str] = field(default_factory=_own_ctx_ring)
    # C.8f: Context id of the NEWEST successful setpoint write. The ring above
    # is shared with the mode/fan channels and holds 16 entries, so it cannot
    # tell "the settle of the command we are judging" from "a late echo of a
    # superseded one" — the clamp classification needs exactly that. Transient
    # (process-local ids, like the echo stamps).
    last_sp_ctx_id: str | None = None
    # C.8f: the value we actually COMMANDED, for the convergence watchdog only.
    # ``last_written_sp`` above is the ADOPTION baseline and deliberately
    # follows the device's settle (``rebaseline_own_echo``) so an echo/clamp
    # is never re-read as a manual hold — which makes it useless for judging
    # convergence: a clamped device would read as "converged" the moment the
    # baseline moved onto its clamp. This one is stamped ONLY by the commit,
    # never re-baselined. Transient like the other write anchors.
    last_cmd_sp: float | None = None
    # M2 (ADR folgt): the COMMAND EPISODE anchor — stamped only when
    # ``last_cmd_sp`` actually CHANGES, never by an identical re-assert.
    # ``last_sp_write_ts`` above marks the last physical write and re-arms the
    # adoption echo window every tick, which is why it cannot mark the episode:
    # with a 60 s re-assert against a 120 s window, ``stable_offset`` would be
    # unreachable forever. Transient like the other write anchors — after a
    # restart the episode starts fresh, which costs exactly one write per zone
    # and is the honest answer, because the device state is not guaranteed
    # across a restart either.
    cmd_episode_ts: float | None = None
    # Diagnostics: identical re-asserts M2 did not send. Silence must be
    # countable, or "writes less" and "stopped regulating" look the same.
    reasserts_suppressed: int = 0
    # Phase 2a (M5): the last physical mode DISPATCH. ``last_hvac_cmd_ts``
    # above moves only on a real mode CHANGE — it arms the mode echo window,
    # and re-arming it on every identical re-nudge would block mode adoption
    # forever — so it cannot clock the mode rate limit. Same split as
    # ``last_sp_write_ts`` (physical write) against ``cmd_episode_ts`` (command
    # change), mirrored onto the mode channel. Transient like the other stamps.
    last_mode_nudge_ts: float | None = None
    # Diagnostics: identical re-nudges the M5 rate limit did not send — the
    # mode counterpart of ``reasserts_suppressed``, reset by a real mode
    # change. Throttled silence stays countable for the same reason.
    mode_reasserts_suppressed: int = 0


@dataclass(slots=True)
class ActuatorRuntime:
    """Last actuator write results and the external-temperature feed anchor.

    Persisted: ``has_actuated`` (the teardown-park gate) plus the P1.4
    calibration ownership pair ``cal_baseline``/``cal_entity`` (D3 — the
    found offset and the entity it must be restored to must survive a
    restart, or the handoff would have nothing to give back); the write/feed
    anchors and the calibration evidence anchors are transient success-state
    rebuilt by the next tick's commit (the anchors deliberately so: their
    absence after a restart IS the resume-quarantine trigger, D4).
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"has_actuated", "cal_baseline", "cal_entity"}
    )

    last_target: float | None = None
    last_written_mode: str | None = None
    # True once any setpoint/mode write SUCCEEDED this run; gates the teardown
    # park so a zone that never actuated is not "parked".
    has_actuated: bool = False
    last_fed: float | None = None
    last_fed_ts: float = 0.0  # external-feed keep-alive (monotonic)
    # --- TRV offset calibration (P1.4, ADR-0015 / D3-D4) -------------------
    # PERSISTED ownership pair. Stamped ONCE by the cal_write commit fold on
    # the FIRST successful write (from pre_write_value / entity_id); consumed
    # by the handoff automaton (segment H) and the P1.5 lifecycle restores;
    # cleared ONLY by the state-confirmed observe_calibration_restore fold
    # (or the P1.5 lifecycle restores after confirmed success).
    cal_baseline: float | None = None
    cal_entity: str | None = None
    # Transient evidence anchors (never persisted — see class docstring).
    # last_cal_value: stamped by the cal_write commit (success) OR the resume
    # quarantine fold; consumed by the evidence gate (convergence).
    last_cal_value: float | None = None
    # last_cal_write_ts (monotonic): stamped by the cal_write commit
    # (success); consumed by the due gate and the D4 divergence predicate.
    last_cal_write_ts: float | None = None
    # last_cal_dispatch_wall_ts (UTC): stamped by the cal_write commit
    # (success, from dispatch_wall_ts) OR the resume quarantine fold;
    # consumed by the evidence gate ("report after dispatch/resume").
    last_cal_dispatch_wall_ts: float | None = None
    # last_cal_restore_ts (monotonic): stamped by the cal_restore commit
    # (success = dispatch, F15); consumed by the restore redispatch throttle.
    last_cal_restore_ts: float | None = None
    # --- Phase 2a: sensor-source handback backoff -------------------------
    # last_handback_ts (monotonic, transient): the last ADR-0029 release
    # dispatch. The release is due on EVERY tick of a room-sensor outage, so a
    # TRV that reverts its own select — a documented SONOFF TRVZB behaviour —
    # would be written once a minute for the length of the outage. First
    # attempt immediate, then bounded; see
    # ``safety.sensor_watchdog.sensor_source_handback_target``.
    last_handback_ts: float | None = None
    # --- Phase 2a: per-channel write census -------------------------------
    # Cumulative successful DISPATCHES per channel since this process started
    # (transient by design: a restart is a visible discontinuity, and a
    # persisted counter would blur the before/after of a tuning change).
    # Folded by the commit in ``ZoneRuntime.commit_execution`` — one place,
    # keyed by ``effect_id``, so a counter cannot drift from the write it
    # counts. They exist to make the NEXT decision measurable: the setpoint fix
    # was defensible because 1440/day were measured before a line of code fell,
    # and the remaining channels have no such number yet. Read by the
    # diagnostics dump only; deliberately NOT in the ADR-0016 attribute
    # contract.
    setpoint_writes: int = 0
    mode_writes: int = 0
    external_temp_writes: int = 0
    calibration_writes: int = 0
    select_writes: int = 0
    # A SUBSET of ``external_temp_writes``: the feeds a moved value triggered.
    # The gate is an OR of "value moved" and "keep-alive elapsed" and every
    # write resets the keep-alive clock, so the two triggers absorb each other
    # and a single counter cannot say which one carries the traffic. Without
    # that split neither ``EXTERNAL_FEED_DEADBAND_K`` nor
    # ``EXTERNAL_FEED_KEEPALIVE_S`` can be changed against a number, which
    # ADR-0073 §1.6 requires. Keep-alive share = total - this.
    external_temp_writes_deadband: int = 0


@dataclass(slots=True)
class LearningRuntime:
    """Thermal models and their observation anchors (EKF, ADR-0002/0024).

    Persisted: the models — ``ekf``, ``trm_tracker`` (storage key ``trm``),
    ``seasonless``, ``ref_offset``, ``tau_settle``.  The monotonic anchors are
    transient by construction, and ``pi`` is deliberately NOT persisted: its
    accumulator is cross-tick runtime state only.
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"ekf", "trm_tracker", "seasonless", "ref_offset", "tau_settle"}
    )

    ekf: ThermalEKF = field(default_factory=ThermalEKF)
    trm_tracker: RunningMeanTracker = field(default_factory=RunningMeanTracker)
    seasonless: SeasonlessRate = field(default_factory=SeasonlessRate)
    prev_room: float | None = None
    prev_room_mono: float | None = None
    # anti-quantization anchor for the seasonless heat-up rate (ADR-0004/0009)
    heatup_acc: HeatupAccumulator = field(default_factory=HeatupAccumulator)
    last_mono: float | None = None
    last_u_h: float = 0.0
    last_u_c: float = 0.0
    last_q_solar: float = 0.0
    ref_offset: OffsetEstimate | None = None  # ADR-0056 actuator<->room
    ref_last_mono: float | None = None  # real dt for the offset EWMA
    tau_settle: TauSettle | None = None  # settle-based tau-confidence
    tau_last_mono: float | None = None  # real dt for the tau settle EWMA
    pi: PiCompensator = field(default_factory=PiCompensator)


@dataclass(slots=True)
class WindowRuntime:
    """Window-open detection state: sensor latch + sensorless slope detector.

    Persisted: only the ``window_auto`` model (ADR-0041).  ``window_open_since``
    is a monotonic stamp and must NEVER be persisted — it resets on restart by
    design.
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset({"window_auto"})

    window_auto: WindowAutoState = field(default_factory=WindowAutoState)
    was_cooling: bool = False  # last tick cooled -> gate the window slope
    wa_ref_room: float | None = None  # last distinct-move reference
    wa_ref_mono: float | None = None
    wa_prev_mono: float | None = None  # last tick, for the minutes_open dt
    # Adaptive open threshold [degC/h], re-derived each tick from the learned
    # natural cooling rate (ADR-0041).
    wa_open_threshold: float = _DEFAULT_WA_OPEN_THRESHOLD
    last_window_open: bool = False  # cached for the stats snapshot
    # Monotonic stamp of the current open episode's rising edge; gates the
    # mould write-floor for its first WINDOW_MOULD_SUPPRESS_S.
    window_open_since: float | None = None
    # Per-contact outage start [monotonic] for the repair delay (#9).
    contact_unavailable_since: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class PresenceRuntime:
    """Presence flip tracking and room-absence anchor (ADR-0058).

    Fully transient (no presence keys are persisted): a restart deliberately
    resumes as "present".
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset()

    prev_home: bool | None = None  # house-gate flip tracking
    last_presence_level: str = "comfort"  # cached for the stats snapshot
    # WALL-clock epoch (``dt_util.utcnow()``), unlike the monotonic anchors
    # elsewhere in this module; transient — a restart resumes as present.
    room_absent_since: float | None = None


@dataclass(slots=True)
class HumidityRuntime:
    """Long-lived humidity state; the dry decision itself runs live per tick.

    Persisted: ``dry_active``, ``vent_comfort_latch``, ``surface_rh_mean``,
    ``mould_index``, ``mould_wet_hours`` and ``mould_dry_hours`` — the two
    hysteresis latches must survive a restart between their thresholds, the
    ~48 h surface-RH mean is days of wall history a reboot would otherwise
    discard, and the VTT mould dose (index + its wet/dry counters, ADR-0071)
    is a multi-day accumulation that a restart must not silently reset, plus
    its engage/release hysteresis carry ``mould_engaged`` (#17).
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "dry_active",
            "vent_comfort_latch",
            "surface_rh_mean",
            "mould_index",
            "mould_wet_hours",
            "mould_dry_hours",
            "mould_engaged",
            "vent_episode",
            "vent_episode_stats",
        }
    )

    dry_active: bool = False  # ADR-0050/0051 dry-active hysteresis latch
    # ADR-0066 humidity axis (advice-only): the comfort reason's hysteresis
    # latch (``moisture_out`` valid last tick, #15 D review) and the ~48 h
    # surface-RH EWMA (the mould CAUSE) — the mean must survive a restart or
    # every reboot forgets days of wall history.
    vent_comfort_latch: bool = False
    surface_rh_mean: float | None = None
    # #16: monotonic instant of the last sample folded into the mean.
    # Transient: a restart, an outage or a gap re-anchors instead of
    # integrating time nobody observed.
    surface_rh_mono: float | None = None
    # Monotonic start of a configured humidity sensor's outage; the
    # ``mould_protection_inactive`` repair waits UNAVAILABLE_REPORT_AFTER_S
    # like the other sensor reports, so a restart raises nothing. Transient.
    rh_unavailable_since: float | None = None
    # ADR-0066 B.5: previous advice-ACTION token for the emission edge.
    # Deliberately TRANSIENT (not persisted): "" after a restart makes the
    # edge re-announce a still-open episode (the notification survives the
    # reboot) and stay silent when settling into idle.
    vent_last_action: str = ""
    # ADR-0066 N2: the REASON that went with ``vent_last_action``. A few
    # reasons carry their own episode under the shared "close" token
    # (``mold_guard``), so the edge needs the pair. Transient for the same
    # reason as the action: after a restart the guard re-announces itself.
    vent_last_reason: str = ""
    # #15 B: the LEVEL that went with them, so warn -> alert refreshes the
    # notification. Transient like the pair.
    vent_last_level: str = ""
    # Rule 3t (free-cooling, v0.188.0): previous advice REASON — the dT
    # hysteresis anchor ("heat_out" holds the episode at the lower exit
    # edge). Deliberately TRANSIENT: a restart mid-episode re-applies the
    # entry threshold once, which at worst drops the advice briefly.
    vent_reason: str = ""
    # #24 review: the reason a ``discourage/thermal_floor`` held back last
    # tick — the hold anchor of the shown risk. Transient like ``vent_reason``.
    vent_blocked: str = ""
    # #15 E2 (ADR-0074 steps 4/5): the episode machine, run in SHADOW — its
    # state survives a restart (a cooldown must outlive a reboot), its field
    # counters too; the time anchor is transient (a restart ages nothing).
    vent_episode: EpisodeState = EpisodeState()
    vent_episode_stats: dict[str, int] = field(default_factory=dict)
    vent_episode_mono: float | None = None
    # ADR-0071 §4: VTT/Hukka&Viitanen mould-dose model (comfort/mould_risk.py
    # ``evaluate``). Persisted (multi-day dose, must survive a restart).
    # Warm start 1.0 mirrors ``comfort.mould_risk.WARM_START_INDEX`` — written
    # as a LITERAL, not imported: ``runtime/`` must never import from
    # ``comfort/`` (ADR-0005 layering). Warmstart 1.0 = "Keimung hat
    # irgendwann stattgefunden, kein sichtbares Wachstum" (VTT-Skala) -> ab
    # Tag 1 im responsiven k1-Zweig, ADR-0071 §4.
    mould_index: float = 1.0
    mould_wet_hours: float = 0.0
    mould_dry_hours: float = 0.0
    # Hysteresis carry: the engage verdict of the PREVIOUS tick, fed back into
    # ``evaluate(was_engaged=...)`` so an engaged floor holds down to
    # INDEX_RELEASE instead of flapping. Persisted since #17: between 1.5 and
    # 2.0 the index alone cannot tell whether the floor was engaged, and a
    # humidity outage keeps the carry instead of releasing it.
    mould_engaged: bool = False
    # #18: monotonic instant of the last dose step WITH humidity. Transient:
    # a restart, an outage or a gap re-anchors instead of booking time.
    mould_mono: float | None = None


@dataclass(slots=True)
class CompressorRuntime:
    """Compressor lifecycle fold and the derived dynamics profile (ADR-0046).

    Persisted: ``multi_lifecycle`` (wall-clock run-state) so anti-short-cycle
    timers survive a restart; ``dynamics`` is derived from the actuator each
    tick (ADR-0052) and therefore transient.
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset({"multi_lifecycle"})

    multi_lifecycle: DeviceLifecycle = field(default_factory=DeviceLifecycle)
    dynamics: DeviceDynamics = DeviceDynamics.SLOW_HYDRONIC


@dataclass(slots=True)
class SafetyRuntime:
    """Domain safety state that feeds regulation and learning gates.

    Fully transient (no safety keys are persisted): failure detection and
    unavailability re-arm from live observations after a restart.
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset()

    failure: HeatingFailureDetector = field(default_factory=HeatingFailureDetector)
    # Previous tick's failure verdict — latched so the learn gate can pause EKF
    # learning during a boiler-off/valve-open episode.
    prev_heating_failed: bool = False
    unavailable_since: float | None = None  # sustained sensor-loss anchor [monotonic]
    # Review C.8: write-convergence watchdog (re-assert/re-nudge counters).
    # Transient like the failure detector — re-arms from live observations.
    convergence: WriteConvergenceWatchdog = field(
        default_factory=WriteConvergenceWatchdog
    )
    # Review C.8: cooling pendant to ``failure``/``prev_heating_failed`` —
    # same transiency, same previous-tick learn-gate latch (beta_c).
    cooling_failure: CoolingFailureDetector = field(
        default_factory=CoolingFailureDetector
    )
    prev_cooling_failed: bool = False


@dataclass(slots=True)
class DiagnosticsRuntime:
    """Long-lived diagnostic accumulators (ADR-0044/0045/0055).

    Persisted: the stats objects ``outcome_stats``, ``regq`` (storage key
    ``regulation_quality``), ``hdh`` (storage key ``hdh_savings``) and the
    ADR-0069 U2 ``comfort_activation`` lifecycle.  The dt anchors, the open
    scoring session and the warn-once latches are transient.
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"outcome_stats", "regq", "hdh", "comfort_activation"}
    )

    outcome_stats: OutcomeStats = field(default_factory=OutcomeStats)
    regq: RegulationQuality = field(default_factory=RegulationQuality)
    # ADR-0069 U2: persisted tier-2 activation lifecycle (latch, qualified
    # dwell, baseline + signature). Documented ownership boundary: it lives
    # HERE next to the quality metrics it consumes (regq) — long-lived
    # release state, neither a diagnostic accumulator nor an anti-chatter
    # latch; PipelineLatches is explicitly forbidden (ADR-0069 Rev. 4).
    comfort_activation: ComfortActivation = field(default_factory=ComfortActivation)
    ca_last_mono: float | None = None  # real dt for the CA metric
    # ADR-0055 N1: own elapsed anchor for the time-weighted PPD fold — PMV
    # validity and the CA fairness mask diverge, so the PPD clock is separate.
    ppd_last_mono: float | None = None
    outcome_session: OutcomeSession = field(default_factory=OutcomeSession)
    hdh_last_mono: float | None = None  # real dt for HDH/outcome obs
    hdh: HdhSavings = field(default_factory=HdhSavings)
    # Warn once per run, not per tick — one latch per climate-band boundary
    # (the live humidity decision and the pure shadow composition each own
    # one, ADR-0065).
    hum_shadow_warned: bool = False
    climate_shadow_warned: bool = False
    # ADR-0054 Nachtrag V1: today's forecast daily mean for the clo blend,
    # latched once per local day.  Deliberately TRANSIENT: the first tick
    # after a restart recomputes it from the forecast cache.
    clo_forecast_key: str | None = None
    clo_forecast_day: float | None = None
    # ADR-0060 §2: hysteresis anchor of the season-mode advisory — transient
    # (T_rm re-raises the hint after a restart when still clearly beyond the
    # threshold; inside the hysteresis band it simply clears).  The §3 season
    # GATE does NOT depend on this anchor: it floors on the persisted
    # ``UserControlState.season_hint_last_active_ts`` and survives restarts.
    season_hint_prev: str | None = None
    # ADR-0067 #4: which suggestion family currently holds the emission slot
    # ("override"/"clo") - transient; after a restart a fresh tie resolves to
    # the override family (documented edge).
    pending_suggestion_family: str | None = None
    # ADR-0068 U6: last fan-first FSM reason (diagnosis key; transient).
    fan_first_reason: str = "disabled"
    # ADR-0069 U7/U8: elapsed anchor of the tier-2 activation step.
    tier2_last_mono: float | None = None
    # ADR-0069 Nachtrag N1: which tier-2 feature grew qualified dwell this
    # tick ("fan_ce"/"pmv_offset"/"") — display-only maturing progress for
    # the card; transient (recomputed every tick, worst case one tick of
    # "paused" after a restart).
    tier2_dwelling: str = ""
    # P1.4 calibration display latches (transient diagnosis keys like
    # fan_first_reason above, but with a different WRITER: the verdicts
    # travel in the typed stage results and the SEQUENCER stamps the
    # latches, keeping the calibration stages report-pure). cal_diverged is
    # the D4 divergence predicate, cal_handoff_pending the D3 handoff
    # block; both feed the report phase, never a control input.
    cal_diverged: bool = False
    cal_handoff_pending: bool = False


@dataclass(slots=True)
class PipelineLatches:
    """Transient anti-chatter latches carried tick-to-tick by the pipeline.

    Never persisted (they re-latch within one tick).  Deliberately WITHOUT the
    tick budget: ``_tick_budget`` is a coordinator/adapter metric (wall time
    incl. I/O), not domain state.
    """

    PERSISTED_FIELDS: ClassVar[frozenset[str]] = frozenset()

    # ADR-0025/0034: prior tick's engage state so the planner holds
    # preheat/coast until the room crosses target instead of flapping.
    was_preheating: bool = False
    was_coasting: bool = False
    cool_sp_eff_prev: float | None = None  # ADR-0051 rate-limit anchor
    # ADR-0068 U6: the fan-first FSM state — transient multi-tick control
    # memory (restart -> idle is safe and documented in the FSM).
    fan_first: FanFirstState = field(default_factory=FanFirstState)
    # ADR-0069 U7/U8: next-tick comfort-solver inputs, produced by the tier-2
    # activation step in the outcome stage (previous-tick semantics like
    # cool_sp_eff_prev; transient — a restart rebuilds them within one tick).
    fan_ce_credit_k: float = 0.0
    pmv_offset_k: float = 0.0
