"""#15 package B glue: advice notification and outdoor-RH ladder."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)

from custom_components.poise.const import (
    CONF_ACTUATOR,
    CONF_CATEGORY,
    CONF_CLIMATE_MODE,
    CONF_COMFORT_BASE,
    CONF_HUMIDITY_SENSOR,
    CONF_NAME,
    CONF_OUTDOOR_HUMIDITY_SENSOR,
    CONF_OUTDOOR_SENSOR,
    CONF_TEMP_SENSOR,
    CONF_WEATHER,
    DOMAIN,
    EVENT_VENT_ADVICE,
)
from custom_components.poise.ha import vent_advice
from custom_components.poise.ha.vent_advice import (
    announce_vent_advice,
    outdoor_rh,
    vent_notification,
)
from custom_components.poise.runtime.state import HumidityRuntime

_BIND = SimpleNamespace(zone_name="Bad", entry_id="e1")
_CFG = SimpleNamespace(vent_notify=True)


def _diag(reason: str, level: str = "warn", action: str = "open") -> dict[str, Any]:
    return {
        "vent_action": action,
        "vent_reason": reason,
        "vent_level": level,
        "vent_delta_gm3": 2.6,
    }


async def test_a_reachable_sequence_refreshes_and_dismisses(
    hass: HomeAssistant,
) -> None:
    """moisture_protect -> unchanged -> mold_risk/warn (#15 D escalation) ->
    alert -> warn -> idle: the bus sees only the episode edges, the
    notification every content change."""
    events = async_capture_events(hass, EVENT_VENT_ADVICE)
    hum = HumidityRuntime()
    log = SimpleNamespace(debug=lambda *a, **k: None)
    with (
        patch.object(vent_advice.persistent_notification, "async_create") as create,
        patch.object(vent_advice.persistent_notification, "async_dismiss") as dismiss,
    ):
        for diag in (
            _diag("moisture_protect", "warn"),  # starts: event + notification
            _diag("moisture_protect", "warn"),  # unchanged: nothing
            _diag("mold_risk", "warn"),  # escalated: refresh only
            _diag("mold_risk", "alert"),  # escalation: refresh only
            _diag("mold_risk", "warn"),  # de-escalation: refresh only
            _diag("no_gain", "ok", action="idle"),  # episode ends: event + dismiss
        ):
            announce_vent_advice(hass, hum, diag, _BIND, _CFG, log)  # type: ignore[arg-type]
        await hass.async_block_till_done()
    assert [e.data["action"] for e in events] == ["open", "idle"]
    assert create.call_count == 4
    titles = [c.kwargs["title"] for c in create.call_args_list]
    assert titles == [
        "Poise · Bad",
        "Poise · Bad",
        "Poise · Bad · urgent",
        "Poise · Bad",
    ]
    dismiss.assert_called_once_with(hass, "poise_vent_e1")


@pytest.mark.parametrize(
    ("lang", "title", "message"),
    [
        (
            "de",
            "Poise · Bad · dringend",
            "Lüften empfohlen. Anhaltend hohe Feuchtigkeit an kalten Oberflächen"
            " erhöht das Schimmelrisiko (innen +2,6 g/m³ gegenüber außen).",
        ),
        (
            "en",
            "Poise · Bad · urgent",
            "Airing recommended. Sustained humidity on cold surfaces raises the"
            " mould risk (inside +2.6 g/m³ vs outside).",
        ),
        (
            "fr",  # no French wording: English
            "Poise · Bad · urgent",
            "Airing recommended. Sustained humidity on cold surfaces raises the"
            " mould risk (inside +2.6 g/m³ vs outside).",
        ),
    ],
)
def test_notification_wording_follows_the_language(
    lang: str, title: str, message: str
) -> None:
    assert vent_notification(lang, "Bad", "mold_risk", "alert", 2.6) == (title, message)


def test_close_advice_and_warn_level_wording() -> None:
    title, message = vent_notification("de-DE", "Bad", "mold_guard", "warn", None)
    assert title == "Poise · Bad"
    assert message.startswith("Fenster schließen (Schimmelschutz). Weiteres Lüften")


def test_weather_fallback_is_read_only_when_needed() -> None:
    calls: list[str] = []
    reader = SimpleNamespace(
        read=lambda _e: 85.0, attr_number=lambda _e, _k: calls.append("w") or 75.0
    )
    bindings = SimpleNamespace(outdoor_humidity="sensor.out_rh", weather="weather.x")
    assert outdoor_rh(reader, bindings) == 85.0  # type: ignore[arg-type]
    assert calls == []


@pytest.mark.parametrize(
    ("sensor", "weather", "used"),
    [
        (85.0, 75.0, 85.0),
        (-10.0, 75.0, 75.0),
        (130.0, 75.0, 75.0),
        (None, 75.0, 75.0),  # unavailable
        (85.0, None, 85.0),
        (-10.0, 130.0, None),  # both invalid: no drying potential
    ],
)
def test_outdoor_rh_ladder_skips_impossible_values(
    sensor: float | None, weather: float | None, used: float | None
) -> None:
    reader = SimpleNamespace(read=lambda _e: sensor, attr_number=lambda _e, _k: weather)
    bindings = SimpleNamespace(outdoor_humidity="sensor.out_rh", weather="weather.x")
    assert outdoor_rh(reader, bindings) == used  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("sensor", "weather_state", "weather_rh"),
    [
        ("-10", "cloudy", 130),  # both impossible
        ("unavailable", "unknown", 75),  # unknown weather: stale attribute
        ("-10", "unknown", 75),
    ],
)
async def test_no_valid_outdoor_rh_gives_no_drying_potential(
    hass: HomeAssistant, sensor: str, weather_state: str, weather_rh: int
) -> None:
    """End to end: no valid outdoor humidity (impossible values, or a weather
    entity that is ``unknown``) -> no outdoor absolute humidity, so no
    moisture advice."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "21", {"device_class": "temperature"})
    hass.states.async_set("sensor.rh", "65", {"device_class": "humidity"})
    hass.states.async_set("sensor.outdoor", "5", {"device_class": "temperature"})
    hass.states.async_set("sensor.outdoor_rh", sensor, {"device_class": "humidity"})
    hass.states.async_set("weather.home", weather_state, {"humidity": weather_rh})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 20.0,
            "current_temperature": 21.0,
        },
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="climate.trv",
        title="Room",
        data={
            CONF_NAME: "Room",
            CONF_TEMP_SENSOR: "sensor.room_temp",
            CONF_ACTUATOR: "climate.trv",
            CONF_HUMIDITY_SENSOR: "sensor.rh",
            CONF_OUTDOOR_SENSOR: "sensor.outdoor",
            CONF_OUTDOOR_HUMIDITY_SENSOR: "sensor.outdoor_rh",
            CONF_WEATHER: "weather.home",
            CONF_CATEGORY: "II",
            CONF_COMFORT_BASE: 21.0,
            CONF_CLIMATE_MODE: "auto",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    attrs = hass.states.get("climate.room").attributes
    assert attrs["abs_humidity_gm3"] is not None  # the room side is fine
    assert attrs["abs_humidity_out_gm3"] is None
    assert attrs["vent_reason"] not in ("moisture_out", "moisture_protect", "mold_risk")
