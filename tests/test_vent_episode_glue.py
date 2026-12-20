"""#15 E2: the shadow seam of the episode machine and its stored form."""

from __future__ import annotations

from custom_components.poise.comfort.vent_episode import (
    EpisodeState,
    episode_from_dict,
    episode_to_dict,
)
from custom_components.poise.estimation.thermal_ekf import ThermalEKF
from custom_components.poise.ha.vent_episode_glue import (
    MAX_GAP_MIN,
    shadow_episode,
    window_reading,
)
from custom_components.poise.persistence import codec
from custom_components.poise.runtime.state import HumidityRuntime
from custom_components.poise.runtime.tick_inputs import BinarySensorSnapshot

_OPEN = BinarySensorSnapshot("binary_sensor.w", True, True)
_SHUT = BinarySensorSnapshot("binary_sensor.w", False, True)
_GONE = BinarySensorSnapshot("binary_sensor.w", None, False)
_ASK = {
    "vent_action": "open",
    "vent_reason": "moisture_protect",
    "vent_level": "warn",
    "rh_max_safe": 60.0,
    "vent_delta_gm3": 4.0,
}


def test_the_window_reading_says_what_each_source_can_prove() -> None:
    assert window_reading([_OPEN, _GONE], window_open=False, bypass=False) == (
        "open",
        "contact",
    )
    assert window_reading([_SHUT], window_open=True, bypass=False) == (
        "closed",
        "contact",
    )
    assert window_reading([_SHUT, _GONE], window_open=False, bypass=False)[0] == (
        "unknown"
    )
    # #26 review: a contact out of service hands over to the slope detector
    assert window_reading([_SHUT, _GONE], window_open=True, bypass=False) == (
        "likely_open",
        "slope",
    )
    assert window_reading([], window_open=True, bypass=False) == (
        "likely_open",
        "slope",
    )
    assert window_reading([_OPEN], window_open=True, bypass=True)[1] == "bypass"


def _tick(hum: HumidityRuntime, now: float, band: dict[str, object], *contacts):
    out = shadow_episode(
        hum, band, rh=65.0, contacts=contacts, window_open=False, bypass=False, now=now
    )
    # what ``announce_vent_advice`` folds back after the shadow
    hum.vent_last_action = str(band.get("vent_action", "idle"))
    hum.vent_last_reason = str(band.get("vent_reason", ""))
    hum.vent_last_level = str(band.get("vent_level", "ok"))
    return out


def _stats(out: dict[str, object]) -> dict[str, int]:
    stats = out["vent_episode_stats"]
    assert isinstance(stats, dict)
    return stats


def test_the_shadow_counts_like_for_like() -> None:
    """#26 review: bus edges against first asks, a notification refresh and a
    reminder each in their own column."""
    hum = HumidityRuntime()
    first = _tick(hum, 0.0, _ASK, _SHUT)
    assert (first["vent_phase"], first["vent_prompt"]) == ("requested", True)
    # the level rises inside the episode: a refresh, no new edge
    alert = {**_ASK, "vent_reason": "mold_risk", "vent_level": "alert"}
    minute = 1
    for minute in range(1, 120):  # long enough for the machine to remind
        _tick(hum, minute * 60.0, alert, _SHUT)
    stats = _stats(_tick(hum, (minute + 1) * 60.0, alert, _SHUT))
    assert stats["legacy_open_edges"] == 1
    assert stats["legacy_notification_updates"] == 1
    assert stats["episode_open_prompts"] == 1
    assert stats["episode_reminders"] >= 1
    assert stats["episodes"] == 1
    assert stats["legacy_close_edges"] == stats["episode_close_prompts"] == 0


def test_an_escalation_is_counted_as_such_not_as_a_reminder() -> None:
    hum = HumidityRuntime()
    _tick(hum, 0.0, _ASK, _SHUT)
    _tick(hum, 60.0, _ASK, _OPEN)
    _tick(hum, 120.0, _ASK, _OPEN)
    done = {**_ASK, "vent_action": "close", "vent_reason": "target_reached"}
    done["vent_level"] = "ok"
    stats = _stats(_tick(hum, 180.0, done, _OPEN))
    assert (stats["legacy_close_edges"], stats["episode_close_prompts"]) == (1, 1)
    floor = {**done, "vent_reason": "thermal_floor", "vent_level": "warn"}
    out = _tick(hum, 240.0, floor, _OPEN)
    stats = _stats(out)
    assert out["vent_prompt"] is True
    assert stats["episode_escalations"] == 1
    assert (stats["episode_close_prompts"], stats["episode_reminders"]) == (1, 0)
    # the table fires no new bus edge (close -> close), it refreshes the note
    assert stats["legacy_close_edges"] == 1


def test_the_idle_cause_reads_the_band_inputs() -> None:
    """#26 review: ``fabric_heated`` needs the edge flag, which only the band
    knows — the shadow must not drop it."""
    hum = HumidityRuntime()
    quiet = {
        "vent_action": "idle",
        "vent_reason": "no_gain",
        "vent_level": "ok",
        "vent_idle_inputs": {
            "room_over_safe": True,
            "outside_drier": True,
            "cool_edge_protected": True,
        },
    }
    assert _tick(hum, 0.0, quiet, _SHUT)["vent_idle_cause"] == "fabric_heated"


