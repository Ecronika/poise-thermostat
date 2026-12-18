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

# ADR-0066 B.5 notification wording, per HA language (#15 B: German and
# English; anything else falls back to English). The stable token itself
# travels on the bus event for automations.
_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "mold_risk": "sustained surface humidity, mould risk",
        "moisture_out": "outside air is drier, airing removes moisture",
        # ADR-0066 N7/N8: the ungated sibling — same action, the room carries
        # more vapour than its own fabric tolerates, and it fires with nobody in it.
        "moisture_protect": (
            "the room is above the humidity its own surfaces tolerate and the "
            "outside air is drier"
        ),
        "co2": "CO₂ is elevated",
        "heat_out": "outside is cooler, airing cools the room",
        # ADR-0066 N2: the only CLOSE reason on the notification rail.
        "mold_guard": (
            "the room is above its mould-safe humidity and the surfaces need a "
            "warmer edge — further airing would cool the fabric"
        ),
        "_open": "Airing recommended",
        # The lead-in belongs to the ADVICE: mold_guard asks the opposite.
        "_close": "Close the window (mould protection)",
        "_delta": " (inside {delta} g/m³ vs outside)",
        "_alert": "urgent",
    },
    "de": {
        "mold_risk": "anhaltend hohe Oberflächenfeuchte, Schimmelrisiko",
        "moisture_out": "die Außenluft ist trockener, Lüften entfeuchtet",
        "moisture_protect": (
            "die Raumluft ist feuchter, als die eigenen Oberflächen vertragen, "
            "und die Außenluft ist trockener"
        ),
        "co2": "CO₂ ist erhöht",
        "heat_out": "draußen ist es kühler, Lüften kühlt den Raum",
        "mold_guard": (
            "die Raumluft liegt über ihrer schimmelsicheren Feuchte und die "
            "Oberflächen brauchen es wärmer — weiteres Lüften kühlt sie aus"
        ),
        "_open": "Lüften empfohlen",
        "_close": "Fenster schließen (Schimmelschutz)",
        "_delta": " (innen {delta} g/m³ gegenüber außen)",
        "_alert": "dringend",
    },
}


def vent_notification(
    language: str, zone: str, reason: str, level: str, delta: object
) -> tuple[str, str]:
    """``(title, message)`` of the advice notification. #15 B: the level is
    visible (an ``alert`` marks the title), so a warn -> alert update says so."""
    lang = language.split("-")[0].lower()
    t = _TEXT.get(lang, _TEXT["en"])
    lead = t["_close"] if reason == "mold_guard" else t["_open"]
    delta_txt = ""
    if isinstance(delta, int | float) and not isinstance(delta, bool):
        num = f"{delta:+.1f}"
        delta_txt = t["_delta"].format(
            delta=num.replace(".", ",") if lang == "de" else num
        )
    title = f"Poise · {zone}" + (f" · {t['_alert']}" if level == "alert" else "")
    return title, f"{lead} — {t.get(reason, reason)}{delta_txt}."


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

    The decision is pure (``advice_transition``); this function only tracks
    the previous tokens and DELIVERS. #15 B: event and notification are
    delivered independently — a change of reason or level inside a running
    episode refreshes the notification without a bus event. Its own boundary:
    a delivery failure must never break the tick.
    """
    action = str(diag.get("vent_action") or "")
    if not action:
        return  # composition failed or produced no advice — nothing moved
    reason = str(diag.get("vent_reason") or "")
    level = str(diag.get("vent_level") or "")
    prev, prev_reason, prev_level = (
        hum.vent_last_action,
        hum.vent_last_reason,
        hum.vent_last_level,
    )
    hum.vent_last_action, hum.vent_last_reason = action, reason
    hum.vent_last_level = level
    try:
        em = advice_transition(
            prev,
            action,
            notify_opt_in=config.vent_notify,
            prev_reason=prev_reason,
            reason=reason,
            prev_level=prev_level,
            level=level,
        )
        delta = diag.get("vent_delta_gm3")
        if em.fire_event:
            payload: dict[str, Any] = {
                "zone": bindings.zone_name,
                "entry_id": bindings.entry_id,
                "action": action,
                "reason": reason,
                "delta_gm3": delta,
            }
            hass.bus.async_fire(EVENT_VENT_ADVICE, payload)
        notification_id = f"poise_vent_{bindings.entry_id}"
        if em.notify_create:
            title, message = vent_notification(
                hass.config.language, bindings.zone_name, reason, level, delta
            )
            persistent_notification.async_create(
                hass, message, title=title, notification_id=notification_id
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
    boundary) — the only module allowed to touch hass.states.

    #15 B: a reading outside 0-100 % (or non-finite) is no reading — the next
    stage is asked, and with none valid there is no drying potential at all,
    never a clamped value. Checked here, not in ``parse_attr_number``, which
    other devices rely on as it is."""
    for value in (
        reader.read(bindings.outdoor_humidity),
        reader.attr_number(bindings.weather, "humidity"),
    ):
        if value is not None and 0.0 <= value <= 100.0:
            return value
    return None
