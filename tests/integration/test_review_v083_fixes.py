"""Integration tests pinning the P0 fixes from the external v0.83 review.

H1 — a cooling-capable actuator must be nudged into ``cool`` (not ``heat``) and
     receive the cool setpoint when Poise decides to cool.
H3 — the system hub must drop a zone whose coordinator's last update failed
     (``last_update_success`` is False) instead of calling for heat on stale data.
H2 — with an identified model and optimal-stop enabled, the comfort-phase coast
     branch is reachable (a model is built during comfort, not only during setback).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import attr
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.poise.clock import ManualClock
from custom_components.poise.const import (
    CONF_ACTUATOR,
    CONF_BOILER_COUNT_THRESHOLD,
    CONF_CATEGORY,
    CONF_CLIMATE_MODE,
    CONF_COMFORT_BASE,
    CONF_COMFORT_END,
    CONF_COMFORT_START,
    CONF_COMFORT_WEIGHT,
    CONF_CONTROLS_BOILER,
    CONF_ENTRY_TYPE,
    CONF_NAME,
    CONF_OPERATIVE_INPUT,
    CONF_OPTIMAL_START,
    CONF_OUTDOOR_SENSOR,
    CONF_SETBACK_DELTA,
    CONF_TEMP_SENSOR,
    DOMAIN,
    ENTRY_TYPE_SYSTEM,
    UNAVAILABLE_REPORT_AFTER_S,
    UNAVAILABLE_SAFE_AFTER_S,
)
from custom_components.poise.estimation.tau_trust import TauTrust


def _base(**extra: Any) -> dict[str, Any]:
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


async def _setup(hass: HomeAssistant, data: dict[str, Any]) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="climate.trv", data=data, title="Test Room"
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


# --------------------------------------------------------------------------- H1
async def test_cooling_nudges_cool_not_heat(hass: HomeAssistant) -> None:
    """H1: when Poise cools, it commands set_hvac_mode('cool'), never 'heat'."""
    set_temp = async_mock_service(hass, "climate", "set_temperature")
    set_hvac = async_mock_service(hass, "climate", "set_hvac_mode")
    # hot room + warm outside (clears the cool>=16 °C outdoor lockout) + a
    # cool-capable TRV left in 'off' so the mode nudge fires.
    hass.states.async_set("sensor.room_temp", "33.0", {"device_class": "temperature"})
    hass.states.async_set("sensor.outdoor", "30.0", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "off",
        {
            "hvac_modes": ["heat", "cool", "off"],
            "temperature": 24.0,
            "current_temperature": 33.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 35,
        },
    )
    await _setup(
        hass,
        _base(
            **{CONF_CLIMATE_MODE: "cool_only", CONF_OUTDOOR_SENSOR: "sensor.outdoor"}
        ),
    )

    cool_nudges = [c for c in set_hvac if c.data.get("hvac_mode") == "cool"]
    heat_nudges = [c for c in set_hvac if c.data.get("hvac_mode") == "heat"]
    assert cool_nudges, "cooling did not nudge the actuator into 'cool'"
    assert not heat_nudges, "cooling wrongly nudged the actuator into 'heat'"
    assert set_temp, "no setpoint written while cooling"
    # the cool setpoint is below the hot room, not floored up to a heat target
    assert set_temp[-1].data["temperature"] < 33.0


# --------------------------------------------------------------------------- H3
async def test_hub_drops_zone_with_failed_update(hass: HomeAssistant) -> None:
    """H3: a zone whose last coordinator update failed is excluded from the hub."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "16.0", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 21.0,
            "current_temperature": 16.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
        },
    )
    zone = await _setup(hass, _base(**{CONF_CONTROLS_BOILER: True}))

    hub = MockConfigEntry(
        domain=DOMAIN,
        unique_id="poise_system",
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_SYSTEM, CONF_BOILER_COUNT_THRESHOLD: 1},
        title="Poise System",
    )
    hub.add_to_hass(hass)
    assert await hass.config_entries.async_setup(hub.entry_id)
    await hass.async_block_till_done()

    # cold room → the healthy zone calls for heat and the hub counts it
    await hub.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hub.runtime_data.data["controlling_zones"] >= 1

    # now the zone's coordinator update fails (sensor/actuator glitch): the hub
    # must NOT keep calling for heat on the stale snapshot
    zone.runtime_data.last_update_success = False
    await hub.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hub.runtime_data.data["controlling_zones"] == 0


