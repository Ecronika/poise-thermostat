"""#16 glue: the surface-RH mean survives its own publication.

The pure step is covered in ``tests/test_surface_mean.py``. What only the real
tick can show is the FEEDBACK: until v0.196.5 the next tick re-read the
published, two-decimal value, which froze the mean inside a ~14 pp dead band.
"""

from __future__ import annotations

import math
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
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
    CONF_OUTDOOR_HUMIDITY_SENSOR,
    CONF_OUTDOOR_SENSOR,
    CONF_TEMP_SENSOR,
    DOMAIN,
)

_TAU_S = 48 * 3600.0


async def _setup(hass: HomeAssistant, *, rh: str = "60") -> Any:
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "21", {"device_class": "temperature"})
    hass.states.async_set("sensor.rh", rh, {"device_class": "humidity"})
    hass.states.async_set("sensor.outdoor", "5", {"device_class": "temperature"})
    hass.states.async_set("sensor.outdoor_rh", "80", {"device_class": "humidity"})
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
            CONF_OUTDOOR_HUMIDITY_SENSOR: "sensor.outdoor_rh",
            CONF_CATEGORY: "II",
            CONF_COMFORT_BASE: 21.0,
            CONF_CLIMATE_MODE: "auto",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


async def test_mean_keeps_moving_through_its_own_publication(
    hass: HomeAssistant,
) -> None:
    coord = await _setup(hass)
    coord.runtime.clock = clock = ManualClock(1000.0)
    hum = coord.runtime.humidity
    hum.surface_rh_mean = hum.surface_rh_mono = None
    await coord.async_refresh()
    x = hum.surface_rh_mean  # seeded with this tick's surface RH
    assert x is not None and hum.surface_rh_mono == 1000.0

    # A stale mean 10 pp above the walls -- well inside the old dead band.
    hum.surface_rh_mean = x + 10.0
    for _ in range(60):
        clock.advance(60.0)
        await coord.async_refresh()

    expected = x + 10.0 * math.exp(-3600.0 / _TAU_S)
    assert hum.surface_rh_mean == pytest.approx(expected, abs=1e-6)
    state = hass.states.get("climate.room")
    assert state is not None
    assert state.attributes["surface_rh_mean"] == round(expected, 2)


async def test_room_sensor_outage_is_not_integrated(hass: HomeAssistant) -> None:
    coord = await _setup(hass)
    coord.runtime.clock = clock = ManualClock(1000.0)
    hum = coord.runtime.humidity
    await coord.async_refresh()
    before = hum.surface_rh_mean

    hass.states.async_set("sensor.room_temp", "unavailable")
    clock.advance(120.0)
    await coord.async_refresh()
    assert hum.surface_rh_mono is None  # the gate dropped the anchor

    hass.states.async_set("sensor.room_temp", "21", {"device_class": "temperature"})
    clock.advance(120.0)
    await coord.async_refresh()
    assert hum.surface_rh_mean == before  # first sample after it only re-anchors
    assert hum.surface_rh_mono == clock.monotonic()


async def test_invalid_humidity_holds_the_mean(hass: HomeAssistant) -> None:
    """A physically impossible RH reading is not a sample (#16 review)."""
    coord = await _setup(hass)
    coord.runtime.clock = clock = ManualClock(1000.0)
    hum = coord.runtime.humidity
    await coord.async_refresh()
    before = hum.surface_rh_mean

    hass.states.async_set("sensor.rh", "130", {"device_class": "humidity"})
    clock.advance(60.0)
    await coord.async_refresh()
    assert hum.surface_rh_mean == before
    assert hum.surface_rh_mono is None


@pytest.mark.parametrize("stored", [73.67879441171442, 80.0])
async def test_mean_survives_a_reload_at_full_precision(
    hass: HomeAssistant, stored: float
) -> None:
    """Save -> decode -> ``ZoneRuntime.restore()`` -> first tick, with a
    full-precision value and with an old two-decimal one."""
    coord = await _setup(hass)
    hum = coord.runtime.humidity
    hum.surface_rh_mean = stored
    hum.surface_rh_mono = None  # the shutdown tick only re-anchors
    coord.runtime.dirty = True
    entry = hass.config_entries.async_entries(DOMAIN)[0]

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    restored = entry.runtime_data
    assert restored is not coord
    assert restored.runtime.humidity.surface_rh_mean == stored  # setup tick: re-anchor
    assert restored.runtime.humidity.surface_rh_mono is not None


async def test_invalid_humidity_on_the_first_tick_seeds_nothing(
    hass: HomeAssistant,
) -> None:
    """A new zone whose first RH reading is impossible publishes no mean and no
    mould advice; the first valid reading then seeds it (#19 re-review)."""
    coord = await _setup(hass, rh="130")
    hum = coord.runtime.humidity
    assert hum.surface_rh_mean is None
    assert hum.surface_rh_mono is None
    attrs = hass.states.get("climate.room").attributes
    assert attrs["surface_rh_mean"] is None
    assert attrs["abs_humidity_gm3"] is None  # no fictitious drying potential
    assert attrs["vent_reason"] != "mold_risk"

    hass.states.async_set("sensor.rh", "60", {"device_class": "humidity"})
    await coord.async_refresh()
    assert hum.surface_rh_mean is not None
    attrs = hass.states.get("climate.room").attributes
    assert attrs["surface_rh_mean"] == round(hum.surface_rh_mean, 2)
