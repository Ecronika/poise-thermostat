"""Owner of the zone's long-lived domain state.

``ZoneRuntime`` owns the eleven typed state groups of ``runtime.state`` plus
the injectable monotonic clock. The coordinator constructs exactly one
``ZoneRuntime`` per zone and exposes it read-only as ``coord.runtime``, so
tests and internal readers reach every field as
``coord.runtime.<group>.<field>`` while ownership stays explicit.

The runtime also owns the tick stages (delegating to their implementations
in ``control/pipeline_prepare.py``, ``control/pipeline_actuate.py`` and
``control/pipeline_finalize.py``), ``commit_execution`` (incl. the ``EndHold``
teardown and the ``mark_actuated`` flip), and ``restore(decoded)`` — the
decoded-store application plus the deferred domain hooks (echo-window
re-stamping via the owned clock, hold-expiry normalisation with the schedule
injected as a callable, and the EKF cold-start seeding as its own
bootstrap-positioned hook). This class stays free of Home Assistant imports,
reader/executor access and any I/O throughout; stages with positioned
reads/awaits/logging live in ``ha/tick_orchestrator.py`` and reach this state
through the injected runtime.

``dirty`` is the documented exception: the persistence-meta flag is
adapter-shaped, but ``commit_execution``/``teardown_hold``/``mark_actuated``
and the observe stage mutate it as part of their bodies — so the flag
lives here and the adapter's ``_maybe_save`` reads it as ``runtime.dirty``.

The ``clock`` attribute is deliberately a plain, replaceable reference:
integration tests swap ``coord.runtime.clock`` for a fake AFTER setup, and
the ``_ReaderClock`` forwarder hands ``InputReader``/``ForecastProvider`` a
live view, so every reader follows the same instance.

``climate_mode`` is Store-owned user intent: the config entry's options/data
value seeds only the very first start, so the coordinator injects that seed at
construction instead of relying on the dataclass default ``"auto"``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from ..clock import Clock
from ..const import EXTERNAL_FEED_DEADBAND_K, SETPOINT_ADOPT_ECHO_WINDOW_S
from ..control import external_override as _external_override
from ..control import override_runtime as _override_runtime
from ..control import pipeline_actuate as _actuate
from ..control import pipeline_finalize as _finalize
from ..control import pipeline_prepare as _prepare
from ..control.override import resolve_hold_expiry
from ..control.tick_resolve import should_write as _should_write
from .state import (
    ActuatorRuntime,
    CompressorRuntime,
    DiagnosticsRuntime,
    ExternalOverrideRuntime,
    HumidityRuntime,
    LearningRuntime,
    PipelineLatches,
    PresenceRuntime,
    SafetyRuntime,
    UserControlState,
    WindowRuntime,
)
from .tick_result import (
    CommitResult,
    EndHold,
    OverrideEnded,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Sequence

    from ..comfort.dual_setpoint import ComfortDecision
    from ..comfort.en16798 import Category
    from ..comfort.schedule import ComfortSchedule
    from ..control.dynamics import DeviceDynamics
    from ..control.mpc import MpcParams
    from ..control.window_auto import WindowAutoConfig
    from ..persistence.codec import DecodedPersistence
    from .tick_inputs import TickInputs
    from .tick_result import (
        ActuatorPlan,
        ClimateBandResult,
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
        PostExecutionAction,
        PreparedState,
        PresenceLevelResult,
        SafetyFloorsResult,
        ScheduleGateResult,
        SchedulePresenceResult,
        SetpointObservation,
        WriteTargetResult,
    )


# Phase 2a: effect id -> the ``ActuatorRuntime`` counter it feeds. Five
# channels, because five things write to a battery device and only one of them
# had a number before this table existed. Three ids share the setpoint channel
# and three the mode channel: the rescue and safe-state paths write the same
# physical registers as the regulation path, and a census that hid them would
# understate exactly the situations (outage, frost) where the writes pile up.
# ``fan_write`` is absent on purpose — not a thermal write, not one of the five.
_WRITE_CHANNELS: Final[dict[str, str]] = {
    "setpoint_write": "setpoint_writes",
    "rescue_write": "setpoint_writes",
    "safe_setpoint": "setpoint_writes",
    "mode_nudge": "mode_writes",
    "rescue_nudge": "mode_writes",
    "safe_mode": "mode_writes",
    "ext_feed": "external_temp_writes",
    "cal_write": "calibration_writes",
    "cal_restore": "calibration_writes",
    "ext_select": "select_writes",
}


class ZoneRuntime:
    """The zone's domain-state root: eleven state groups + the clock."""

    __slots__ = (
        "clock",
        "dirty",
        "user",
        "external",
        "actuator",
        "learning",
        "window",
        "presence",
        "humidity",
        "compressor",
        "safety",
        "diagnostics",
        "latches",
    )

    def __init__(self, clock: Clock, *, climate_mode: str = "auto") -> None:
        self.clock: Clock = clock
        # Persistence-meta dirty flag — see module docstring; seeded False.
        self.dirty: bool = False
        # Store-owned user intention (enable/preset/holds/Boost, ADR-0059);
        # ``climate_mode`` seeded from the entry, never the default.
        self.user = UserControlState(climate_mode=climate_mode)
        # Echo-/adoption baselines, ONE object.
        self.external = ExternalOverrideRuntime()
        # Last actuator write results + external-feed anchor.
        self.actuator = ActuatorRuntime()
        # Thermal models and observation anchors (EKF, ADR-0002/0024).
        self.learning = LearningRuntime()
        # Window-open latch + sensorless slope detector (ADR-0041).
        self.window = WindowRuntime()
        # Presence flip tracking + room-absence anchor (ADR-0058).
        self.presence = PresenceRuntime()
        # Dry/vent hysteresis latches + surface-RH mean (ADR-0050/0066).
        self.humidity = HumidityRuntime()
        # Compressor lifecycle fold + derived dynamics profile (ADR-0046).
        self.compressor = CompressorRuntime()
        # Failure detector / prev-fail latch / sustained-unavailability anchor.
        self.safety = SafetyRuntime()
        # Long-lived diagnostic accumulators (ADR-0044/0045/0055).
        self.diagnostics = DiagnosticsRuntime()
        # Transient anti-chatter latches (preheat/coast/cool-raise).
        self.latches = PipelineLatches()

    # ------------------------------------------------------------------
    # Commit path
    # ------------------------------------------------------------------

    def teardown_hold(self, reason: str) -> OverrideEnded:
        """Clear the hold state WITHOUT firing the bus event.

        The state teardown half of the coordinator's ``_end_hold``:
        ``commit_execution``'s ``EndHold`` post-action must mutate the hold
        state but leave the ``poise_override_ended`` firing to the adapter (via
        ``CommitResult.events``, AFTER the commit returns and BEFORE the
        ``_maybe_save`` checkpoint). Every other hold end keeps using
        ``_end_hold`` (teardown + immediate fire, unchanged).

        The field teardown is the ONE pure implementation in
        ``control.override_runtime.end_hold`` (same fields, same order); this
        method keeps translating its ``CommandResult`` into the runtime dirty
        flag for the commit/teardown path.
        """
        result = _override_runtime.end_hold(self.user, reason)
        if result.dirty:
            self.dirty = True
        return result.events[0]

    def mark_actuated(self) -> None:
        """Set the teardown-park gate, persisting the flip.

        A bare ``has_actuated = True`` never set ``dirty``, so a restart
        shortly after the FIRST actuation of a run (e.g. mid a sensor outage,
        where the periodic 30-tick save is not running either) could still
        restore ``has_actuated=False`` — teardown then would not park an
        actuator Poise had, in fact, already commanded. Only the first flip
        needs to persist; repeating it is a harmless no-op write skip.
        """
        if not self.actuator.has_actuated:
            self.dirty = True
        self.actuator.has_actuated = True

    def observe_calibration_restore(
        self, *, reported: float, step: float, restore_target: float
    ) -> bool:
        """State-confirmed calibration ownership handoff (D3) — pure pre-I/O
        fold (precedent: the convergence observe folds).

        Compares the device's REPORTED offset against the actually written
        ``restore_target`` (± half a grid step): a baseline that was clipped
        onto a shrunken entity grid would otherwise never confirm (plan
        review Rev. 2.2 point 6). On confirmation the whole calibration
        ownership — baseline, entity and every evidence anchor — is cleared
        and the flip persisted; only then may a successor compensation path
        take over. Returns True when no ownership stands (nothing to hand
        off) or the handoff just confirmed; False while the device has not
        yet shown the restore target.
        """
        if self.actuator.cal_baseline is None:
            return True
        if abs(reported - restore_target) <= step / 2 + 1e-9:
            self.clear_calibration_ownership()
            return True
        return False

    def clear_calibration_ownership(self) -> None:
        """THE one clearing site for the calibration ownership (P1.5).

        Baseline, entity and every evidence anchor go together, and the flip
        persists (``dirty``). Exactly three callers: the state-confirmed
        pre-I/O fold :meth:`observe_calibration_restore`, the orphan-release
        fold :meth:`observe_calibration_orphaned` and the coordinator's
        lifecycle port ``async_prepare_actuator_handoff`` — a second clearing
        implementation would let the field sets drift.
        """
        self.actuator.cal_baseline = None
        self.actuator.cal_entity = None
        self.actuator.last_cal_value = None
        self.actuator.last_cal_write_ts = None
        self.actuator.last_cal_dispatch_wall_ts = None
        self.actuator.last_cal_restore_ts = None
        self.dirty = True  # persist the ownership clear

    def observe_calibration_resume(self, *, reported: float, wall_now: float) -> bool:
        """Restart quarantine (D4) — pure pre-I/O fold, second of the family.

        ``cal_baseline`` restored but ``last_cal_value`` gone means the
        transient evidence anchors were lost: the process is fresh. The
        REPORTED offset is adopted as the last command and the dispatch
        anchor set to "now" — this tick must not write, and accumulation
        resumes only once the actuator reports NEWER than this anchor
        (otherwise a stale ``current_temperature`` could compound the offset,
        e.g. −1.5 → −3.0). First-ever activation (baseline ``None``) is
        untouched: without a baseline there never was a Poise command to be
        stale against. Returns True while the quarantine engages (the caller
        ends the segment).
        """
        if (
            self.actuator.cal_baseline is None
            or self.actuator.last_cal_value is not None
        ):
            return False
        self.actuator.last_cal_value = reported
        self.actuator.last_cal_dispatch_wall_ts = wall_now
        return True

    def observe_calibration_orphaned(self, *, stored_entity_gone: bool) -> bool:
        """Identity-drift release (review 2026-08-26) — pure pre-I/O fold,
        third of the calibration observe family.

        Ownership pinned to a STORED entity that is structurally gone while
        discovery resolves a different one (rename/re-create across a
        reload): there is nothing the old offset still acts on and nothing a
        handoff could restore against, so keeping the pin would brick the
        feature on this zone forever — the identity gate blocks every write
        and the first-write re-stamping never runs. The caller (segment W)
        owns the tri-state read and passes the observation; THIS fold owns
        the release through the one clearing site, persisted via ``dirty``,
        so the next tick's first write re-owns the discovered entity.
        Returns True exactly when a standing ownership was just released
        (the caller logs the evidence trail then); no ownership or a
        still-existing stored entity releases nothing.
        """
        if self.actuator.cal_baseline is None or not stored_entity_gone:
            return False
        self.clear_calibration_ownership()
        return True

    def commit_execution(
        self,
        report: ExecutionReport,
        # Sequence (not an inline variadic tuple) on purpose: an ellipsis in
        # the def signature would match the coverage exclude regex ``\.\.\.``
        # (meant for protocol stubs) and silently exclude this whole method
        # from a coverage gate. Callers pass ``TickPlan.post_actions``
        # (a tuple) unchanged.
        post_actions: Sequence[PostExecutionAction] = (),
        *,
        now: float | None = None,
    ) -> CommitResult:
        """Fold an ordered ``ExecutionReport`` into the domain state.

        The one place that mutates domain state after I/O. It folds STRICTLY
        in actual call order (``for execution in report.executions`` — never
        grouped by effect type), then applies the ordered ``post_actions``.
        ``now`` is the tick's monotonic instant (``inputs.now_mono``) for the
        timestamp stamps; commits without a timestamp stamp may omit it.

        Attempt vs. success: attempt state (``pre_write_sp``, context-id
        registration) commits even when the dispatch threw; success state
        (baselines, ``has_actuated`` + dirty) only on ``success`` — which means
        "dispatched without a synchronous exception" (``blocking=False``),
        never device-side confirmation. The ADAPTER fires
        ``CommitResult.events`` on the bus AFTER this returns (and before the
        ``_maybe_save`` checkpoint); boundary logging already happened inside
        the executor sequences.
        """
        for execution in report.executions:
            effect_id = execution.effect_id
            # Phase 2a: the per-channel write census, folded ONCE for every
            # effect instead of per branch — a counter that lives next to the
            # rule it counts cannot drift from it. Success semantics are the
            # commit's own (dispatched without a synchronous exception), so
            # the census counts what Poise SENT, which is what a battery pays
            # for. ``fan_write`` has no channel on purpose: it is not one of
            # the five the write-economy plan named and not a thermal write.
            if execution.success:
                _channel = _WRITE_CHANNELS.get(effect_id)
                if _channel is not None:
                    setattr(
                        self.actuator,
                        _channel,
                        getattr(self.actuator, _channel) + 1,
                    )
            if effect_id == "mode_nudge":
                # Attempt state: the context id is created before the dispatch
                # and registers even when the call threw.
                if execution.attempted and execution.context_id is not None:
                    self.external.own_write_ctx_ids.append(execution.context_id)
                if execution.success:
                    if now is None:
                        raise ValueError("mode_nudge commit needs now=")
                    # Mode echo baseline; re-arm the echo window only on a real
                    # mode CHANGE (dispatch-time evaluation).
                    if execution.mode_changed:
                        self.external.last_hvac_cmd_ts = now
                        # A real change ends the re-nudge run, exactly as a
                        # changed command ends the setpoint episode below.
                        self.external.mode_reasserts_suppressed = 0
                    # Phase 2a (M5): the rate limit's clock — stamped by EVERY
                    # dispatch, changed or not. The echo-window stamp above
                    # cannot serve: it stands still across identical re-nudges
                    # on purpose, so the limit would expire once and then never
                    # again. ``now`` is therefore required for every mode
                    # nudge commit, not just a changing one.
                    self.external.last_mode_nudge_ts = now
                    self.external.last_commanded_hvac = execution.commanded_mode
            elif effect_id == "setpoint_write":
                if execution.attempted:
                    # The attempt stamp + context-id registration survive a
                    # failed dispatch.
                    self.external.pre_write_sp = execution.pre_write_value
                    if execution.context_id is not None:
                        self.external.own_write_ctx_ids.append(execution.context_id)
                if execution.success:
                    if now is None:
                        raise ValueError("setpoint_write commit needs now=")
                    self.actuator.last_written_mode = execution.commanded_mode
                    self.external.last_sp_write_ts = now
                    # Echo baseline: the SNAPPED value, never raw wire.
                    self.external.last_written_sp = execution.commanded_value
                    # C.8f: the watchdog's own baseline — the value we
                    # COMMANDED (never re-baselined onto a device settle) plus
                    # this write's context, so the clamp judgement can tell
                    # this command's settle from a late echo of a superseded
                    # one (the ctx ring is shared with mode/fan writes).
                    # M2: the episode anchor moves ONLY on a real command
                    # change. An identical re-assert re-stamps the write time
                    # above but must leave the episode intact, or the settle of
                    # one logical command is never observable.
                    # ``or cmd_episode_ts is None`` is the other half of the
                    # same rule: a write that BEGINS an episode stamps it. An
                    # actuator dropout clears the anchor (observe stage), and
                    # the command in force after the recovery write is often
                    # the identical value — without this clause no episode
                    # would ever start again and the re-assert loop would be
                    # back, this time unbounded.
                    if (
                        self.external.last_cmd_sp != execution.commanded_value
                        or self.external.cmd_episode_ts is None
                    ):
                        self.external.cmd_episode_ts = now
                        self.external.reasserts_suppressed = 0
                    self.external.last_cmd_sp = execution.commanded_value
                    self.external.last_sp_ctx_id = execution.context_id
                    self.mark_actuated()  # persist the first-actuation flip
            elif effect_id == "ext_select":
                # No domain stamp: the select's success only gates the feed
                # INSIDE the executor sequence (switched flag, ADR-0029).
                pass
            elif effect_id == "ext_feed":
                if execution.success:
                    if now is None:
                        raise ValueError("ext_feed commit needs now=")
                    # Which of the two OR-branches earned this write, decided
                    # here rather than carried across the phases: the same
                    # predicate on the same two values, still unstamped. A
                    # reason handed down from the plan would be a second copy
                    # of the gate, free to disagree with it.
                    #
                    # ``commanded_value`` is optional across the whole effect
                    # vocabulary (``ext_select`` carries none), so the feed
                    # value is narrowed rather than asserted. A valueless feed
                    # is not silently mis-filed as keep-alive either: the
                    # executor emits this effect only inside its
                    # ``feed_value is not None`` branch, so the case does not
                    # arise, and if it ever did the write would be missing its
                    # subject entirely.
                    fed = execution.commanded_value
                    if fed is not None and _should_write(
                        self.actuator.last_fed,
                        fed,
                        mode_changed=False,
                        deadband=EXTERNAL_FEED_DEADBAND_K,
                    ):
                        self.actuator.external_temp_writes_deadband += 1
                    self.actuator.last_fed = fed
                    self.actuator.last_fed_ts = now
            elif effect_id == "rescue_nudge":
                if execution.success:
                    if now is None:
                        raise ValueError("rescue_nudge commit needs now=")
                    # Our own safety mode, never a user change. Unlike the tick
                    # mode_nudge the ts stamp is UNCONDITIONAL (not
                    # mode-change-gated; own effect id on purpose).
                    self.external.last_commanded_hvac = execution.commanded_mode
                    self.external.last_hvac_cmd_ts = now
            elif effect_id == "rescue_write":
                if execution.success:
                    # The frost floor is our own value, not user intent.
                    self.external.last_written_sp = None
                    # C.8f: the rescue path is not judged for convergence
                    # (the orchestrator resets the episode there anyway) —
                    # drop the command baseline with the echo baseline.
                    self.external.last_cmd_sp = None
                    self.external.last_sp_ctx_id = None
                    self.mark_actuated()  # persist the first-actuation flip
            elif effect_id == "safe_mode":
                if execution.success:
                    self.actuator.last_written_mode = execution.commanded_mode
                    # Our own safe-state mode is never a user change.
                    self.external.last_commanded_hvac = execution.commanded_mode
            elif effect_id == "safe_setpoint":
                if execution.success:
                    self.actuator.last_target = execution.commanded_value
                    # Never re-read our own safe floor as a user hold.
                    self.external.last_written_sp = None
                    # C.8f: same reasoning as ``rescue_write`` — the safe
                    # state is not a regulation command to judge.
                    self.external.last_cmd_sp = None
                    self.external.last_sp_ctx_id = None
                    self.mark_actuated()  # persist the first-actuation flip
            elif effect_id == "fan_write":
                # ADR-0068 U3: attempt state — the context id registers even
                # when the dispatch threw, so the fan echo reads as our own.
                if execution.attempted and execution.context_id is not None:
                    self.external.own_write_ctx_ids.append(execution.context_id)
                if execution.success:
                    # Re-arm the fan echo window only on a real stage CHANGE
                    # (dispatch-time evaluation, mirrors the mode nudge). A
                    # fan stage is not a thermal actuation: no mark_actuated.
                    if execution.fan_changed:
                        if now is None:
                            raise ValueError("fan_write commit needs now=")
                        self.external.last_fan_cmd_ts = now
                    self.external.last_commanded_fan = execution.commanded_mode
            elif effect_id == "cal_write":
                if execution.success:
                    if now is None:
                        raise ValueError("cal_write commit needs now=")
                    if self.actuator.cal_baseline is None:
                        # FIRST successful write: the offset the device
                        # reported just before it becomes the persisted D3
                        # baseline, the written entity the ownership anchor.
                        # Never overwritten by later writes — the baseline is
                        # the pre-Poise state, not a moving echo.
                        self.actuator.cal_baseline = execution.pre_write_value
                        self.actuator.cal_entity = execution.entity_id
                        self.dirty = True  # persist the ownership flip
                    self.actuator.last_cal_value = execution.commanded_value
                    self.actuator.last_cal_write_ts = now
                    self.actuator.last_cal_dispatch_wall_ts = execution.dispatch_wall_ts
                    # No has_actuated flip: an offset write is a sensor-side
                    # compensation, not a thermal actuation — the teardown
                    # park gate stays untouched (fan_write reasoning; the
                    # handoff automaton owns the calibration teardown, D3).
            elif effect_id == "cal_restore":
                if execution.success:
                    if now is None:
                        raise ValueError("cal_restore commit needs now=")
                    # ONLY the redispatch throttle. Ownership is cleared
                    # solely by the state-confirmed observe_calibration_restore
                    # fold (D3): success here is dispatch semantics (F15),
                    # never device adoption.
                    self.actuator.last_cal_restore_ts = now
            else:
                raise ValueError(f"commit_execution: unknown effect_id {effect_id!r}")
        events: list[OverrideEnded] = []
        for action in post_actions:
            if isinstance(action, EndHold):
                if action.require_success:
                    raise NotImplementedError(
                        "EndHold(require_success=True) has no defined "
                        "semantics; the only current post-action is the "
                        "frost-rescue EndHold with require_success=False"
                    )
                # Hold-state teardown WITHOUT the bus fire: the adapter fires
                # the returned OverrideEnded after the commit.
                events.append(self.teardown_hold(action.reason))
            else:
                raise ValueError(f"commit_execution: unknown post action {action!r}")
        return CommitResult(events=tuple(events))

    # ------------------------------------------------------------------
    # Restore path (codec + the deferred domain hooks)
    # ------------------------------------------------------------------

    def restore(
        self,
        decoded: DecodedPersistence,
        *,
        override_policy: str,
        override_timer_h: float,
        override_max_h: float,
        minutes_to_switchpoint: Callable[[], float | None],
    ) -> None:
        """Apply a decoded v1 store onto the live state groups.

        The codec owns the FORMAT (gates and per-key coercions); this method
        owns the DOMAIN restore semantics in order — user intent first, the
        echo-window re-stamping next to the adoption baselines, the expiry
        recompute against the CONFIG policy, the learned models last. Fields
        the codec decoded as its "leave alone" sentinel (``None`` for
        ``climate_mode``/``dry_active`` and the model fields) keep the fresh
        construction value in place.

        The config-owned hold policy/timers arrive as parameters and the
        switchpoint recompute takes the schedule lookup as an injected
        callable, evaluated ONLY under the exact recompute condition (the
        lookup reads the wall clock, which stays the adapter's business). The
        echo re-stamping uses the runtime's own clock.
        """
        user = decoded.user_state
        hold = decoded.override_lifecycle
        base = decoded.adoption_baselines
        self.user.enabled = user.enabled
        self.user.preset = user.preset
        self.user.override = hold.override
        # A restored manual mode-hold shares the setpoint hold lifecycle, so it
        # expires on real elapsed wall-clock time.
        self.user.mode_override = hold.mode_override
        # The hold's origin ("device"/"app" provenance) survives the restart
        # only while a hold actually lives (gated in the codec).
        self.user.override_reason = hold.override_reason
        # INVARIANT (B5, ADR-0059 §9): restore the adoption baseline UNGATED by
        # the hold — it describes the actuator, not the hold; without it the
        # first post-restart device change misclassifies as no_baseline and the
        # next write reverts it. Pinned by test_override_bootstrap_fixes.py.
        self.external.last_written_sp = base.last_written_sp
        self.external.prev_device_sp = base.prev_device_sp
        self.external.last_commanded_hvac = base.last_commanded_hvac
        self.external.prev_device_mode = base.prev_device_mode
        self.external.last_commanded_fan = base.last_commanded_fan  # ADR-0068
        self.external.prev_device_fan = base.prev_device_fan
        # INVARIANT (B5, ADR-0059 §9): monotonic echo windows are process-local
        # — stamp them stale on restore (only where a baseline exists) so no
        # echo reads as in-flight and the ADR-0052 §4 throttle input stays
        # honest.
        _stale = self.clock.monotonic() - SETPOINT_ADOPT_ECHO_WINDOW_S * 2.0
        if self.external.last_written_sp is not None:
            self.external.last_sp_write_ts = _stale
        if self.external.last_commanded_hvac is not None:
            self.external.last_hvac_cmd_ts = _stale
        if self.external.last_commanded_fan is not None:  # ADR-0068 U3
            self.external.last_fan_cmd_ts = _stale
        # The wall-clock hold + Boost lifecycle (ADR-0059; hold-gated in the
        # codec; ``override_requested`` carries the stricter setpoint-hold-only
        # gate there).
        self.user.override_set_wall = hold.override_set_wall
        self.user.override_requested = hold.override_requested
        # ``hold.override_policy`` (the stored copy) is decoded for
        # observability only and deliberately NOT applied -- it is a
        # config-entry OPTION already read by the shared parser; applying it
        # would silently revert a user's option change on every restart
        # (``codec.CONFIG_OWNED_KEYS``).
        self.user.override_expires_at = hold.override_expires_at
        self.user.override_expiry_is_switchpoint = hold.override_expiry_is_switchpoint
        # A hold persisted by a pre-ADR-0059 build (or one that otherwise lost
        # its expiry) restores with ``None`` -- not "permanent" but simply
        # never computed. Recompute it now the same way a fresh override-set
        # does (CONFIG policy + live schedule, never the store), so the hold
        # still expires on real elapsed time.
        if (
            hold.hold_active
            and self.user.override_expires_at is None
            and self.user.override_set_wall is not None
        ):
            self.user.override_expires_at = resolve_hold_expiry(
                policy=override_policy,
                set_at=self.user.override_set_wall,
                timer_h=override_timer_h,
                max_h=override_max_h,
                minutes_to_switchpoint=minutes_to_switchpoint(),
            )
        self.user.boost_prev_preset = hold.boost_prev_preset
        self.user.boost_expires_at = hold.boost_expires_at
        self.user.override_stats = hold.override_stats
        self.user.feedback_stats = hold.feedback_stats  # ADR-0067 F1
        self.user.suggestion_rejected_key = hold.suggestion_rejected_key  # L2
        self.user.suggestion_rejected_at = hold.suggestion_rejected_at
        self.user.clo_suggestion_rejected_key = hold.clo_suggestion_rejected_key
        self.user.clo_suggestion_rejected_at = hold.clo_suggestion_rejected_at
        self.user.season_hint_last_active_ts = hold.season_hint_last_active_ts  # §3
        self.user.window_bypass = user.window_bypass
        if user.climate_mode is not None:
            self.user.climate_mode = user.climate_mode
        # The actuation latch keeps the teardown-park gate across the restart.
        self.actuator.has_actuated = user.has_actuated
        # P1.4: the D3 calibration ownership pair survives the restart; the
        # transient evidence anchors deliberately do NOT — their absence with
        # a restored baseline is exactly what arms the resume quarantine
        # (observe_calibration_resume, D4) on the first tick.
        self.actuator.cal_baseline = user.cal_baseline
        self.actuator.cal_entity = user.cal_entity
        # Heavier learned models AFTER the user intent. ``None`` (key
        # absent/non-dict, or undecoded because the sequential model parse
        # stopped at an earlier key -- surfaced via ``decoded.model_error``)
        # keeps the fresh model from construction.
        learn = decoded.learning
        if learn.ekf is not None:
            self.learning.ekf = learn.ekf
        if learn.trm_tracker is not None:
            self.learning.trm_tracker = learn.trm_tracker
        if learn.seasonless is not None:
            self.learning.seasonless = learn.seasonless
        if learn.window_auto is not None:
            self.window.window_auto = learn.window_auto
        if learn.multi_lifecycle is not None:
            # ADR-0046: the wall-clock lifecycle keeps a compressor min-off
            # counting across a restart (future stamps were clamped against
            # the ``now_wall`` anchor injected into ``decode``).
            self.compressor.multi_lifecycle = learn.multi_lifecycle
        diag = decoded.diagnostics
        if diag.outcome_stats is not None:
            self.diagnostics.outcome_stats = diag.outcome_stats
        if diag.regq is not None:
            self.diagnostics.regq = diag.regq
        if diag.comfort_activation is not None:  # ADR-0069 U2
            self.diagnostics.comfort_activation = diag.comfort_activation
        if learn.ref_offset is not None:
            self.learning.ref_offset = learn.ref_offset
        if learn.tau_settle is not None:
            self.learning.tau_settle = learn.tau_settle
        if diag.hdh is not None:
            self.diagnostics.hdh = diag.hdh
        if diag.dry_active is not None:
            self.humidity.dry_active = diag.dry_active  # survive restart
        if diag.vent_comfort_latch is not None:
            self.humidity.vent_comfort_latch = (
                diag.vent_comfort_latch
            )  # ADR-0066 advice latch
        if diag.surface_rh_mean is not None:
            self.humidity.surface_rh_mean = diag.surface_rh_mean  # ~48 h EWMA
        # #17: the VTT dose (validated whole by the codec) and its carry.
        if diag.mould_index is not None:
            self.humidity.mould_index = diag.mould_index
        if diag.mould_wet_hours is not None:
            self.humidity.mould_wet_hours = diag.mould_wet_hours
        if diag.mould_dry_hours is not None:
            self.humidity.mould_dry_hours = diag.mould_dry_hours
        if diag.mould_engaged is not None:
            self.humidity.mould_engaged = diag.mould_engaged
        if diag.vent_episode is not None:  # #15 E2: a cooldown outlives a reboot
            self.humidity.vent_episode = diag.vent_episode
        if diag.vent_episode_stats is not None:
            self.humidity.vent_episode_stats = diag.vent_episode_stats

    def seed_ekf_cold_start(
        self,
        *,
        comfort_base: float,
        day_ordinal_fn: Callable[[], int],
    ) -> None:
        """Cold-start prior (ADR-0004): seed beta_h from the seasonless
        estimate only while the EKF has never observed heating (e.g. new
        season); once it learns from real heating it owns the parameter
        (never parallel).

        Run UNCONDITIONALLY after the restore boundary — also on the
        fresh/legacy/corrupt paths, so it is deliberately NOT folded into
        ``restore``. The calendar lookup arrives as a callable and is evaluated
        only under the exact seed condition.
        """
        if self.learning.ekf.n_heating == 0 and self.learning.seasonless.phase in (
            "learning",
            "mature",
        ):
            t_out = self.learning.seasonless.mean_outdoor
            if t_out is not None:
                prior = self.learning.seasonless.heat_rate_prior(
                    comfort_base, t_out, day_ordinal_fn()
                )
                if prior is not None:
                    self.learning.ekf.seed_beta_h(prior)

    # ------------------------------------------------------------------
    # Tick stages (implementations in control/pipeline_prepare.py,
    # control/pipeline_actuate.py and control/pipeline_finalize.py)
    # ------------------------------------------------------------------

    def stage_ingest(
        self,
        inputs: TickInputs,
        air: float,
        *,
        entry_id: str,
        temp_entity: str,
        actuator_entity: str,
        sched_entity: str | None,
        adaptive_mode_entity: str | None,
        fault_entity: str | None,
        battery_entity: str | None,
        is_frozen_fn: Callable[[float | None, float], bool],
        ingest_temperature_fn: Callable[..., Any],
    ) -> IngestResult:
        """Health flags + temperature/environment ingest."""
        return _prepare.stage_ingest(
            self,
            inputs,
            air,
            entry_id=entry_id,
            temp_entity=temp_entity,
            actuator_entity=actuator_entity,
            sched_entity=sched_entity,
            adaptive_mode_entity=adaptive_mode_entity,
            fault_entity=fault_entity,
            battery_entity=battery_entity,
            is_frozen_fn=is_frozen_fn,
            ingest_temperature_fn=ingest_temperature_fn,
        )

    def stage_observe(
        self,
        inputs: TickInputs,
        ing: IngestResult,
        *,
        entry_id: str,
        windows: Sequence[str],
        actuator_entity: str,
        window_auto_cfg: WindowAutoConfig,
        adaptive_cool_cfg: str | bool,
        dynamics_override: DeviceDynamics | None,
        effective_window_open_fn: Callable[..., bool],
        set_mpc_params: Callable[[MpcParams], None],
        logger: logging.Logger,
    ) -> ObservationResult:
        """Window signals, capability, dynamics retune, learn gate."""
        return _prepare.stage_observe(
            self,
            inputs,
            ing,
            entry_id=entry_id,
            windows=windows,
            actuator_entity=actuator_entity,
            window_auto_cfg=window_auto_cfg,
            adaptive_cool_cfg=adaptive_cool_cfg,
            dynamics_override=dynamics_override,
            effective_window_open_fn=effective_window_open_fn,
            set_mpc_params=set_mpc_params,
            logger=logger,
        )

    def stage_safety_floors(
        self,
        ing: IngestResult,
        *,
        entry_id: str,
        humidity_entity: str | None,
        report_loss: bool,
        psychro_dewpoint_fn: Callable[[float, float], float],
        mould_state: tuple[float, float, float],
        was_engaged: bool,
        dt_h: float,
    ) -> SafetyFloorsResult:
        """Mould floor + dewpoint cap from humidity.

        ADR-0071: the VTT dose model is PURE, so its state travels THROUGH the
        stage — the persisted counters and the previous engage verdict come in,
        the advanced values go out, and the glue (``ha/phase_prepare``) folds
        them back onto ``runtime.humidity``. This delegate only passes them on.
        """
        return _prepare.stage_safety_floors(
            ing,
            entry_id=entry_id,
            humidity_entity=humidity_entity,
            report_loss=report_loss,
            psychro_dewpoint_fn=psychro_dewpoint_fn,
            mould_state=mould_state,
            was_engaged=was_engaged,
            dt_h=dt_h,
        )

    def stage_schedule_gate(
        self,
        inputs: TickInputs,
        ing: IngestResult,
        obs: ObservationResult,
        *,
        schedule: ComfortSchedule,
        optimal_start: bool,
        optimal_stop: bool,
    ) -> ScheduleGateResult:
        """Schedule state + predictive decision."""
        return _prepare.stage_schedule_gate(
            self,
            inputs,
            ing,
            obs,
            schedule=schedule,
            optimal_start=optimal_start,
            optimal_stop=optimal_stop,
        )

    def stage_comfort_solve(
        self,
        ing: IngestResult,
        obs: ObservationResult,
        floors: SafetyFloorsResult,
        sp: SchedulePresenceResult,
        op: OperativeResult,
        lvl: PresenceLevelResult,
        *,
        category: Category,
        cool_min_outdoor: float,
        cool_lockout_enabled: bool,
        heat_max_outdoor: float,
        heat_lockout_enabled: bool,
        priority: float,
        cool_hard_cap: float,
        comfort_decide_fn: Callable[..., ComfortDecision],
        residential: bool = False,
    ) -> ComfortDecision:
        """The central comfort solver."""
        return _prepare.stage_comfort_solve(
            self,
            ing,
            obs,
            floors,
            sp,
            op,
            lvl,
            category=category,
            cool_min_outdoor=cool_min_outdoor,
            cool_lockout_enabled=cool_lockout_enabled,
            heat_max_outdoor=heat_max_outdoor,
            heat_lockout_enabled=heat_lockout_enabled,
            priority=priority,
            cool_hard_cap=cool_hard_cap,
            comfort_decide_fn=comfort_decide_fn,
            residential=residential,
        )

    def stage_intents(
        self,
        ing: IngestResult,
        obs: ObservationResult,
        wt: WriteTargetResult,
    ) -> IntentsResult:
        """Heat/cool intent + EKF drive latches (ADR-0024)."""
        return _prepare.stage_intents(self, ing, obs, wt)

    def stage_mode_resolution(
        self,
        ing: IngestResult,
        obs: ObservationResult,
        op: OperativeResult,
        wt: WriteTargetResult,
        band: ClimateBandResult,
        *,
        cool_min_outdoor: float,
        cool_lockout_enabled: bool,
        heat_max_outdoor: float,
        heat_lockout_enabled: bool,
        compressor_guard: str,
        comp_min_off_opt: float | None,
        comp_mode_hold_opt: float | None,
        fan_first_requested: bool = False,
    ) -> ModeResolutionResult:
        """Mode arbitration + compressor-guard policy."""
        return _actuate.stage_mode_resolution(
            self,
            ing,
            obs,
            op,
            wt,
            band,
            cool_min_outdoor=cool_min_outdoor,
            cool_lockout_enabled=cool_lockout_enabled,
            heat_max_outdoor=heat_max_outdoor,
            heat_lockout_enabled=heat_lockout_enabled,
            compressor_guard=compressor_guard,
            comp_min_off_opt=comp_min_off_opt,
            comp_mode_hold_opt=comp_mode_hold_opt,
            fan_first_requested=fan_first_requested,
        )

    def stage_setpoint_observe(
        self,
        ing: IngestResult,
        obs: ObservationResult,
        wt: WriteTargetResult,
        res: ModeResolutionResult,
        routing: HoldRoutingResult,
        nudge: ModeNudgeResult,
        *,
        actual_sp: float | None,
        step: float,
        adopt_external_setpoint: bool,
        setpoint_adopt_reason_fn: Callable[..., str],
    ) -> SetpointObservation:
        """Setpoint observation, §4 throttle, echo re-baseline, with the
        unified decision+reason observation."""
        return _actuate.stage_setpoint_observe(
            self,
            ing,
            obs,
            wt,
            res,
            routing,
            nudge,
            actual_sp=actual_sp,
            step=step,
            adopt_external_setpoint=adopt_external_setpoint,
            setpoint_adopt_reason_fn=setpoint_adopt_reason_fn,
        )

    def stage_hold_routing(
        self,
        wt: WriteTargetResult,
        *,
        end_hold_fn: Callable[[str], None],
    ) -> HoldRoutingResult:
        """Own-write echo + off-hold routing + escape (implementation in
        ``control/external_override.py``)."""
        return _external_override.stage_hold_routing(self, wt, end_hold_fn=end_hold_fn)

    def stage_mode_adoption(
        self,
        ing: IngestResult,
        obs: ObservationResult,
        wt: WriteTargetResult,
        res: ModeResolutionResult,
        routing: HoldRoutingResult,
        *,
        adopt_external_mode: bool,
        resolve_desired_mode_fn: Callable[..., str],
        mode_adopt_reason_fn: Callable[..., str],
        set_mode_override_fn: Callable[[str], None],
        end_hold_fn: Callable[[str], None],
    ) -> ModeAdoptionResult:
        """External-mode adoption, mode-hold freeze, hold pinning
        (implementation in ``control/external_override.py``)."""
        return _external_override.stage_mode_adoption(
            self,
            ing,
            obs,
            wt,
            res,
            routing,
            adopt_external_mode=adopt_external_mode,
            resolve_desired_mode_fn=resolve_desired_mode_fn,
            mode_adopt_reason_fn=mode_adopt_reason_fn,
            set_mode_override_fn=set_mode_override_fn,
            end_hold_fn=end_hold_fn,
        )

    def stage_setpoint_adopt(
        self,
        ing: IngestResult,
        spo: SetpointObservation,
        *,
        mode_adopt_reason: str,
        actuator_entity: str,
        logger: logging.Logger,
        set_override_fn: Callable[..., None],
    ) -> str:
        """Diagnosis surfacing, debounced log, prev-update and the adoption
        itself (implementation in ``control/external_override.py``)."""
        return _external_override.stage_setpoint_adopt(
            self,
            ing,
            spo,
            mode_adopt_reason=mode_adopt_reason,
            actuator_entity=actuator_entity,
            logger=logger,
            set_override_fn=set_override_fn,
        )

    def plan_setpoint_write(
        self,
        wt: WriteTargetResult,
        adoption: ModeAdoptionResult,
        nudge: ModeNudgeResult,
        spo: SetpointObservation,
    ) -> ActuatorPlan:
        """Setpoint write gate -> the tick's ``ActuatorPlan``."""
        return _actuate.plan_setpoint_write(self, wt, adoption, nudge, spo)

    def build_finalize_context(
        self,
        *,
        state: PreparedState,
        sp: SchedulePresenceResult,
        op: OperativeResult,
        decision: ComfortDecision,
        wt: WriteTargetResult,
        band: ClimateBandResult,
        intents: IntentsResult,
        failed: bool,
        res: ModeResolutionResult,
        guard_block: str | None,
        mode_nudge_blocked: str,
        mode_adopt_reason: str,
        sp_adopt_reason: str,
    ) -> FinalizeContext:
        """Assemble the prepare->finalize contract."""
        return _finalize.build_finalize_context(
            state=state,
            sp=sp,
            op=op,
            decision=decision,
            wt=wt,
            band=band,
            intents=intents,
            failed=failed,
            res=res,
            guard_block=guard_block,
            mode_nudge_blocked=mode_nudge_blocked,
            mode_adopt_reason=mode_adopt_reason,
            sp_adopt_reason=sp_adopt_reason,
        )
