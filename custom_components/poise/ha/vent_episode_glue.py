"""Shadow run of the ventilation episode machine (#15 E2, ADR-0074 step 4).

The machine (``comfort/vent_episode.py``) follows the published advice every
tick and publishes what IT would say as diagnostic keys; the advice the user
sees still comes from the rule table. The field comparison lives in
``vent_episode_stats``: what the table delivers today (bus edges and
notification refreshes) against what the machine would ring (first asks,
reminders, escalations), and how its episodes ended.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from ..comfort.vent_episode import (
    WINDOW_CLOSED,
    WINDOW_LIKELY_OPEN,
    WINDOW_OPEN,
    WINDOW_SOURCE_BYPASS,
    WINDOW_SOURCE_CONTACT,
    WINDOW_SOURCE_SLOPE,
    WINDOW_UNKNOWN,
    episode_step,
)
from ..comfort.ventilation import advice_transition

if TYPE_CHECKING:
    from ..runtime.state import HumidityRuntime
    from ..runtime.tick_inputs import BinarySensorSnapshot

_LOG = logging.getLogger(__name__)

# A pause longer than this between two shadow steps is unobserved time (HA
# stalled, the room sensor out): it ages nothing and credits no open time —
# the same rule as the surface-RH mean (#16).
MAX_GAP_MIN = 5.0
# #26 review: like for like. The table side counts what ``advice_transition``
# would deliver — BUS edges (what automations see), and notification refreshes
# without an edge as if the notification were opted in (hypothetical for a
# zone without it). The machine side counts its PROMPTS, split the same way.
# ``discourage`` (keep it shut) is no request to close and stands apart; the
# machine shows it but never rings for it, so it has no prompt column. The
# columns are different units: compare per pair, never as summed totals.
STAT_KEYS = (
    "legacy_open_edges",
    "legacy_close_edges",
    "legacy_discourage_edges",
    "legacy_notification_updates",
    "episode_open_prompts",
    "episode_close_prompts",
    "episode_reminders",
    "episode_escalations",
    "episodes",
    "completed",
    "performed",
    "unconfirmed",
    "aborted",
)


def window_reading(
    contacts: Sequence[BinarySensorSnapshot], *, window_open: bool, bypass: bool
) -> tuple[str, str]:
    """(state, source) for ``episode_step``: a contact measures both ways,
    the slope detector only an opening, a bypass is an instruction."""
    if bypass:
        return WINDOW_CLOSED, WINDOW_SOURCE_BYPASS
    if contacts:
        if any(c.available and c.is_on for c in contacts):
            return WINDOW_OPEN, WINDOW_SOURCE_CONTACT
        if all(c.available for c in contacts):
            return WINDOW_CLOSED, WINDOW_SOURCE_CONTACT
        if window_open:  # a contact is out: the slope fallback may still see it
            return WINDOW_LIKELY_OPEN, WINDOW_SOURCE_SLOPE
        return WINDOW_UNKNOWN, WINDOW_SOURCE_CONTACT
    return (WINDOW_LIKELY_OPEN if window_open else WINDOW_CLOSED), WINDOW_SOURCE_SLOPE


def shadow_episode(
    hum: HumidityRuntime,
    band: dict[str, object],
    *,
    rh: float | None,
    contacts: Sequence[BinarySensorSnapshot],
    window_open: bool,
    bypass: bool,
    now: float,
) -> dict[str, object]:
    """Advance the shadow machine one tick; returns its diagnostic keys.

    Never raises: a failing shadow costs its own keys, not the band."""
    try:
        anchor, hum.vent_episode_mono = hum.vent_episode_mono, now
        dt = 0.0 if anchor is None else (now - anchor) / 60.0
        if not 0.0 <= dt <= MAX_GAP_MIN:
            dt = 0.0
        window, source = window_reading(
            contacts, window_open=window_open, bypass=bypass
        )
        seen = band.get("vent_idle_inputs")
        idle_in = seen if isinstance(seen, dict) else {}
        action = str(band.get("vent_action") or "idle")
        reason = str(band.get("vent_reason") or "")
        level = str(band.get("vent_level") or "ok")
        prev = hum.vent_episode
        res = episode_step(
            prev,
            action=action,
            reason=reason,
            level=level,
            window=window,
            window_source=source,
            dt_min=dt,
            room_over_safe=bool(idle_in.get("room_over_safe")),
            outside_drier=bool(idle_in.get("outside_drier")),
            cool_edge_protected=bool(idle_in.get("cool_edge_protected")),
        )
        em = advice_transition(
            hum.vent_last_action,
            action,
            notify_opt_in=True,
            prev_reason=hum.vent_last_reason,
            reason=reason,
            prev_level=hum.vent_last_level,
            level=level,
        )
        escalated = res.state.escalations > prev.escalations
        first = res.state.prompts == 1 and not escalated
        bump = {
            "legacy_open_edges": em.fire_event and action == "open",
            "legacy_close_edges": em.fire_event and action == "close",
            "legacy_discourage_edges": em.fire_event and action == "discourage",
            "legacy_notification_updates": em.notify_create and not em.fire_event,
            "episode_open_prompts": res.prompt and first and res.action == "open",
            "episode_close_prompts": res.prompt and first and res.action == "close",
            "episode_reminders": res.prompt and not first and not escalated,
            "episode_escalations": escalated,
            "episodes": res.state.episode_id > prev.episode_id,
        }
        if res.outcome and not prev.outcome:
            bump[res.outcome] = True
        stats = hum.vent_episode_stats
        for key, hit in bump.items():
            if hit:
                stats[key] = stats.get(key, 0) + 1
        hum.vent_episode = res.state
        return {
            "vent_phase": res.state.phase,
            "vent_episode_action": res.action,
            "vent_episode_reason": res.reason,
            "vent_prompt": res.prompt,
            "vent_idle_cause": res.idle_cause,
            "vent_outcome": res.outcome,
            "vent_pending_reason": res.pending_reason,
            "vent_window_seen": res.window_seen,
            "vent_episode_stats": {k: stats.get(k, 0) for k in STAT_KEYS},
        }
    except Exception:  # noqa: BLE001 - a shadow must never break the band
        _LOG.debug("ventilation episode shadow failed", exc_info=True)
        return {}
