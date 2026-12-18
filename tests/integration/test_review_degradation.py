"""Review degradation glue (P3-18): an actuator dropping out then recovering
resumes writes, and a humidity sensor drop-out surfaces the
``mould_protection_inactive`` repair issue (mould protection silently disabled).

CI-only: needs a modern HA runtime (see conftest); the sandbox HA skips this dir.
"""

from __future__ import annotations

from typing import Any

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
    CONF_COMFORT_WEIGHT,
    CONF_CONTROLS_BOILER,
    CONF_HUMIDITY_SENSOR,
    CONF_NAME,
    CONF_OPERATIVE_INPUT,
    CONF_OPTIMAL_START,
    CONF_SETBACK_DELTA,
    CONF_TEMP_SENSOR,
    DOMAIN,
    UNAVAILABLE_REPORT_AFTER_S,
)


def _room_data(**extra: Any) -> dict[str, Any]:
    return {
        CONF_NAME: "Test Room",
        CONF_TEMP_SENSOR: "sensor.room_temp",
        CONF_ACTUATOR: "climate.trv",
        CONF_CATEGORY: "II",
        CONF_COMFORT_BASE: 21.0,
        CONF_CLIMATE_MODE: "auto",
        CONF_COMFORT_WEIGHT: 70,
        CONF_SETBACK_DELTA: 3.0,
        CONF_OPTIMAL_START: True,
        CONF_OPERATIVE_INPUT: False,
        CONF_CONTROLS_BOILER: False,
        **extra,
    }


def _actuator(hass: HomeAssistant, *, sp: float, room: float) -> None:
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": sp,
            "current_temperature": room,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
        },
    )


async def _setup(hass: HomeAssistant, *, data: dict[str, Any]) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="climate.trv", data=data, title="Test Room"
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_p3_18a_actuator_dropout_then_recovery_resumes_writes(
    hass: HomeAssistant,
) -> None:
    """P3-18(a): an actuator going unavailable is not written to; once it comes
    back the coordinator resumes writing setpoints to it."""
    hass.states.async_set(
        "sensor.room_temp",
        "18.0",
        {"device_class": "temperature", "unit_of_measurement": "°C"},
    )
    _actuator(hass, sp=10.0, room=18.0)  # parked low -> a write is due
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    entry = await _setup(hass, data=_room_data())
    coord: Any = entry.runtime_data

    # the device drops off the network.
    hass.states.async_set("climate.trv", "unavailable", {})
    set_temp = async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    for _ in range(2):
        await coord.async_refresh()
        await hass.async_block_till_done()
    assert not set_temp, "a dead actuator must not be written to"

    # the device recovers -> writes resume.
    _actuator(hass, sp=10.0, room=18.0)
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert set_temp, "writes must resume once the actuator is back"
    assert set_temp[-1].data["entity_id"] == "climate.trv"