# --------------------------------------------------------------------------- H2
async def test_optimal_stop_coast_reachable_in_comfort(hass: HomeAssistant) -> None:
    """H2: an identified EKF builds a model during comfort, enabling the coast path.

    Before the fix the model was only built during setback, so the comfort-phase
    coast branch (optimal-stop) was dead. We force identification and assert the
    coordinator computes a coast decision (``coasting`` present) without error.
    """
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "22.0", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 21.0,
            "current_temperature": 22.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
        },
    )
    entry = await _setup(hass, _base())
    coord = entry.runtime_data

    # force the EKF past its identification gate (as the closed-loop harness does)
    ekf = coord.runtime.learning.ekf
    ekf.n_idle = 1000
    ekf.n_heating = 1000
    ekf.p[0][0] = 0.01
    assert ekf.identified is True

    await coord.async_refresh()
    await hass.async_block_till_done()

    # the comfort tick reached the coast logic and produced a boolean decision
    assert coord.data.get("coasting") in (True, False)
    assert coord.data.get("available") is True


# ----------------------------------------------------- Silver: log-when-unavailable
async def test_sensor_loss_and_recovery_log_once_each(
    hass: HomeAssistant, caplog
) -> None:
    """A lost room sensor logs WARNING once, recovery logs INFO once (not per tick)."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "20.0", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 20.0,
            "current_temperature": 20.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
        },
    )
    entry = await _setup(hass, _base())
    coord = entry.runtime_data
    coord.runtime.clock = clock = ManualClock(1000.0)
    logger = "custom_components.poise.coordinator"

    with caplog.at_level(logging.INFO, logger=logger):
        # sensor disappears past the report delay; two more ticks, ONE warning
        hass.states.async_set("sensor.room_temp", "unavailable")
        await coord.async_refresh()
        clock.advance(UNAVAILABLE_REPORT_AFTER_S)
        await coord.async_refresh()
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert coord.data.get("available") is False
        warns = [
            r
            for r in caplog.records
            if r.name == logger
            and r.levelno == logging.WARNING
            and "unavailable" in r.getMessage()
        ]
        assert len(warns) == 1, f"expected exactly one loss warning, got {len(warns)}"

        # sensor returns; exactly ONE recovery info
        hass.states.async_set(
            "sensor.room_temp", "20.0", {"device_class": "temperature"}
        )
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert coord.data.get("available") is True
        recoveries = [
            r
            for r in caplog.records
            if r.name == logger
            and r.levelno == logging.INFO
            and "is back" in r.getMessage()
        ]
        assert len(recoveries) == 1, f"expected one recovery, got {len(recoveries)}"


# --------------------------------------------------------------- M9: via_device
def _poise_device(reg: dr.DeviceRegistry, entry_id: str) -> dr.DeviceEntry:
    """The one device a Poise config entry owns — looked up version-neutrally.

    ``DeviceRegistry.async_get_device`` is deprecated from HA 2026.9 (device
    identifiers are no longer unique across config entries) and raises in the
    test harness, while its replacement ``async_get_device_by_identifier`` does
    not exist on the MIN target (HA 2025.10). ``async_entries_for_config_entry``
    is present, identical and non-deprecated in both — and it asks the sharper
    question anyway: which device does THIS entry own. The identifier check
    stays, so the test still pins the identifier scheme and not just the count.
    """
    owned = [
        device
        for device in dr.async_entries_for_config_entry(reg, entry_id)
        if (DOMAIN, entry_id) in device.identifiers
    ]
    assert len(owned) == 1, f"expected exactly one Poise device for {entry_id}"
    return owned[0]


async def test_zone_device_nests_under_hub(hass: HomeAssistant) -> None:
    """M9: with a system hub configured, a zone device links to it via via_device."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    # the hub is set up first so its device exists when the zone links to it
    hub = MockConfigEntry(
        domain=DOMAIN,
        unique_id="poise_system",
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_SYSTEM, CONF_BOILER_COUNT_THRESHOLD: 1},
        title="Poise System",
    )
    hub.add_to_hass(hass)
    assert await hass.config_entries.async_setup(hub.entry_id)
    await hass.async_block_till_done()

    hass.states.async_set("sensor.room_temp", "20.0", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 20.0,
            "current_temperature": 20.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
        },
    )
    zone = await _setup(hass, _base())

    assert zone.runtime_data.hub_identifier == (DOMAIN, hub.entry_id)
    reg = dr.async_get(hass)
    zone_dev = _poise_device(reg, zone.entry_id)
    hub_dev = _poise_device(reg, hub.entry_id)
    assert zone_dev.via_device_id == hub_dev.id  # nested under the hub


