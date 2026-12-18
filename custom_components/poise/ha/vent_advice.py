"""Ventilation-advice delivery and its outdoor-humidity input (ADR-0066).

Moved out of ``ha/phase_prepare.py`` (#15 package B) because that module sits
at its 1200-line cap. Behaviour is unchanged by the move: the bus event, the
opt-in persistent notification and the outdoor-RH ladder, called from the same
two positions in ``PreparePhase``. Await-free like the phase that calls it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant

from ..comfort.ventilation import advice_transition
from ..const import EVENT_VENT_ADVICE

if TYPE_CHECKING:
    from ..runtime.state import HumidityRuntime
    from .input_reader import InputReader
    from .tick_snapshot import TickConfigSnapshot, ZoneBindings

# ADR-0066 B.5: notification wording per reason token (English, concise —
# persistent notifications have no i18n rail; the stable token itself travels
# on the bus event for automations).
_VENT_REASON_TEXT = {
    "mold_risk": "sustained surface humidity, mould risk",
    "moisture_out": "outside air is drier, airing removes moisture",
    # ADR-0066 N7/N8: the ungated sibling — same action, the room carries more
    # vapour than its own fabric tolerates, and it fires with nobody in it.
    "moisture_protect": (
        "the room is above the humidity its own surfaces tolerate and the "
        "outside air is drier"
    ),
    "co2": "CO₂ is elevated",
    "heat_out": "outside is cooler, airing cools the room",
    # ADR-0066 N2: the only CLOSE reason on the notification rail. N9 rewrote
    # the sentence: it named an enforced floor, which stopped being a
    # precondition in N3, against a limit N7.1 has since moved onto room air.
    "mold_guard": (
        "the room is above its mould-safe humidity and the surfaces need a "
        "warmer edge — further airing would cool the fabric"
    ),
}
# The lead-in belongs to the ADVICE, not to the reason: mold_guard is the one
# episode that asks for the opposite action (ADR-0066 N2).
_VENT_NOTIFY_LEAD = {"mold_guard": "Close the window (mould protection)"}


def announce_vent_advice(
    hass: HomeAssistant,
    hum: HumidityRuntime,
    diag: Mapping[str, Any],
    bindings: ZoneBindings,
    config: TickConfigSnapshot,
    log: logging.Logger,
) -> None:
    """ADR-0066 B.5 emission rail: bus event on every advice-ACTION change
    plus the opt-in self-clearing notification for "open" episodes.

    The decision is pure (``advice_transition``); this method only tracks
    the previous token and DELIVERS. Its own boundary: a delivery failure
    must never break the tick and never poisons the shadow boundary above.
    """
    action = str(diag.get("vent_action") or "")
    if not action:
        return  # composition failed or produced no advice — nothing moved
    reason = str(diag.get("vent_reason") or "")
    prev = hum.vent_last_action
    prev_reason = hum.vent_last_reason
    hum.vent_last_action = action
    hum.vent_last_reason = reason
    try:
        em = advice_transition(
            prev,
            action,
            notify_opt_in=config.vent_notify,
            prev_reason=prev_reason,
            reason=reason,
        )
        if not em.fire_event:
            return
        payload: dict[str, Any] = {
            "zone": bindings.zone_name,
            "entry_id": bindings.entry_id,
            "action": action,
            "reason": reason,
            "delta_gm3": diag.get("vent_delta_gm3"),
        }
        hass.bus.async_fire(EVENT_VENT_ADVICE, payload)
        notification_id = f"poise_vent_{bindings.entry_id}"
        if em.notify_create:
            reason_txt = _VENT_REASON_TEXT.get(reason, reason)
            lead = _VENT_NOTIFY_LEAD.get(reason, "Airing recommended")
            delta = payload["delta_gm3"]
            delta_txt = (
                f" (inside {delta:+.1f} g/m³ vs outside)"
                if isinstance(delta, int | float)
                else ""
            )
            persistent_notification.async_create(
                hass,
                f"{lead} — {reason_txt}{delta_txt}.",
                title=f"Poise · {bindings.zone_name}",
                notification_id=notification_id,
            )
        elif em.notify_dismiss:
            persistent_notification.async_dismiss(hass, notification_id)
    except Exception:  # noqa: BLE001 - announcement must never break the tick
        log.debug("Poise ventilation-advice emission failed", exc_info=True)


def outdoor_rh(reader: InputReader, bindings: ZoneBindings) -> float | None:
    """Outdoor-humidity ladder (ADR-0066 B.3). Stage 1: the dedicated
    outdoor-RH sensor when configured; stage 2: the ``humidity`` attribute
    of the ALREADY-configured weather entity — zero extra hardware or
    config. Without any source the advice degrades silently to ``no_data``
    (design §9). Both reads routed through the InputReader (phase-4 read
    boundary) — the only module allowed to touch hass.states."""
    dedicated = reader.read(bindings.outdoor_humidity)
    if dedicated is not None:
        return dedicated
    return reader.attr_number(bindings.weather, "humidity")