async def test_p3_18b_humidity_dropout_disables_mould_protection(
    hass: HomeAssistant,
) -> None:
    """P3-18(b): a configured humidity sensor dropping out (no RH -> no mould
    floor) raises ``mould_protection_inactive`` once the outage lasts the report
    delay — a restart or a radio blip raises nothing — and it clears on
    recovery."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set(
        "sensor.room_temp",
        "21.0",
        {"device_class": "temperature", "unit_of_measurement": "°C"},
    )
    hass.states.async_set(
        "sensor.room_rh",
        "60",
        {"device_class": "humidity", "unit_of_measurement": "%"},
    )
    _actuator(hass, sp=21.0, room=21.0)
    entry = await _setup(
        hass, data=_room_data(**{CONF_HUMIDITY_SENSOR: "sensor.room_rh"})
    )
    coord: Any = entry.runtime_data
    coord.runtime.clock = clock = ManualClock(1000.0)
    issue_id = f"mould_protection_inactive_{entry.entry_id}"

    async def _tick() -> bool:
        await coord.async_refresh()
        await hass.async_block_till_done()
        return ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    assert not await _tick()

    # a blip shorter than the delay (a restart) stays silent, then recovers.
    hass.states.async_set("sensor.room_rh", "unknown", {})
    assert not await _tick()
    clock.advance(UNAVAILABLE_REPORT_AFTER_S - 1)
    assert not await _tick()
    clock.advance(1)
    hass.states.async_set(
        "sensor.room_rh",
        "60",
        {"device_class": "humidity", "unit_of_measurement": "%"},
    )
    assert not await _tick()
    assert coord.runtime.humidity.rh_unavailable_since is None

    # the humidity sensor drops off -> mould protection can't compute a floor;
    # the clock restarted with the recovery, so the delay counts afresh.
    hass.states.async_set("sensor.room_rh", "unavailable", {})
    assert not await _tick()
    clock.advance(UNAVAILABLE_REPORT_AFTER_S - 1)
    assert not await _tick()
    clock.advance(1)
    assert await _tick()

    # recovery clears the issue.
    hass.states.async_set(
        "sensor.room_rh",
        "60",
        {"device_class": "humidity", "unit_of_measurement": "%"},
    )
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


_RH = {"device_class": "humidity", "unit_of_measurement": "%"}
_TEMP = {"device_class": "temperature", "unit_of_measurement": "°C"}


async def _rh_zone(hass: HomeAssistant, rh: str = "60") -> tuple[Any, Any]:
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "21.0", _TEMP)
    hass.states.async_set("sensor.room_rh", rh, _RH if rh == "60" else {})
    _actuator(hass, sp=21.0, room=21.0)
    entry = await _setup(
        hass, data=_room_data(**{CONF_HUMIDITY_SENSOR: "sensor.room_rh"})
    )
    return entry, entry.runtime_data


def _mould_issue(hass: HomeAssistant, entry: Any) -> bool:
    issue_id = f"mould_protection_inactive_{entry.entry_id}"
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def _set(hass: HomeAssistant, coord: Any, *, temp: str, rh: str) -> None:
    """Both readings, then one tick (the clock is advanced BEFORE, since a
    temperature change may itself trigger a refresh)."""
    up = "unavailable"
    hass.states.async_set("sensor.room_temp", temp, _TEMP if temp != up else {})
    hass.states.async_set("sensor.room_rh", rh, _RH if rh != up else {})
    await coord.async_refresh()
    await hass.async_block_till_done()


async def test_humidity_missing_at_setup_waits_the_report_delay(
    hass: HomeAssistant,
) -> None:
    """Review of #22 (P3): the restart case itself — a humidity sensor not yet
    up when the zone starts raises nothing until the delay has passed."""
    entry, coord = await _rh_zone(hass, rh="unavailable")
    since = coord.runtime.humidity.rh_unavailable_since
    assert since is not None
    assert not _mould_issue(hass, entry)
    coord.runtime.clock = clock = ManualClock(since)
    clock.advance(UNAVAILABLE_REPORT_AFTER_S - 1)
    await _set(hass, coord, temp="21.0", rh="unavailable")
    assert not _mould_issue(hass, entry)
    clock.advance(2)  # real-monotonic base: keep clear of float rounding
    await _set(hass, coord, temp="21.0", rh="unavailable")
    assert _mould_issue(hass, entry)


async def test_humidity_clock_runs_through_a_room_sensor_outage(
    hass: HomeAssistant,
) -> None:
    """Review of #22 (P2, scenario B): a humidity reading that returns while
    the room temperature is out restarts the clock, so a later short dropout
    raises nothing."""
    entry, coord = await _rh_zone(hass)
    coord.runtime.clock = clock = ManualClock(1000.0)
    await _set(hass, coord, temp="21.0", rh="unavailable")  # t = 0
    clock.advance(60.0)
    await _set(hass, coord, temp="unavailable", rh="60")  # back, temp out
    assert coord.runtime.humidity.rh_unavailable_since is None
    clock.advance(90.0)
    await _set(hass, coord, temp="unavailable", rh="unavailable")  # t = 150
    clock.advance(30.0)
    await _set(hass, coord, temp="21.0", rh="unavailable")  # t = 180
    assert not _mould_issue(hass, entry)  # out for 30 s, not 180 s
    clock.advance(UNAVAILABLE_REPORT_AFTER_S - 30.0)
    await _set(hass, coord, temp="21.0", rh="unavailable")
    assert _mould_issue(hass, entry)


async def test_humidity_repair_follows_the_sensor_during_a_room_outage(
    hass: HomeAssistant,
) -> None:
    """Review of #22 (P2, scenarios A and C): with both sensors out the
    humidity repair still appears after the delay, and it clears as soon as
    the humidity returns, without waiting for the room temperature."""
    entry, coord = await _rh_zone(hass)
    coord.runtime.clock = clock = ManualClock(1000.0)
    await _set(hass, coord, temp="unavailable", rh="unavailable")
    assert not _mould_issue(hass, entry)
    clock.advance(UNAVAILABLE_REPORT_AFTER_S)
    await _set(hass, coord, temp="unavailable", rh="unavailable")
    assert _mould_issue(hass, entry)
    clock.advance(60.0)
    await _set(hass, coord, temp="unavailable", rh="60")
    assert not _mould_issue(hass, entry)