async def _add_hub(hass: HomeAssistant) -> MockConfigEntry:
    hub = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_SYSTEM, CONF_BOILER_COUNT_THRESHOLD: 1},
        title="Poise System",
    )
    hub.add_to_hass(hass)
    assert await hass.config_entries.async_setup(hub.entry_id)
    await hass.async_block_till_done()
    return hub


async def test_hub_added_after_zone_links_it_without_reload(
    hass: HomeAssistant,
) -> None:
    """#11: a hub set up after a zone (later install, or startup order) and a
    hub removed and added again both nest the zone -- without reloading it."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "20.0", {"device_class": "temperature"})
    hass.states.async_set("climate.trv", "heat", _TRV)
    zone = await _setup(hass, _base())
    coord = zone.runtime_data
    reg = dr.async_get(hass)
    assert _poise_device(reg, zone.entry_id).via_device_id is None

    hub = await _add_hub(hass)
    hub_dev = _poise_device(reg, hub.entry_id)
    assert _poise_device(reg, zone.entry_id).via_device_id == hub_dev.id
    assert zone.runtime_data is coord  # linked in place, zone not reloaded

    assert await hass.config_entries.async_remove(hub.entry_id)
    await hass.async_block_till_done()
    assert _poise_device(reg, zone.entry_id).via_device_id is None
    hub = await _add_hub(hass)
    hub_dev = _poise_device(reg, hub.entry_id)
    assert _poise_device(reg, zone.entry_id).via_device_id == hub_dev.id
    assert zone.runtime_data is coord


async def test_hub_links_every_zone_and_a_reload_rewrites_nothing(
    hass: HomeAssistant, caplog
) -> None:
    """#11 review: the hub links ALL zones set up before it (not just the
    first), keeps every coordinator, logs no unresolved hub reference, and a
    hub reload with correct links writes nothing to the device registry."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hub = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_SYSTEM, CONF_BOILER_COUNT_THRESHOLD: 1},
        title="Poise System",
    )
    zones = []
    with caplog.at_level(logging.WARNING):
        for n in range(3):
            if n == 1:
                # From here the hub ENTRY exists but its device does not
                # (startup order): zones must not reference the missing hub
                # device (HA < 2026.8 logs that) -- first zone loads the
                # integration, so the hub is added after it to stay unloaded.
                hub.add_to_hass(hass)
            hass.states.async_set(
                f"sensor.room_{n}", "20.0", {"device_class": "temperature"}
            )
            hass.states.async_set(f"climate.trv_{n}", "heat", _TRV)
            entry = MockConfigEntry(
                domain=DOMAIN,
                unique_id=f"climate.trv_{n}",
                title=f"Room {n}",
                data=_base(
                    **{
                        CONF_NAME: f"Room {n}",
                        CONF_TEMP_SENSOR: f"sensor.room_{n}",
                        CONF_ACTUATOR: f"climate.trv_{n}",
                    }
                ),
            )
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            zones.append((entry, entry.runtime_data))
        assert await hass.config_entries.async_setup(hub.entry_id)
        await hass.async_block_till_done()
    assert not [r for r in caplog.records if "via_device" in r.getMessage()]
    reg = dr.async_get(hass)
    hub_dev = _poise_device(reg, hub.entry_id)
    for entry, coord in zones:
        assert _poise_device(reg, entry.entry_id).via_device_id == hub_dev.id
        assert entry.runtime_data is coord

    updates = []

    @callback
    def _record(event: Event) -> None:
        if "via_device_id" in event.data.get("changes", {}):
            updates.append(event.data)

    hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _record)
    assert await hass.config_entries.async_reload(hub.entry_id)
    await hass.async_block_till_done()
    assert updates == []


async def test_zone_without_hub_has_no_via_device(hass: HomeAssistant) -> None:
    """A standalone zone (no hub) sets no via_device link."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "20.0", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 20.0,
            "current_temperature": 20.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
        },
    )
    zone = await _setup(hass, _base())
    assert zone.runtime_data.hub_identifier is None


# ------------------------------------------------ H3 residual: age-based staleness
async def test_hub_drops_silently_stale_zone(hass: HomeAssistant) -> None:
    """H3/ADR-0038: a zone whose snapshot is too old is dropped even when its
    coordinator still reports success (a silently hung update loop)."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "16.0", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 21.0,
            "current_temperature": 16.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
        },
    )
    zone = await _setup(hass, _base(**{CONF_CONTROLS_BOILER: True}))

    hub = MockConfigEntry(
        domain=DOMAIN,
        unique_id="poise_system",
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_SYSTEM, CONF_BOILER_COUNT_THRESHOLD: 1},
        title="Poise System",
    )
    hub.add_to_hass(hass)
    assert await hass.config_entries.async_setup(hub.entry_id)
    await hass.async_block_till_done()

    # cold room → the fresh zone calls for heat and the hub counts it
    await hub.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hub.runtime_data.data["controlling_zones"] >= 1

    # the update still "succeeds" but the snapshot is far older than the staleness
    # window — the hub must stop calling for heat on it
    assert zone.runtime_data.last_update_success is True
    zone.runtime_data.data["mono_ts"] = (
        zone.runtime_data.runtime.clock.monotonic() - 1000.0
    )
    await hub.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hub.runtime_data.data["controlling_zones"] == 0


