"""#17 / #18 glue: the VTT dose survives a restart and runs on real time."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.poise.clock import ManualClock
from custom_components.poise.const import (
    CONF_ACTUATOR,
    CONF_CATEGORY,
    CONF_CLIMATE_MODE,
    CONF_COMFORT_BASE,
    CONF_HUMIDITY_SENSOR,
    CONF_NAME,
    CONF_OUTDOOR_SENSOR,
    CONF_TEMP_SENSOR,
    DOMAIN,
    UNAVAILABLE_REPORT_AFTER_S,
)

_MIN_H = 60.0 / 3600.0


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "21", {"device_class": "temperature"})
    hass.states.async_set("sensor.rh", "40", {"device_class": "humidity"})
    hass.states.async_set("sensor.outdoor", "5", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 20.0,
            "current_temperature": 21.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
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
            CONF_CATEGORY: "II",
            CONF_COMFORT_BASE: 21.0,
            CONF_CLIMATE_MODE: "auto",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _plant(coord: Any, index: float, wet: float, dry: float, engaged: bool) -> None:
    hum = coord.runtime.humidity
    hum.mould_index, hum.mould_wet_hours, hum.mould_dry_hours = index, wet, dry
    hum.mould_engaged = engaged
    hum.mould_mono = None  # the shutdown tick books nothing
    coord.runtime.dirty = True


async def _reload(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    old = entry.runtime_data
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data is not old
    return entry.runtime_data


async def test_dose_and_carry_survive_a_reload(hass: HomeAssistant) -> None:
    """#17: before, every restart returned the dose to 1.0 / 0 h."""
    entry = await _setup(hass)
    _plant(entry.runtime_data, 1.8, 0.0, 2.5, True)
    hum = (await _reload(hass, entry)).runtime.humidity
    # the setup tick has no time anchor yet: it books nothing (#18)
    assert (hum.mould_index, hum.mould_wet_hours, hum.mould_dry_hours) == (
        1.8,
        0.0,
        2.5,
    )
    assert hum.mould_engaged is True
    attrs = hass.states.get("climate.room").attributes
    assert attrs["mould_engaged"] is True  # held by the hysteresis at 1.8


async def test_restart_during_a_humidity_outage_keeps_the_carry(
    hass: HomeAssistant,
) -> None:
    """#17: index 1.8 inside the hysteresis band, humidity drops out, HA
    restarts, the sensor returns — protection continues."""
    entry = await _setup(hass)
    coord = entry.runtime_data
    _plant(coord, 1.8, 0.0, 2.5, True)
    hass.states.async_set("sensor.rh", "unavailable")
    await coord.async_refresh()
    hum = coord.runtime.humidity
    assert hum.mould_engaged is True  # carry kept while blind
    attrs = hass.states.get("climate.room").attributes
    assert attrs["mould_engaged"] is False  # ...but it is no floor
    assert attrs["mould_reason"] == "no_humidity"

    coord.runtime.dirty = True
    coord = await _reload(hass, entry)  # saved during the outage
    assert coord.runtime.humidity.mould_engaged is True

    hass.states.async_set("sensor.rh", "40", {"device_class": "humidity"})
    await coord.async_refresh()
    assert coord.runtime.humidity.mould_engaged is True
    assert hass.states.get("climate.room").attributes["mould_engaged"] is True


async def test_dose_runs_on_real_elapsed_time(hass: HomeAssistant) -> None:
    """#18: same-instant refreshes book nothing, a minute books a minute, a
    room-sensor outage and a gap > 5 min book nothing."""
    entry = await _setup(hass)
    coord = entry.runtime_data
    coord.runtime.clock = clock = ManualClock(1000.0)
    hum = coord.runtime.humidity
    await coord.async_refresh()  # anchors (clock swap = new time base)
    hum.mould_mono = clock.monotonic()
    dry0 = hum.mould_dry_hours

    await coord.async_refresh()
    await coord.async_refresh()
    assert hum.mould_dry_hours == dry0  # same instant: nothing

    clock.advance(60.0)
    await coord.async_refresh()
    assert hum.mould_dry_hours == pytest.approx(dry0 + _MIN_H)

    # advance FIRST: a state change may trigger a listener refresh at once
    clock.advance(60.0)
    hass.states.async_set("sensor.room_temp", "unavailable")
    await coord.async_refresh()
    assert hum.mould_mono is None  # the gate dropped the anchor
    clock.advance(120.0)
    hass.states.async_set("sensor.room_temp", "21", {"device_class": "temperature"})
    await coord.async_refresh()
    assert hum.mould_dry_hours == pytest.approx(dry0 + _MIN_H)  # outage skipped

    clock.advance(301.0)
    await coord.async_refresh()
    assert hum.mould_dry_hours == pytest.approx(dry0 + _MIN_H)  # gap skipped
    clock.advance(60.0)
    await coord.async_refresh()
    assert hum.mould_dry_hours == pytest.approx(dry0 + 2 * _MIN_H)


async def test_impossible_humidity_is_no_reading(hass: HomeAssistant) -> None:
    """#17: 130 % RH is treated like an unavailable sensor by every consumer:
    dose frozen, protection-inactive repair raised, no absolute humidity."""
    entry = await _setup(hass)
    coord = entry.runtime_data
    coord.runtime.clock = clock = ManualClock(1000.0)
    hum = coord.runtime.humidity
    before = (hum.mould_index, hum.mould_wet_hours, hum.mould_dry_hours)
    clock.advance(60.0)
    hass.states.async_set("sensor.rh", "130", {"device_class": "humidity"})
    await coord.async_refresh()
    assert (hum.mould_index, hum.mould_wet_hours, hum.mould_dry_hours) == before
    attrs = hass.states.get("climate.room").attributes
    assert attrs["mould_reason"] == "no_humidity"
    assert attrs["abs_humidity_gm3"] is None
    issue_id = f"mould_protection_inactive_{entry.entry_id}"
    # the repair follows the shared report delay, like a dropped sensor
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    clock.advance(UNAVAILABLE_REPORT_AFTER_S)
    await coord.async_refresh()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_substituted_room_temperature_books_no_dose(
    hass: HomeAssistant,
) -> None:
    """#18 review: an implausible room reading (85 °C) is replaced by the last
    good value; that substitute is no observation, so the dose holds."""
    entry = await _setup(hass)
    coord = entry.runtime_data
    coord.runtime.clock = clock = ManualClock(1000.0)
    hum = coord.runtime.humidity
    await coord.async_refresh()
    hum.mould_mono = clock.monotonic()
    before = (hum.mould_index, hum.mould_wet_hours, hum.mould_dry_hours)

    for _ in range(3):
        clock.advance(60.0)
        hass.states.async_set("sensor.room_temp", "85", {"device_class": "temperature"})
        await coord.async_refresh()
        assert (hum.mould_index, hum.mould_wet_hours, hum.mould_dry_hours) == before
        assert hum.mould_mono is None

    clock.advance(60.0)
    hass.states.async_set("sensor.room_temp", "21", {"device_class": "temperature"})
    await coord.async_refresh()
    assert hum.mould_dry_hours == before[2]  # the first real reading re-anchors
    assert hum.mould_mono == clock.monotonic()
