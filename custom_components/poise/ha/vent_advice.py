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
        "mold_risk": "Sustained humidity on cold surfaces raises the mould risk",
        "moisture_out": "The outside air is drier, airing lowers the room humidity",
        # ADR-0066 N7/N8: the ungated sibling — the room carries more vapour
        # than its own fabric tolerates, and it fires with nobody in it.
        "moisture_protect": (
            "The room humidity is too high for its cold surfaces, the outside "
            "air is drier"
        ),
        "co2": "CO₂ is elevated",
        "heat_out": "The outside air is cooler, airing can cool the room",
        # ADR-0066 N2: the only CLOSE reason on the notification rail.
        "mold_guard": (
            "Further airing would cool the surfaces too much and raise the mould risk"
        ),
        "_open": "Airing recommended",
        # The lead-in belongs to the ADVICE: mold_guard asks the opposite.
        "_close": "Close the window (mould protection)",
        "_delta": " (inside {delta} g/m³ vs outside)",
        "_alert": "urgent",
    },
    "de": {
        "mold_risk": (
            "Anhaltend hohe Feuchtigkeit an kalten Oberflächen erhöht das "
            "Schimmelrisiko"
        ),
        "moisture_out": (
            "Die Außenluft ist trockener, Lüften senkt die Raumfeuchtigkeit"
        ),
        "moisture_protect": (
            "Die Raumfeuchtigkeit ist für die kalten Oberflächen zu hoch, die "
            "Außenluft ist trockener"
        ),
        "co2": "Der CO₂-Gehalt ist erhöht",
        "heat_out": "Die Außenluft ist kühler, Lüften kann den Raum abkühlen",
        "mold_guard": (
            "Weiteres Lüften würde die Oberflächen zu stark abkühlen und das "
            "Schimmelrisiko erhöhen"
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
    """``(title, message)`` of the advice notification. #15 B: the escalation
    to ``alert`` is marked in the title, so a warn -> alert update says so;
    ``ok``/``warn`` differ by their reason text, which every update rewrites."""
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
    return title, f"{lead}. {t.get(reason, reason)}{delta_txt}."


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
    except Exception:  # noqa: BLE001 - announcement must never break the tick
        log.debug("Poise ventilation-advice emission failed", exc_info=True)
        return
    delta = diag.get("vent_delta_gm3")
    # Two delivery boundaries: a failing bus event must not cost the
    # notification, nor the other way round.
    try:
        if em.fire_event:
            payload: dict[str, Any] = {
                "zone": bindings.zone_name,
                "entry_id": bindings.entry_id,
                "action": action,
                "reason": reason,
                "delta_gm3": delta,
            }
            hass.bus.async_fire(EVENT_VENT_ADVICE, payload)
    except Exception:  # noqa: BLE001 - announcement must never break the tick
        log.debug("Poise ventilation-advice event failed", exc_info=True)
    try:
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
        log.debug("Poise ventilation-advice notification failed", exc_info=True)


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

    def valid(value: float | None) -> float | None:
        return value if value is not None and 0.0 <= value <= 100.0 else None

    dedicated = valid(reader.read(bindings.outdoor_humidity))
    if dedicated is not None:
        return dedicated  # the weather fallback is only read when needed
    return valid(reader.attr_number(bindings.weather, "humidity"))