# --------------------------------------------- H2 (strong): coasting becomes True
async def test_optimal_stop_coasts_near_window_end(
    hass: HomeAssistant, freezer
) -> None:
    """H2: identified EKF + comfort window ending soon + warm room over a cold
    outside → the wiring actually produces ``coasting`` True (not just no-crash)."""
    freezer.move_to("2026-01-15 12:00:00")  # frozen so the schedule is deterministic
    now_local = dt_util.now()
    start = (now_local - timedelta(hours=2)).strftime("%H:%M")
    end = (now_local + timedelta(minutes=5)).strftime("%H:%M")

    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "25.0", {"device_class": "temperature"})
    hass.states.async_set("sensor.outdoor", "4.0", {"device_class": "temperature"})
    hass.states.async_set(
        "climate.trv",
        "heat",
        {
            "hvac_modes": ["heat", "off"],
            "temperature": 21.0,
            "current_temperature": 25.0,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 30,
        },
    )
    entry = await _setup(
        hass,
        _base(
            **{
                CONF_COMFORT_START: start,
                CONF_COMFORT_END: end,
                CONF_OUTDOOR_SENSOR: "sensor.outdoor",
            }
        ),
    )
    coord = entry.runtime_data
    ekf = coord.runtime.learning.ekf
    ekf.n_idle = 1000
    ekf.n_heating = 1000
    ekf.p[0][0] = 0.01
    assert ekf.identified is True
    # ADR-0034 N1: the planners also need a trusted tau (24 h stable record)
    ekf.tau_trust = TauTrust(clean_h=48.0, window=((40.0, 40.0),) * 24)
    assert ekf.planning_ready is True

    await coord.async_refresh()
    await hass.async_block_till_done()

    # warm room far above the lower comfort edge with the window ending in ~5 min
    # and a cold outside → stop heating now and coast down
    assert coord.data.get("coasting") is True


# ------------------------------------------------- issue #9 (HA 2026.12 drift)
_TRV = {
    "hvac_modes": ["heat", "off"],
    "temperature": 20.0,
    "current_temperature": 20.0,
    "target_temp_step": 0.5,
    "min_temp": 5,
    "max_temp": 30,
}


