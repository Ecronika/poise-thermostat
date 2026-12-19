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
    assert window_reading([], window_open=True, bypass=False) == (
        "likely_open",
        "slope",
    )
    assert window_reading([_OPEN], window_open=True, bypass=True)[1] == "bypass"


def _tick(hum: HumidityRuntime, now: float, band: dict[str, object], *contacts):
    out = shadow_episode(
        hum, band, rh=65.0, contacts=contacts, window_open=False, bypass=False, now=now
    )
    hum.vent_last_action = str(band.get("vent_action", "idle"))  # the B edge
    return out


def test_the_shadow_counts_what_the_table_and_the_machine_would_ring() -> None:
    hum = HumidityRuntime()
    first = _tick(hum, 0.0, _ASK, _SHUT)
    assert (first["vent_phase"], first["vent_prompt"]) == ("requested", True)
    for minute in range(1, 4):  # the open advice stands: no new edges
        _tick(hum, minute * 60.0, _ASK, _SHUT)
    stats = _tick(hum, 240.0, _ASK, _SHUT)["vent_episode_stats"]
    assert (stats["legacy_asks"], stats["episodes"]) == (1, 1)
    assert stats["prompts"] >= 1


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
    state = EpisodeState(phase="cooldown", outcome="performed", open_min=3.0)
    assert episode_from_dict(episode_to_dict(state)) == state
    assert episode_from_dict({}) == EpisodeState()  # additive: defaults
    for bad in (
        {"phase": "nonsense"},
        {"open_min": -1.0},
        {"open_min": float("nan")},
        {"episode_id": True},
        {"level": "panic"},
        [],
    ):
        assert episode_from_dict(bad) is None, bad


def test_the_codec_restores_the_episode_and_rejects_bad_counters() -> None:
    state = EpisodeState(phase="cooldown", episode_id=2, outcome="unconfirmed")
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
