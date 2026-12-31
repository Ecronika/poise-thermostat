"""#27 part 1: a configured room-CO2 sensor reaches the card, and only the card.

The rule table knows CO2 (rule 4, ``open/co2`` at >= 1000 ppm), but part 1 is
display only: the reading is published as the ``co2`` attribute for the card
lamp (ADR-0049 §1) while the advice keeps receiving ``co2=None``. The second
half of that sentence is what this module pins — wiring the sensor must not
quietly switch the CO2 rule on.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import homeassistant.util.dt as dt_util
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.poise.const import (
    CONF_ACTUATOR,
    CONF_CO2_SENSOR,
    CONF_NAME,
    CONF_TEMP_SENSOR,
    DOMAIN,
)


async def _setup(hass: HomeAssistant, co2: str | None) -> MockConfigEntry:
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "21", {"device_class": "temperature"})
    data: dict[str, Any] = {
        CONF_NAME: "Office",
        CONF_TEMP_SENSOR: "sensor.room_temp",
        CONF_ACTUATOR: "climate.trv",
    }
    if co2 is not None:
        hass.states.async_set(
            "sensor.co2", co2, {"device_class": "carbon_dioxide", "unit": "ppm"}
        )
        data[CONF_CO2_SENSOR] = "sensor.co2"
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 20.0,
            "current_temperature": 21.0,
            "min_temp": 5,
            "max_temp": 30,
        },
    )
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="climate.trv", data=data, title="Office"
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _attrs(hass: HomeAssistant) -> dict[str, Any]:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    state = hass.states.get("climate.office")
    assert state is not None
    return dict(state.attributes)


async def test_a_co2_reading_is_shown_but_does_not_advise(
    hass: HomeAssistant,
) -> None:
    await _setup(hass, "1850")
    attrs = await _attrs(hass)
    assert attrs["co2"] == 1850
    # far over rule 4's 1000 ppm, yet the advice must not have changed
    assert attrs.get("vent_reason") != "co2"
    assert attrs.get("vent_action") != "open"


async def test_an_implausible_or_missing_reading_is_no_value(
    hass: HomeAssistant,
) -> None:
    await _setup(hass, "0")  # a failed NDIR cell reads 0, not clean air
    assert (await _attrs(hass))["co2"] is None
    hass.states.async_set("sensor.co2", "unavailable")
    assert (await _attrs(hass))["co2"] is None
    hass.states.async_set("sensor.co2", "640", {"device_class": "carbon_dioxide"})
    assert (await _attrs(hass))["co2"] == 640


async def test_without_a_sensor_the_attribute_stays_empty(
    hass: HomeAssistant,
) -> None:
    await _setup(hass, None)
    assert (await _attrs(hass)).get("co2") is None