async def test_short_sensor_loss_stays_quiet(hass: HomeAssistant, caplog) -> None:
    """#9: a sensor that returns within the report delay (HA restart, radio
    blip) neither warns nor raises a repair; a loss that lasts it does both."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "20.0", {"device_class": "temperature"})
    hass.states.async_set("climate.trv", "heat", _TRV)
    logger = "custom_components.poise.coordinator"
    with caplog.at_level(logging.INFO, logger=logger):
        entry = await _setup(hass, _base())
        coord = entry.runtime_data
        coord.runtime.clock = clock = ManualClock(1000.0)
        issue_id = f"sensor_unavailable_{entry.entry_id}"
        issues = ir.async_get(hass)

        hass.states.async_set("sensor.room_temp", "unavailable")
        await coord.async_refresh()
        clock.advance(UNAVAILABLE_REPORT_AFTER_S - 1)
        await coord.async_refresh()
        assert issues.async_get_issue(DOMAIN, issue_id) is None
        hass.states.async_set(
            "sensor.room_temp", "20.0", {"device_class": "temperature"}
        )
        await coord.async_refresh()
        assert not [r for r in caplog.records if r.name == logger]  # no "is back"

        hass.states.async_set("sensor.room_temp", "unavailable")
        await coord.async_refresh()
        clock.advance(UNAVAILABLE_REPORT_AFTER_S)
        await coord.async_refresh()
        warns = [r for r in caplog.records if r.name == logger]
        assert len(warns) == 1 and "unavailable" in warns[0].getMessage()
        assert issues.async_get_issue(DOMAIN, issue_id) is not None


async def test_sensor_lost_at_setup_waits_for_the_delay(
    hass: HomeAssistant, caplog
) -> None:
    """#9: a sensor already unavailable when the zone sets up (the restart
    case) stays quiet until the report delay; the safe state still engages
    exactly at its own timeout, counted from the same first tick."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "unavailable")
    hass.states.async_set("climate.trv", "heat", _TRV)
    logger = "custom_components.poise.coordinator"
    with caplog.at_level(logging.WARNING, logger=logger):
        entry = await _setup(hass, _base())
        coord = entry.runtime_data
        issue_id = f"sensor_unavailable_{entry.entry_id}"
        issues = ir.async_get(hass)
        assert not [r for r in caplog.records if r.name == logger]
        assert issues.async_get_issue(DOMAIN, issue_id) is None

        # continue on a manual clock from the anchor the setup tick took
        # (an exact float base: a real one may miss 120.0 by one ulp)
        assert coord.runtime.safety.unavailable_since is not None
        coord.runtime.clock = clock = ManualClock(1000.0)
        coord.runtime.safety.unavailable_since = clock.monotonic()
        clock.advance(UNAVAILABLE_REPORT_AFTER_S - 1)
        await coord.async_refresh()
        assert not [r for r in caplog.records if r.name == logger]
        assert issues.async_get_issue(DOMAIN, issue_id) is None
        clock.advance(1)
        await coord.async_refresh()
        assert len([r for r in caplog.records if r.name == logger]) == 1
        assert issues.async_get_issue(DOMAIN, issue_id) is not None

        clock.advance(UNAVAILABLE_SAFE_AFTER_S - UNAVAILABLE_REPORT_AFTER_S - 1)
        await coord.async_refresh()
        assert not coord.data.get("unavailable_safe")
        clock.advance(1)
        await coord.async_refresh()
        assert coord.data.get("unavailable_safe") is True


def _plant_entity(ent_reg: er.EntityRegistry, entity_id: str, **changes: Any) -> None:
    """HA >= 2026.10 refuses an own area on an unnamed entity -- exactly the
    legacy state #9 cleans up -- so it is planted in the registry directly."""
    ent_reg.entities[entity_id] = attr.evolve(ent_reg.async_get(entity_id), **changes)


async def test_redundant_entity_area_is_dropped(hass: HomeAssistant) -> None:
    """#9.2: a climate area that only repeats its device's area is removed on
    setup (HA 2026.12 repairs an unnamed main entity with its own area). A
    named entity, a differing area and a device without an area are the
    user's choice and stay."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("sensor.room_temp", "20.0", {"device_class": "temperature"})
    hass.states.async_set("climate.trv", "heat", _TRV)
    entry = await _setup(hass, _base())
    ent_reg, dev_reg = er.async_get(hass), dr.async_get(hass)
    bath = ar.async_get(hass).async_create("Bath").id
    hall = ar.async_get(hass).async_create("Hall").id
    climate = next(
        e
        for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        if e.domain == "climate"
    )
    eid = climate.entity_id

    async def after_reload(device_area, entity_area, name=None):
        dev_reg.async_update_device(climate.device_id, area_id=device_area)
        _plant_entity(ent_reg, eid, name=name, area_id=entity_area)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        return ent_reg.async_get(eid).area_id

    assert await after_reload(bath, bath) is None
    assert await after_reload(bath, bath, name="Room control") == bath
    assert await after_reload(bath, hall) == hall
    assert await after_reload(None, bath) == bath


async def test_setup_raises_no_deprecation_or_area_repair(
    hass: HomeAssistant, caplog
) -> None:
    """#9: loading a hub plus a zone logs no deprecation for Poise and leaves
    no "own area without own name" repair for its climate entity."""
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    hub = MockConfigEntry(
        domain=DOMAIN,
        unique_id="poise_system",
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_SYSTEM, CONF_BOILER_COUNT_THRESHOLD: 1},
        title="Poise System",
    )
    hub.add_to_hass(hass)
    assert await hass.config_entries.async_setup(hub.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("sensor.room_temp", "20.0", {"device_class": "temperature"})
    hass.states.async_set("climate.trv", "heat", _TRV)
    with caplog.at_level(logging.WARNING):
        await _setup(hass, _base())
    noisy = [
        r.getMessage()
        for r in caplog.records
        if "poise" in r.getMessage().lower() and "deprecated" in r.getMessage()
    ]
    assert not noisy, noisy
    issues = ir.async_get(hass).issues
    assert not [i for (_d, i) in issues if i.startswith("entity_own_area")]
