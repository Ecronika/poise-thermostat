"""Shadow run of the ventilation episode machine (#15 E2, ADR-0074 step 4).

The machine (``comfort/vent_episode.py``) follows the published advice every
tick and publishes what IT would say as diagnostic keys; the advice the user
sees still comes from the rule table. The field comparison lives in
``vent_episode_stats``: how often the table started an "open" (what today
notifies) against how often the machine would have prompted, and how its
episodes ended.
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

if TYPE_CHECKING:
    from ..runtime.state import HumidityRuntime
    from ..runtime.tick_inputs import BinarySensorSnapshot

_LOG = logging.getLogger(__name__)

# A pause longer than this between two shadow steps is unobserved time (HA
# stalled, the room sensor out): it ages nothing and credits no open time —
# the same rule as the surface-RH mean (#16).
MAX_GAP_MIN = 5.0
STAT_KEYS = (
    "legacy_asks",
    "prompts",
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
        limit = band.get("rh_max_safe")
        delta = band.get("vent_delta_gm3")
        action = str(band.get("vent_action") or "idle")
        prev = hum.vent_episode
        res = episode_step(
            prev,
            action=action,
            reason=str(band.get("vent_reason") or ""),
            level=str(band.get("vent_level") or "ok"),
            window=window,
            window_source=source,
            dt_min=dt,
            room_over_safe=isinstance(limit, float) and rh is not None and rh > limit,
            outside_drier=isinstance(delta, float) and delta > 0.0,
        )
        stats = hum.vent_episode_stats
        bump = {
            "legacy_asks": action == "open" and hum.vent_last_action != "open",
            "prompts": res.prompt,
            "episodes": res.state.episode_id > prev.episode_id,
        }
        if res.outcome and not prev.outcome:
            bump[res.outcome] = True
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
