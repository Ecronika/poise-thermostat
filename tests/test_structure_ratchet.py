"""Size ratchet: the growth band, the DoD cap and the extraction budget.

One of six structure gates (plan S.2); the shared measurement lives in
``structure_support``. Rationale and full spec:
``docs/Konzepte/2026-08-16_Refactoring-Plan_tick-orchestrator.md``, section
"O.0 - Structure Ratchet". Two independent rules per row:

    (1) Architektur-Deckel  - one-sided, only ever drops:  ist <= ceiling
    (2) Ratchet-Baseline    - tracks reality:               ist >= baseline - H

One sanctioned exception exists, the EXTRACTION BUDGET: a step that pulls code
out of a method into a new method *inside the same file* necessarily adds
signature, result-construction and import lines. Instead of raising the
ceiling - which would destroy its one-way property - a row may declare a
bounded budget with a reason and an expiry step, and
``test_extraction_budget_is_declared_and_expires`` fails the suite once that
step is reached and the budget is still there.

Since S.2 the table also measures THIS gate and its five siblings: a checker
exempt from its own check is how a 2270-line test file grows unnoticed.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tests.structure_support import (
    _ACTIVE_STEPS,
    _CURRENT_STEP,
    _STEP_ORDER,
    _measure,
)

# --- the ratchet table (plan O.0 table, section 6) --------------------------


@dataclass(frozen=True)
class _Entry:
    """One row of the structure-ratchet table.

    ``identifier`` is a repo-relative path, optionally with ``::method_name``
    for a single-method measurement.

    The allowed band around ``baseline_*`` is DELIBERATELY ASYMMETRIC, because
    growing and shrinking are not the same event:

    * upward, ``grow_slack`` (small): room for a comment or a reflowed
      signature, not for a feature. Exceeding it is the alarm this table
      exists for.
    * downward, ``headroom`` (larger): a shrink is good news, but the table
      must be pulled down to match, or it drifts into fiction.

    ``note`` is prose for the reader. It carries no number the gate does not
    enforce - an earlier revision had a ``target_ceiling`` string that ended
    up contradicting the enforced value, which is worse than no string.

    ``budget_*`` is the EXTRACTION BUDGET (see the module docstring): a named,
    bounded, self-destructing allowance added to the upward bound while
    in-file extraction steps run. ``budget_expires_at`` is machine-checked -
    once ``_CURRENT_STEP`` reaches it, a non-zero budget fails the suite.
    """

    identifier: str
    baseline_total: int
    baseline_code: int
    headroom: int
    note: str
    grow_slack: int = 10
    budget_total: int = 0
    budget_code: int = 0
    budget_reason: str = ""
    budget_expires_at: str = ""

    @property
    def is_file_row(self) -> bool:
        return "::" not in self.identifier

    @property
    def max_total(self) -> int:
        return self.baseline_total + self.grow_slack + self.budget_total

    @property
    def max_code(self) -> int:
        return self.baseline_code + self.grow_slack + self.budget_code


_RATCHET: tuple[_Entry, ...] = (
    _Entry(
        # M3 advisory (2026-09-12 plan) +21/+11: the declared-step mirror
        # is emitted at the EXISTING setpoint checkpoint, right after the
        # convergence verdict, so both are decided from one state of the
        # world; the declared step is read off the actuator state there. The
        # decision itself is the pure
        # ``control.write_economy.quantization_settle_delta``, so what grows
        # here is the read plus the port call, not logic. 966/453 -> 987/464.
        identifier="custom_components/poise/ha/tick_orchestrator.py",
        # O.5 landed: the 41 stage bodies left this file for the four phase
        # modules below. 3567 -> 931 total, 2294 -> 436 code. The ceiling drops
        # to the plan's target (1200/900) and the extraction budget is gone -
        # this was the step it was declared to expire at, and it expired by
        # doing its job: lines finally left the file.
        # P1.4 (feature growth, measured after the fact — not refactoring
        # drift): the two calibration segments entered the sequencer's
        # program (segment H between setpoint and ext-temp with the
        # handoff_pending skip, segment W after ext-temp, their two F19
        # health emissions and the display-latch stamps). 931/436 -> 964/453
        # against the unchanged 1200/900 cap; P1.4b +1 comment line.
        # P2.1 +1 comment line (the forecast-handshake condition now names
        # the None-transition half of the iff).
        # v0.196.5 +14/+11 (feature growth, #9): the availability gate owns
        # the outage anchor and the one report decision (warning + repair),
        # and the unavailable path keeps the window contacts' outage clocks
        # running. 991/464 -> 1005/475.
        baseline_total=1005,
        baseline_code=475,
        headroom=50,
        note="1200/900 total/code, reached at step O.5",
        # Plan defect found while landing O.1 (see plan section 18): O.0 froze
        # this file at ist == ceiling with zero headroom, but O.1-O.4 are
        # IN-FILE extractions - every one of them adds signature, result-
        # construction and import lines and removes none, because only O.5
        # carries lines out of the file. The two rules were therefore
        # unsatisfiable together. Rather than raising the ceiling (which would
        # destroy its one-way property) the allowance is declared here: named,
        # bounded, and self-destructing at the step that makes it unnecessary.
        # Budget history (plan section 18.1): sized at +120/+90 on the estimate
        # "O.2/O.3 small positive". MEASURED, that estimate was wrong: O.1 cost
        # +41/+29 and O.2 +94/+71 (cumulative +138/+100), because threading two
        # explicit per-tick objects through ~30 method signatures is ~70 code
        # lines of pure plumbing - nearly all of it signature explosions forced
        # by the 88-column limit. The design was reviewed and kept (bundling
        # config+bindings into one wrapper would shrink the signatures but make
        # every one of ~200 use sites read `env.config.x`, which is worse where
        # it matters). So the budget is re-declared ONCE at the measured need
        # plus the O.3 estimate, and the reason records why - a budget that is
        # silently topped up on every overrun is not a budget.
        #   ist after O.2   +138/+100
        #   O.3 MEASURED     +11/+10   (estimate was +15/+10 - four injected
        #                               attributes and their slots/params, net
        #                               of a docstring section that moved into
        #                               ha/tick_ports.py)
        #   O.4 MEASURED     -66/-46   (estimate was -68/-45: _CoordinatorGlobals,
        #                               its TYPE_CHECKING mirror and the 15
        #                               noqa: F401 re-exports, minus the module
        #                               imports and the rewritten docstrings)
        # Peak was after O.3, at +149/+110 of the then-declared +160/+120. O.4 is
        # the LAST consumer of this budget - O.5 carries lines OUT of the file -
        # so the window is closed and its cost is no longer an estimate but a
        # measurement: +83/+64. The declaration was pulled down to exactly that,
        # and O.5 then made it moot: the file is 931/436 against a 1200/900
        # ceiling. The budget is gone because it EXPIRED AS DESIGNED, not
        # because it was folded into the cap.
    ),
    # ---- the four phase modules (new with O.5) -----------------------------
    # Same guard shape as the file row above, with the plan's per-module cap
    # (DoD section 9: no module of the tick chain over 1200 total / 900 code).
    # Their baselines are the measured post-move sizes; the bodies inside are
    # byte-identical to the ones the orchestrator held, so a baseline here is a
    # relocation record, not a new allowance.
    _Entry(
        identifier="custom_components/poise/ha/phase_prepare.py",
        # P2.1 +9/+4 (feature growth, measured after the fact): the
        # None-transition guard on the predictive branch — has_comfort_edge/
        # has_setback_edge feeding the existing plan_preheat enable gates,
        # plus the stage-is-never-skipped rationale comment.
        # 1131/796 -> 1140/800.
        # ADR-0071 +28/+14 (feature growth, measured after the fact): the dose
        # model needs state ACROSS ticks, so the safety-floors stage gained a
        # read/advance/write-back cycle against ``runtime.humidity`` plus the
        # four mould keywords into ``compose_climate_band``. The 14 code lines
        # are irreducible — the counters cannot be recomputed from this tick's
        # reading alone. 1140/800 -> 1168/814.
        # ADR-0066 N7/N8/N9 +12/+5 (feature growth, measured after the fact):
        # the notification rail gained the ``moisture_protect`` wording (N7/N8 —
        # the ungated sibling of ``moisture_out`` needs its own sentence, the
        # token alone says nothing to a reader) and N9 corrected the
        # ``mold_guard`` sentence, which named a precondition N3 had already
        # removed. The three additions ate the whole slack without a re-freeze,
        # so this row was sitting exactly on its band edge; taken now.
        # 1168/814 -> 1180/819.
        # v0.196.6 #16 +8/+7 (feature growth): the surface-RH mean is advanced
        # here at full precision on real time, from validated inputs only,
        # instead of being read back rounded from the band, plus an older
        # unrecorded +10/+8 drift. 1180/819 -> 1198/834 (1200 cap).
        # v0.197.1 (#15 B): the ventilation-advice delivery and the outdoor-RH
        # ladder moved VERBATIM to ``ha/vent_advice.py`` to make room under the
        # cap. 1198/834 -> 1106/770.
        # 15 E2 +23/+21 (feature growth): the shadow episode step at the band
        # seam (its logic lives in ``ha/vent_episode_glue.py``) and the
        # earlier #22/#24 seam lines that ate the slack. 1106/770 -> 1129/791.
        baseline_total=1129,
        baseline_code=791,
        headroom=50,
        note=(
            "1200/900 total/code - plan DoD cap, effective from O.5. "
            "Raised 1112/780 -> 1131/796 by ADR-0066 N2: the emission edge "
            "grew a REASON half (mold_guard travels under the shared 'close' "
            "token) and the notification text a lead-in for the one advice "
            "that asks for the opposite action. Feature growth, measured "
            "after the fact - not refactoring drift, and 69/104 lines short "
            "of the DoD cap."
        ),
    ),
    _Entry(
        # M4 (2026-09-12 plan) +12/+5: the watchdog fold now takes BOTH
        # kinds of silence (suppressed and rate-limited) — the T2 argument
        # applies unchanged to the second one, and the condition crosses 88
        # columns, so it is exploded across lines.
        identifier="custom_components/poise/ha/phase_actuate.py",
        # Raised 765/424 -> 1043/646 by P1.4 (feature growth, measured after
        # the fact — the phase_prepare ADR-0066 precedent): the two
        # calibration segments (fail-closed ownership handoff H, regulation
        # write W), the shared _calibration_live_path capability build and
        # their D3/D4 proof docstrings; P1.4b/P1.4c +75/+38 for the UNIFORM
        # issue-hygiene rule (_cal_inactive_edges helper carrying the ONE
        # rationale comment + the inactive edges on every concluded path,
        # quality review Important 1). 216 code lines short of the DoD cap.
        # Review 2026-08-26 +42/+15 (feature growth): the calibration
        # identity gate in segment W (calibration_entity_mismatch
        # HealthUpdate + early return before the resume fold, the third
        # inactive-edge key on the not-live path, the combined identity-
        # drift story in the W docstring). 1118/684 -> 1160/699, 201 code
        # lines short of the DoD cap.
        # Review-Folge 2026-08-26 +34/+18 (gone-leg resolution): the stored
        # entity's tri-state read in the mismatch path, the orphan-fold call
        # + WARN evidence log, and the rewritten identity-drift comment/
        # docstring (gone releases automatically, still-present stays
        # fail-closed). 1160/699 -> 1194/717 — 6 total lines under the 1200
        # cap: the next growth in this file must move lines out instead.
        # ADR-0029 handback 2026-09-11 +23/+13: the release node on the
        # unavailable path. The rule above was honoured — the DECISION and its
        # rationale MOVED OUT to ``sensor_watchdog.sensor_source_handback_
        # target``, leaving only the dispatch (36 lines before, 23 after).
        # 1194/717 -> 1217/730: past the 1200 PROSE mark by 17, while CODE —
        # the half rule 1b enforces — stays 170 under the 900 cap. The owed
        # extraction is named: the calibration segments H/W (~300 lines), which
        # cannot leave without the await topology. Release work, not debug.
        # Phase 2a 2026-09-12 +32/+13: the mode channel's rate limit (M5) in
        # the nudge segment and the handback backoff on the unavailable path.
        # Both are DISPATCH only — both DECISIONS moved out, to
        # ``write_economy.mode_reassert_throttled`` and to the existing
        # ``sensor_watchdog`` release, which is the rule this row has been
        # under since 1194/717. What stays here is the T2 positioning proof:
        # a throttled re-nudge must reach the convergence watchdog exactly
        # like a sent one, and that argument only holds at this call site.
        # 1229/735 -> 1261/748; CODE, the half rule 1b enforces, stays 152
        # under the 900 cap.
        baseline_total=1261,
        baseline_code=748,
        headroom=50,
        note="1200/900 total/code - plan DoD cap, effective from O.5",
    ),
    _Entry(
        identifier="custom_components/poise/ha/phase_shadow.py",
        baseline_total=400,
        baseline_code=244,
        headroom=50,
        note="1200/900 total/code - plan DoD cap, effective from O.5",
    ),
    _Entry(
        # M3 advisory (2026-09-12 plan) +14/+4: two diagnostics keys next
        # to their sibling ``sp_diverged_writes`` — ``reasserts_suppressed``
        # and the actuator's own ``declared_step``. Dump only, deliberately
        # NOT added to the climate entity's ``_ATTRS`` allowlist: silence has
        # to be auditable without widening the ADR-0016 attribute contract.
        # 827/581 -> 841/585. Phase 2a +16/+8: the mode channel's silence
        # counter and the five per-channel write counters, in the same dump,
        # under the same contract (never ``_ATTRS``). 841/585 -> 857/593.
        identifier="custom_components/poise/ha/phase_report.py",
        # O.6 grew this file by +64/+21: the outcome folds became six methods,
        # which costs six signatures, six docstrings and the per-fold ctx
        # unpacking, and removes nothing (the code stays in this file - the
        # lesson of plan section 18.6 restated). 738/549 -> 802/570 against an
        # unchanged 1200/900 cap. The baseline follows the measurement so the
        # row keeps tracking reality; the ceiling does not move.
        # P1.4 added +14/+7 (post-format measurement, P1.4b): the four
        # calibration shadow keys (cal_offset/cal_target/cal_diverged/
        # cal_handoff_pending) and the tri-state metadata read they display.
        # 802/570 -> 816/577. P1.5 +8/+4: the fourth suggestion-mirror call
        # (``sync_calibration_available_issue``) at the established sync
        # position. 816/577 -> 824/581. P2.1 +3/0: the fixed-fallback
        # rationale comment at the ``model_expected_minutes`` seam
        # (``float(x or 0.0)``, plan §0.6 p.3). 824/581 -> 827/581.
        baseline_total=857,
        baseline_code=593,
        headroom=50,
        note="1200/900 total/code - plan DoD cap, effective from O.5",
    ),
    _Entry(
        identifier=("custom_components/poise/ha/tick_orchestrator.py::resume_prepare"),
        # O.1 landed: the 102 lines of inline fan-first glue moved into
        # _stage_fan_first / _stage_fan_write, giving 163/86 - under the plan's
        # 170/110 target, and the value the ceiling was lowered to.
        # O.2 added 13/11 back (`config = state.config` plus the extra argument
        # at eleven stage call sites, four of them exploded across lines by the
        # 88-column limit), declared as a budget expiring at O.5.
        # O.5 MEASURED +4/+4 on top: the stage calls in this method now name
        # their phase object (`self._prepare._stage_x` / `self._actuate._stage_x`),
        # and two of them - `_stage_comfort_solve` (92 cols) and
        # `_stage_mode_adoption` (93 cols) - cross the 88-column limit and get
        # exploded into three lines each. 176/97 -> 180/101.
        #
        # PLAN FINDING (O.5): this row is where the budget mechanism of plan
        # section 18.1 runs out of road. The budget expires here, but the code
        # it paid for does not come back - threading `config` and now the phase
        # receiver through these call sites is PERMANENT. Keeping the budget
        # would make "temporary allowance" mean "forever"; deleting docstring
        # to fit 163/86 would delete the four proof-of-dependency paragraphs
        # that plan section 18.5 defends. So the row is re-frozen at the
        # measured value: ceiling == baseline == 180/101, one-way again from
        # here, and this is the LAST step that touches these call sites (O.6
        # works inside _stage_outcome_diag, O.7 only finalises the table).
        # The code metric is the complexity signal (plan 18.5): 101 is well
        # under the plan's 110 target - the 180 total is a 79-line docstring.
        #
        # P1.4 (feature growth, NOT the drift the re-freeze guarded against):
        # the tick's actuation program itself grew by two segments — the
        # calibration handoff (H, with the handoff_pending ext-temp skip) and
        # the calibration write (W), plus their health emissions and the
        # display-latch stamps on both branches. 180/101 -> 212/117. The O.5
        # "110 target" described the pre-P1 program; a longer program is
        # allowed to cost sequencer lines, and the call sites the re-freeze
        # protected are untouched. P1.4b +1 comment line.
        # M3 advisory (2026-09-12 plan) +20/+10: the declared-step read
        # and the ``notify_quantization`` call sit in the sequencer's
        # program next to the convergence emission — the position IS the
        # invariant (one state of the world for both setpoint verdicts),
        # so this growth is program, not glue. 213/117 -> 233/127.
        baseline_total=233,
        baseline_code=127,
        headroom=10,
        note=(
            "213/117 - re-frozen after the P1.4 program extension (was "
            "180/101 at O.5; the total is proof docstring, plan section 18.5)"
        ),
    ),
    _Entry(
        identifier="custom_components/poise/ha/phase_report.py::_stage_outcome_diag",
        # O.5 moved this method to phase_report.py BYTE-IDENTICALLY (AST
        # census) and re-froze it at 298/228. O.6 is the lowering step: the
        # state folds became the six ``_fold_*`` methods, called from inside
        # the UNCHANGED ``safe_collect`` closure in unchanged text order. What
        # is left here is the dispatcher - defaults, closure, assembly - at
        # 59/32, so the ceiling drops (once, permanently) to the plan's O.6
        # target 60/40 and the baseline to the measured value. Unlike
        # resume_prepare at O.5 this row hits its target: the code the folds
        # took away really left the METHOD, even though it stayed in the file
        # (see the file row above, which absorbed the +64/+21).
        baseline_total=59,
        baseline_code=32,
        headroom=10,
        note="60/40 total/code - plan O.6 target, reached at O.6",
    ),
    _Entry(
        identifier=(
            "custom_components/poise/ha/phase_report.py::_stage_assemble_tick_data"
        ),
        # Moved byte-identically to phase_report.py. Same re-freeze as above:
        # 331+1 / 258+1 was the declared effective cap, and it is now the
        # ceiling. This is the plan's ONE named permanent size exception.
        # P1.4 added +14/+7 (post-format measurement, P1.4b; the four
        # calibration shadow keys and the tri-state metadata read);
        # 332/259 -> 346/266. P1.5 +8/+4: the calibration opt-in mirror call
        # inside the existing suggestion-sync try block; 346/266 -> 354/270.
        # M3 advisory (2026-09-12 plan) +14/+4: ``reasserts_suppressed``
        # and ``declared_step`` join the dict literal next to
        # ``sp_diverged_writes``. The literal is the aliasing-contract
        # proof body and stays verbatim. 354/270 -> 368/274. Phase 2a +16/+8:
        # ``mode_reasserts_suppressed`` plus the five write counters join the
        # same literal at the same place. 368/274 -> 384/282.
        baseline_total=384,
        baseline_code=282,
        headroom=10,
        note="354/270 - approved permanent exception, no lowering step",
    ),
    _Entry(
        identifier="custom_components/poise/ha/phase_prepare.py::_stage_write_target",
        # Moved byte-identically to phase_prepare.py. Same re-freeze: 153+1 /
        # 102+1 was the declared effective cap.
        baseline_total=154,
        baseline_code=103,
        headroom=10,
        note="154/103 - no lowering step planned in this refactor",
    ),
    _Entry(
        # P.1 moved this function to control/pipeline_prepare.py VERBATIM (AST
        # census over all 15 functions, plus a full diff read for the comments
        # ast.dump cannot see). Path follows the code; the numbers do not move,
        # because nothing inside the function did.
        identifier=(
            "custom_components/poise/control/pipeline_prepare.py"
            "::_stage_observe_guarded"
        ),
        # Total grew +17 with the P.2b decision docstring; CODE is unchanged at
        # 105. Section 18.5: the code count is the complexity signal, the total
        # is drift - and a total that forbids writing down why a split was
        # rejected would be a gate against the record itself.
        baseline_total=174,
        baseline_code=105,
        headroom=10,
        note=(
            "174/105 - growth guard, no lowering target. P.2 ANALYSED 2026-08-17, "
            "outcome P.2b: no seam worth taking. One real candidate exists - the "
            "actuator-capability/dynamics block, which owns the whole swallowing "
            "boundary and shares no state with the window->learning chain "
            "(measured: learn_step, observe_seasonless and observe_window_auto "
            "touch neither rt.compressor nor rt.learning.pi). It was extracted and "
            "measured: the function drops to 135/90, but the MODULE grows "
            "891/597 -> 951/626, i.e. +29 code lines to save 15, and the four "
            "config parameters become pure pass-throughs because the call cannot "
            "move earlier without changing what has run when the window block "
            "aborts. Reverted. The rest is one narrative chained by data: window "
            "health -> effective window signal -> learning gate -> window-auto "
            "update."
        ),
    ),
    _Entry(
        # M3 advisory (2026-09-12 plan) +17/+7: ``notify_quantization`` as
        # the SequencerPorts sibling of ``notify_convergence`` — protocol
        # stub, adapter forward and the docstring census update (21 -> 22
        # capabilities). Same reading as the P1.5 entry above: a port is
        # capability, not coupling drift. 418/154 -> 435/161.
        # Added with O.3: the port adapter is the one place that still knows
        # the coordinator instance, so it is exactly the place where coupling
        # would silently accumulate again. The plan's table only foresaw
        # ha/phase_*.py, which would have left this file unguarded until O.5.
        # O.5: MonolithTickPorts is gone, so both values ratchet DOWN by the
        # measured amount (405/148 -> 397/145).
        # P1.5 (feature growth, measured after the fact): the fourth
        # ReportPorts capability ``sync_calibration_available_issue`` —
        # protocol stub, adapter forward and the docstring census update
        # (20 -> 21 capabilities). 397/145 -> 418/154. The "should shrink"
        # guard below still holds for everything that is not a deliberate
        # new port: a port is capability, not coupling drift.
        identifier="custom_components/poise/ha/tick_ports.py",
        baseline_total=435,
        baseline_code=161,
        headroom=50,
        note="418/154 - growth guard; it should shrink, never grow",
    ),
    _Entry(
        # M3 advisory (2026-09-12 plan) +14/+7: ``_notify_quantization``,
        # the instance-dispatch facade mirroring ``_notify_convergence``
        # directly above it (body in the HealthReporter, same reasons).
        # 1444/740 -> 1458/747; the code metric stays far inside the cap.
        # Added with O.5 (see plan section 18.7). coordinator.py is the
        # composition root, not a tick-chain module in the sense of the split,
        # but O.5 grew it by +43/+30 for the phase wiring and the DoD's
        # "no module above 1200/900" would otherwise never see it: 1358 total
        # is past the total limit while 750 code is comfortably inside it. Per
        # section 18.5 the code metric is the complexity signal and the total
        # is drift - 608 of those lines are docstring and comment. So: growth
        # guard at the measured value, no lowering target, and the total is
        # explicitly NOT treated as a violation.
        # +14/+6 for the translated exceptions (quality-scale
        # exception-translations): HA's API takes translation_domain +
        # translation_key + a placeholders dict where an f-string took one
        # line. Irreducible at 88 columns, and the trade is a message the user
        # can read in their language instead of an English internal string.
        # +17/+8 for S.3: the IssueLedger replaces a bare set (three comment
        # lines say why the identity matters), the reporter's collaborators
        # are handed over by keyword instead of via a backreference, and the
        # ext-temp invalidation moved here from the reporter. Bought with a
        # backreference removed from the package, not with plumbing.
        # -78/-67 for review 2026-08-19 P3: the three suggestion-issue bodies
        # (_sync_clo_suggestion_issue / _sync_suggestion_issue /
        # _sync_season_hint_issue) moved to the HealthReporter — the owner of
        # the repair-issue surface — leaving thin port-named facades here.
        # +72/+30 for P1.5: ``async_prepare_actuator_handoff`` (the D3
        # reconfigure lifecycle port under the tick lock, carrying the
        # re-acquisition-invariant documentation of plan reviews Rev. 2.4/2.5
        # — proof docstring, not complexity) plus the fourth suggestion-mirror
        # facade and the two lifecycle imports. 1311/697 -> 1383/727; the code
        # metric stays far inside the 900 cap. P1.5b -4/-3: the port's
        # corrupt-shape branch moved into the shared
        # ``actuator_lifecycle.resolve_restore`` (one rule, three callers);
        # baseline pulled down to the measurement, 1383/727 -> 1379/724.
        # P2.2 +6/0 (feature growth, measured after the fact): the atomic
        # out-of-tick schedule clock -- _local_schedule_time_now replaces
        # _local_minute_now with a wider docstring naming the midnight-
        # rollover hazard it closes; code lines unchanged (one read, one
        # return, same shape). 1379/724 -> 1385/724.
        # P2.3 +14/+9 (feature growth): _apply_hot_tuning mirrors
        # schedule_days_invalid (the fail-closed comfort_days mask report)
        # into the schedule_days_invalid_{entry_id} repair issue -- one
        # health.issue() call at the ONE existing tuning-applied write path,
        # shared by __init__ and async_apply_options. 1385/724 -> 1399/733.
        # AR-46 (review 2026-08-26) +45/+7: the async_quiesce lifecycle port
        # (detach listeners -> async_shutdown -> tick-lock drain; three code
        # lines under a proof docstring carrying the ordering rationale) and
        # the input-listener detach in the handoff port's two success
        # branches with its assessment comment (the reconfigure-park
        # exposure). 1399/733 -> 1444/740.
        # v0.196.3 +14/+11 (HA 2026.8 drift, measured after the fact): the
        # ``via_device_info`` property resolving the hub's registry id for
        # ``via_device_id`` (``via_device`` stops working in HA 2027.8) plus
        # its two imports. 1458/747 -> 1472/758.
        identifier="custom_components/poise/coordinator.py",
        baseline_total=1472,
        baseline_code=758,
        headroom=50,
        note=(
            "growth guard only, no lowering target - the code metric is "
            "what counts. Deliberately WITHOUT a number pair: the "
            "baselines above are the single place that carries it, and a "
            "second copy in prose went stale twice."
        ),
    ),
    # ---- the three pure-pipeline modules (new with P.1) --------------------
    # The row added after the O.7 audit guarded control/tick_pipeline.py at
    # 1336/884 - 16 code lines below the DoD cap, the tightest margin in the
    # chain, and the reason the split plan exists. P.1 partitioned that file
    # along its actual consumers and DELETED it, so its row is gone and these
    # three replace it. Their baselines are MEASURED post-move sizes, not the
    # plan's per-module function-code column: the plan tabled 535/194/75 for
    # the function bodies alone, and each new file additionally carries its own
    # docstring, imports and constants. Measured, the three code counts sum to
    # 915 against the old 884 - the +31 is that per-module overhead, paid once,
    # and every one of the three now sits far below the cap instead of one file
    # sitting just under it.
    _Entry(
        identifier="custom_components/poise/control/pipeline_prepare.py",
        # +26 total from the module-level "HA-free synchronous, not pure"
        # definition and the P.2b decision docstring; code unchanged at 597.
        # P2.1 +5/0: the interim-weekday comment and the None-lead rationale
        # in stage_schedule_gate (no forecast for a transition that does not
        # exist); code unchanged at 597. 917/597 -> 922/597.
        # P2.2 -2/0: the interim-weekday comment is gone -- stage_schedule_gate
        # now reads inputs.local_weekday directly; code unchanged at 597.
        # 922/597 -> 920/597.
        # ADR-0066 N4.1 (2026-09-13) +3/+1: ``t_out_measured=t_out`` is handed
        # to IngestResult beside the effective value, with two comment lines
        # saying why the humidity axis may not take the substitute. One
        # assignment, no logic.
        # The re-measure exposed an older, unrecorded drift: BEFORE this change
        # the file already stood at 930/607 -- exactly baseline + grow_slack on
        # BOTH axes, i.e. the row had been riding the upper bound since the
        # 2026-09-12 M4/M5 work without ever being re-baselined, because the
        # gate only fails once the slack is spent. That is precisely the blind
        # spot the slack buys, and one line was enough to run it out. The
        # baseline is therefore pulled up to the MEASURED 933/608 rather than
        # to 923/598, so the next change is measured against reality and the
        # slack is available again for what it is for. 920/597 -> 933/608.
        # #26 review + #27 part 1 (2026-12-31) +14/+10: the tick's contacts and
        # bypass travel in ObservationResult, and the CO2 reading is range-
        # checked into IngestResult (two lines, display only). Re-baselined to
        # the measured value again. 933/608 -> 947/618.
        baseline_total=947,
        baseline_code=618,
        headroom=50,
        note="1200/900 total/code - plan DoD cap, effective from P.1",
    ),
    _Entry(
        # V3 availability half (2026-09-12) +13/+3: an offline actuator ends
        # the command episode in the observe stage — three lines under the
        # rationale that a device which has been away may have rebooted, so
        # the premise both gates rest on is void. 476/264 -> 489/267.
        # M4 (2026-09-12 plan) +19/+14: the second verdict is computed
        # beside the first in the observe stage and vetoes beside it in the
        # gate. The DECISION is again the pure ``control/write_economy``; what
        # grows here is one call and one ``and`` clause. 457/250 -> 476/264,
        # 650 code lines still far under the 900 cap.
        identifier="custom_components/poise/control/pipeline_actuate.py",
        # M2 2026-09-12 +27/+23 (feature growth): the write-economy seam. The
        # settle classification and the idempotence verdict are computed in
        # the stage that has ``now`` and the runtime, and travel on
        # ``SetpointObservation``; the gate below only consumes the verdict.
        # The DECISION itself lives in the new pure ``control/write_economy``,
        # so what grows here is the call plus two carried fields, not logic.
        # 430/227 -> 457/250, 650 code lines under the 900 cap.
        baseline_total=489,
        baseline_code=267,
        headroom=50,
        note="1200/900 total/code - plan DoD cap, effective from P.1",
    ),
    _Entry(
        # One function, deliberately: it marks the sequencer seam where
        # resume_prepare assembles the FinalizeContext, not a phase. A module
        # that marks a real boundary is allowed to be small (split plan
        # section 3); what it must not do is quietly become a dumping ground,
        # which is what this row watches for.
        identifier="custom_components/poise/control/pipeline_finalize.py",
        baseline_total=131,
        baseline_code=91,
        headroom=50,
        note="1200/900 total/code - plan DoD cap, effective from P.1",
    ),
    # ---- the gate measures ITSELF (plan S.2) --------------------------------
    # The predecessor of these seven files was one 2270/1272 module: 1.4x the
    # code cap it imposed on everything else, and the only file of the tick
    # chain absent from this table. A checker exempt from its own check is how
    # that happens. The DoD cap now covers the gate too - a deliberate
    # extension of a rule written for production modules, on the grounds that
    # a structure test nobody can read stops being a structure test.
    # Baselines are the measured post-split sizes; the split moved every
    # definition AST-identical, so these are relocation records, not new
    # allowances.
    _Entry(
        identifier="tests/structure_support.py",
        baseline_total=279,
        baseline_code=167,
        headroom=50,
        # +13/+6 in S.3: ``_component_sources``/``_rel`` became shared the
        # moment the ports gate needed to enumerate the package too - the
        # split's own rule (used by more than one gate -> support) applied.
        # +1/+1 in P1.5: the fourth ReportPorts member in _PORT_VIEWS.
        # +3/+1 for the 2026-09-12 M3 advisory: the ninth SequencerPorts
        # member (``notify_quantization``) and the two lines saying why it
        # sits in that view. Still inside the band, so the baseline stays.
        note="1200/900 total/code - the S.2 gate split; the gate measures itself",
    ),
    _Entry(
        identifier="tests/test_structure_ratchet.py",
        # +39/0 across P1.4/P1.4b for the feature-growth annotations on six
        # rows and their re-measurements — the self-measuring lesson below,
        # again: the reasons are part of what this file measures (P1.4b
        # measured this row LAST, after every other edit).
        # +20/0 in P1.5: six feature-growth annotations plus these two
        # lines, all comments — this row measured LAST, after every other
        # edit stood (the baseline is taken AFTER this note existed).
        # +39/0 for the 2026-09-12 M3 advisory: six feature-growth
        # annotations (orchestrator, resume_prepare, phase_report,
        # _stage_assemble_tick_data, tick_ports, coordinator) plus this note.
        # All comments. Measured LAST, after every other edit stood — the
        # self-measuring lesson below, for the fourth time.
        # +6/0 for the V3 availability half (2026-09-12): one annotation
        # plus this note. Measured LAST.
        # +11/0 for M4 (2026-09-12): two feature-growth annotations plus
        # this note. Measured LAST, after every other edit stood.
        # +4/0 in P1.5b: the coordinator row's resolve_restore re-measure
        # note plus this line; measured LAST again.
        # +16/0 in P2.1: four feature-growth annotations (phase_prepare /
        # phase_report / pipeline_prepare / tick_orchestrator None-guards)
        # plus these three lines, all comments — this row measured LAST,
        # after every other edit stood.
        # +8/0 in P2.2: two feature-growth annotations (coordinator.py's
        # atomic schedule clock, pipeline_prepare.py's dropped interim-
        # weekday comment) plus this line, all comments — this row measured
        # LAST, after every other edit stood.
        # +21/0 for review 2026-08-26 (AR-46 + identity gate): two feature-
        # growth annotations (coordinator.py, phase_actuate.py) plus these
        # four lines, all comments — this row measured LAST, after every
        # other edit stood. 692/301 -> 713/301.
        # +9/0 for the 2026-08-26 follow-up (gone-leg release): the
        # phase_actuate annotation plus these four lines, all comments —
        # this row measured LAST again. 713/301 -> 722/301.
        # +18/0 for the ADR-0029 handback (2026-09-11): the
        # phase_actuate annotation plus these four lines, all comments —
        # measured LAST again, and it bit once more: the first attempt raised
        # only the row it was about. 722/301 -> 740/301.
        # +10/0 for M2 (2026-09-12): the pipeline_actuate annotation plus
        # these three lines, all comments — measured LAST again.
        # 740/301 -> 750/301.
        # +18/0 for Phase 2a (2026-09-12): three feature-growth annotations
        # (phase_actuate, phase_report, _stage_assemble_tick_data) plus these
        # four lines, all comments — measured LAST, after every other edit
        # stood. 806/301 -> 824/301.
        # +18/0 for ADR-0066 N4.1 (2026-09-13): the pipeline_prepare
        # annotation — which had to say twice as much as usual, because the
        # re-measure uncovered an older drift sitting exactly on the slack
        # edge — plus these six lines, all comments. Measured LAST, after
        # every other edit stood. 824/301 -> 842/301.
        # +12/0 for ADR-0066 N7/N8/N9 (2026-09-14): the phase_prepare re-freeze
        # — overdue, the row had been sitting on its band edge since N7 — plus
        # these four lines, all comments. Measured LAST, after every other
        # edit stood. 842/301 -> 854/301.
        # +15/0 for v0.196.5/v0.196.6: the tick_orchestrator and phase_prepare
        # annotations plus these three lines, measured LAST. 854/301 -> 868/301.
        baseline_total=868,
        baseline_code=301,
        headroom=50,
        # Self-reference, and it bit on the first run: this row's own eight
        # lines - and its six siblings - are part of what it measures. The
        # baseline is therefore taken AFTER the block below existed, not
        # before. Editing the digits in place cannot move the count again.
        note="1200/900 total/code - the S.2 gate split; the gate measures itself",
    ),
    _Entry(
        identifier="tests/test_structure_snapshot.py",
        baseline_total=162,
        baseline_code=103,
        headroom=50,
        note="1200/900 total/code - the S.2 gate split; the gate measures itself",
    ),
    _Entry(
        # +58/+31 across S.3 and S.4a: the backreference invariant absorbed
        # its own anti-vacuum control (one test now carries both), and the
        # read boundary - true since the phase-4 split, enforced by nothing -
        # became a rule with its allowlist of four reasons.
        # +5/+3 in P1.5: the port-census test carries the rationale for the
        # 21st capability (the deliberate ReportPorts addition).
        identifier="tests/test_structure_ports.py",
        baseline_total=327,
        baseline_code=173,
        headroom=50,
        note="1200/900 total/code - the S.2 gate split; the gate measures itself",
    ),
    _Entry(
        identifier="tests/test_structure_phases.py",
        # +14/+7 for P1.4: the sanctioned-await-count mechanism
        # (_NORMAL_PATH_AWAIT_COUNTS) that lets run_calibration dispatch at
        # exactly its two reviewed sites.
        baseline_total=697,
        baseline_code=395,
        headroom=50,
        note="1200/900 total/code - the S.2 gate split; the gate measures itself",
    ),
    _Entry(
        identifier="tests/test_structure_pipeline.py",
        baseline_total=328,
        baseline_code=178,
        headroom=50,
        note="1200/900 total/code - the S.2 gate split; the gate measures itself",
    ),
    _Entry(
        # +39/+17: the S.2 successor guard, added after a CI run showed the
        # pre-split file back in the checkout (web upload adds, never
        # deletes). Two failures that read like a code regression were in
        # truth one stale file; the guard now says which.
        # +43/+22: the dangling-gate-pointer guard. An external review found
        # two module docstrings still naming the deleted aggregate - prose
        # does not run, so nothing had failed. Both classes of stale
        # cross-reference now have a detector.
        identifier="tests/test_structure_meta.py",
        baseline_total=307,
        baseline_code=165,
        headroom=50,
        note="1200/900 total/code - the S.2 gate split; the gate measures itself",
    ),
)


# --- rule (1a): growth band - tight upward -----------------------------------


@pytest.mark.parametrize("entry", _RATCHET, ids=[e.identifier for e in _RATCHET])
def test_ratchet_does_not_exceed_ceiling(entry: _Entry) -> None:
    """Rule 1a: ist <= baseline + grow_slack for both metrics.

    The slack is small on purpose - a comment or a reflowed signature fits, a
    feature does not. When this fires, the honest first question is "can this
    be split?", and only if the answer is genuinely no does the baseline get
    pulled up with a reason in ``note``.
    """
    actual_total, actual_code = _measure(entry.identifier)
    budget = (
        f" (+{entry.budget_total}/{entry.budget_code} extraction budget: "
        f"{entry.budget_reason}, expires at {entry.budget_expires_at})"
        if entry.budget_total or entry.budget_code
        else ""
    )
    assert actual_total <= entry.max_total, (
        f"{entry.identifier}: total lines are {actual_total}, allowed is "
        f"{entry.max_total} (baseline {entry.baseline_total} + slack "
        f"{entry.grow_slack}){budget} -> GEWACHSEN. Split the code; raise the "
        f"baseline only with a reason in `note`."
    )
    assert actual_code <= entry.max_code, (
        f"{entry.identifier}: code lines are {actual_code}, allowed is "
        f"{entry.max_code} (baseline {entry.baseline_code} + slack "
        f"{entry.grow_slack}){budget} -> GEWACHSEN. Split the code; raise the "
        f"baseline only with a reason in `note`."
    )


# --- rule (1b): the DoD cap - a constant, not a per-row literal --------------

# Plan section 9: "no module of the tick chain above 1200 lines / 900 code
# lines". Only the CODE half is enforced, and deliberately so: section 18.5
# established that for this codebase the total-line count is a drift signal
# while the code count is the complexity signal, because a large share of
# these files is load-bearing proof documentation. Capping totals would put a
# gate against writing down why the tick is correct.
_DOD_CODE_CAP = 900


@pytest.mark.parametrize(
    "entry",
    [e for e in _RATCHET if e.is_file_row],
    ids=[e.identifier for e in _RATCHET if e.is_file_row],
)
def test_no_tick_chain_module_exceeds_the_dod_cap(entry: _Entry) -> None:
    """Rule 1b: the architecture cap from the plan's DoD.

    Unlike rule 1a this is NOT per-row editable - it is one constant for the
    whole tick chain. Rule 1a keeps a file from drifting away from its own
    measured size; this keeps the whole set under the ceiling the plan
    promised, no matter how often somebody pulls a baseline up.
    """
    _, actual_code = _measure(entry.identifier)
    assert actual_code <= _DOD_CODE_CAP, (
        f"{entry.identifier}: {actual_code} code lines exceed the plan's DoD "
        f"cap of {_DOD_CODE_CAP} for a tick-chain module. This one is not "
        f"negotiable by editing the table - the module has to be split."
    )


# --- rule (2): Ratchet-Baseline - tracks real improvements ------------------


@pytest.mark.parametrize("entry", _RATCHET, ids=[e.identifier for e in _RATCHET])
def test_ratchet_baseline_is_not_orphaned(entry: _Entry) -> None:
    """Rule 2, "Ratchet-Baseline": ist >= baseline - headroom for both
    metrics. If the code has shrunk by more than its headroom, the table's
    baseline is stale and must be pulled down to match reality - a shrink the
    table doesn't reflect is exactly as much a lie as a silent grow, and it
    silently widens the upward band of rule 1a by the same amount.
    """
    actual_total, actual_code = _measure(entry.identifier)
    floor_total = entry.baseline_total - entry.headroom
    floor_code = entry.baseline_code - entry.headroom
    assert actual_total >= floor_total, (
        f"{entry.identifier}: total lines are {actual_total}, baseline is "
        f"{entry.baseline_total} (headroom {entry.headroom}, floor "
        f"{floor_total}) -> LIMIT VERWAIST, bitte baseline nachziehen (the "
        f"table's baseline no longer reflects reality). Lower "
        f"baseline_total to the measured value."
    )
    assert actual_code >= floor_code, (
        f"{entry.identifier}: code lines are {actual_code}, baseline is "
        f"{entry.baseline_code} (headroom {entry.headroom}, floor "
        f"{floor_code}) -> LIMIT VERWAIST, bitte baseline nachziehen (the "
        f"table's baseline no longer reflects reality). Lower "
        f"baseline_code to the measured value."
    )


# --- the extraction budget must expire on schedule ---------------------------


@pytest.mark.parametrize("entry", _RATCHET, ids=[e.identifier for e in _RATCHET])
def test_extraction_budget_is_declared_and_expires(entry: _Entry) -> None:
    """An extraction budget must be justified and must self-destruct.

    The budget is the one sanctioned way the effective ceiling can sit above
    the frozen O.0 value, so it carries three obligations: a reason, an expiry
    step, and actually being gone by then. Once ``_CURRENT_STEP`` reaches
    ``budget_expires_at``, a leftover budget fails here - which is what keeps
    "temporary allowance" from quietly becoming "the new ceiling".
    """
    has_budget = bool(entry.budget_total or entry.budget_code)
    if not has_budget:
        assert not entry.budget_reason and not entry.budget_expires_at, (
            f"{entry.identifier}: budget metadata without a budget - drop the "
            f"leftover reason/expiry fields."
        )
        return

    assert entry.budget_reason, (
        f"{entry.identifier}: an extraction budget needs a reason naming which "
        f"steps consume it."
    )
    assert entry.budget_expires_at in _STEP_ORDER, (
        f"{entry.identifier}: budget_expires_at={entry.budget_expires_at!r} is "
        f"not a known step ({_STEP_ORDER!r})."
    )
    assert entry.budget_expires_at not in _ACTIVE_STEPS, (
        f"{entry.identifier}: the extraction budget "
        f"(+{entry.budget_total}/{entry.budget_code}, {entry.budget_reason}) "
        f"was declared to expire at {entry.budget_expires_at!r}, and "
        f"_CURRENT_STEP={_CURRENT_STEP!r} has reached it. Remove the budget "
        f"and pull ceiling/baseline down to the measured value."
    )


# --- anti-vacuum: a stale table row must fail loudly ------------------------


@pytest.mark.parametrize("entry", _RATCHET, ids=[e.identifier for e in _RATCHET])
def test_ratchet_entry_target_exists(entry: _Entry) -> None:
    """A table row naming a file/method that no longer exists must fail the
    suite, not be silently skipped (e.g. by an empty glob or a swallowed
    exception). ``_measure`` already asserts existence internally; this test
    makes that guarantee an explicit, independently named check.
    """
    _measure(entry.identifier)