def test_a_restart_mid_cooldown_keeps_the_elapsed_rest() -> None:
    """S07: 47 of 120 minutes rested before the restart stay rested."""
    state = EpisodeState(
        phase="cooldown",
        episode_id=1,
        owner="moisture_protect",
        cooldown_for_min=120.0,
        cooldown_scope="moisture",
        outcome="performed",
        opened_seen=True,
        open_min=5.0,
        phase_min=47.0,
        open_level="warn",
    )
    restored = episode_from_dict(episode_to_dict(state))
    assert restored == state
    hum = HumidityRuntime(vent_episode=restored)
    out = _tick(hum, 9_999.0, _ASK, _SHUT)  # first tick after the restart
    assert hum.vent_episode.phase_min == 47.0  # the reload aged nothing
    # S10: the rested need does not ring again after the reload
    assert (out["vent_phase"], out["vent_prompt"]) == ("cooldown", False)


def test_a_restart_mid_airing_credits_no_open_time() -> None:
    """S09: the restart gap is unobserved; only ticks after it count."""
    hum = HumidityRuntime()
    _tick(hum, 0.0, _ASK, _SHUT)
    for minute in range(1, 4):
        _tick(hum, minute * 60.0, _ASK, _OPEN)
    before = hum.vent_episode.open_min
    restored = episode_from_dict(episode_to_dict(hum.vent_episode))
    assert restored is not None
    fresh = HumidityRuntime(vent_episode=restored)  # no monotonic anchor
    _tick(fresh, 50_000.0, _ASK, _OPEN)
    assert fresh.vent_episode.open_min == before
    _tick(fresh, 50_060.0, _ASK, _OPEN)
    assert abs(fresh.vent_episode.open_min - (before + 1.0)) < 1e-9


def test_unobserved_time_ages_nothing() -> None:
    hum = HumidityRuntime()
    _tick(hum, 0.0, _ASK, _SHUT)
    _tick(hum, 60.0, _ASK, _OPEN)  # opened on the request
    late = _tick(hum, 60.0 + (MAX_GAP_MIN + 1.0) * 60.0, _ASK, _OPEN)
    assert late["vent_phase"] == "ventilating"
    assert hum.vent_episode.open_min == 0.0  # the gap credited no open time


def test_a_failing_shadow_costs_only_its_own_keys() -> None:
    broken = [object()]  # no .available: the reading raises inside the shadow
    out = shadow_episode(
        HumidityRuntime(),
        dict(_ASK),
        rh=65.0,
        contacts=broken,  # type: ignore[arg-type]
        window_open=False,
        bypass=False,
        now=0.0,
    )
    assert out == {}


def test_the_stored_episode_is_strict() -> None:
    state = EpisodeState(
        phase="cooldown", outcome="performed", open_min=3.0, opened_seen=True
    )
    assert episode_from_dict(episode_to_dict(state)) == state
    assert episode_from_dict({}) == EpisodeState()  # additive: defaults
    # a protection abort may end an episode before any airing
    aborted = EpisodeState(phase="cooldown", outcome="aborted")
    assert episode_from_dict(episode_to_dict(aborted)) == aborted
    for bad in (
        {"phase": "nonsense"},
        {"open_min": -1.0},
        {"open_min": float("nan")},
        {"episode_id": True},
        {"level": "panic"},
        [],
        # #26 review: values in range but impossible together
        {"phase": "cooldown", "outcome": "nonsense"},
        {"outcome": "performed"},  # an outcome outside the cooldown
        {"pending_reason": "co2"},  # a leftover note outside the cooldown
        {"window_prev": "ajar"},
        {"phase": "cooldown", "cooldown_scope": "moisture_out"},
        {"phase": "ventilating"},  # airing without an observed opening
        {"open_min": 3.0},  # open time without an observed opening
        # an airing outcome without its airing (re-review): not reachable
        {"phase": "cooldown", "outcome": "performed", "cooldown_scope": "moisture"},
        {"phase": "cooldown", "outcome": "completed", "opened_seen": True},
    ):
        assert episode_from_dict(bad) is None, bad


def test_the_codec_restores_the_episode_and_rejects_bad_counters() -> None:
    state = EpisodeState(
        phase="cooldown",
        episode_id=2,
        outcome="unconfirmed",
        opened_seen=True,
        open_min=4.0,
    )
    payload = {
        "ekf": ThermalEKF().to_dict(),
        "vent_episode": episode_to_dict(state),
        "vent_episode_stats": {"prompts": 3},
    }
    diag = codec.decode(payload, now_wall=0.0).diagnostics
    assert (diag.vent_episode, diag.vent_episode_stats) == (state, {"prompts": 3})
    bad = codec.decode(
        {**payload, "vent_episode_stats": {"prompts": -1}}, now_wall=0.0
    ).diagnostics
    assert bad.vent_episode_stats is None


def test_keep_it_shut_is_counted_apart_from_a_request_to_close() -> None:
    """Re-review: ``discourage`` is no close request, on either side."""
    hum = HumidityRuntime()
    shut = {**_ASK, "vent_action": "discourage", "vent_reason": "thermal_floor"}
    out = _tick(hum, 0.0, shut, _SHUT)
    stats = _stats(out)
    assert stats["legacy_discourage_edges"] == 1
    assert stats["legacy_close_edges"] == stats["episode_close_prompts"] == 0
    assert out["vent_episode_action"] == "discourage"
    assert out["vent_prompt"] is False  # shown, never rung
