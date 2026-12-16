"""#16: the 48-h surface-RH mean on full precision and real elapsed time."""

from __future__ import annotations

import math

import pytest

from custom_components.poise.comfort.ventilation import advance_surface_mean


def _run(start: float, x: float, *, step_s: float, hours: float = 48.0) -> float:
    mean: float | None = start
    anchor: float | None = 0.0
    for i in range(1, round(hours * 3600 / step_s) + 1):
        mean, anchor = advance_surface_mean(mean, x, anchor_s=anchor, now_s=i * step_s)
    assert mean is not None
    return mean


@pytest.mark.parametrize(
    ("start", "x", "after_48h"),
    [(80.0, 70.0, 73.679), (70.0, 80.0, 76.321), (80.0, 60.0, 67.358)],
)
def test_mean_follows_the_exact_ewma_in_both_directions(
    start: float, x: float, after_48h: float
) -> None:
    """The rounded feedback froze these at their start value (dead band ~14 pp)."""
    assert _run(start, x, step_s=60.0) == pytest.approx(after_48h, abs=1e-3)


def test_evaluation_interval_does_not_change_the_result() -> None:
    """Event-driven refreshes must not speed the mean up."""
    results = [_run(80.0, 70.0, step_s=s) for s in (15.0, 60.0, 300.0)]
    assert max(results) - min(results) < 1e-9


def test_a_one_point_difference_moves_the_mean() -> None:
    mean, _ = advance_surface_mean(75.0, 74.0, anchor_s=0.0, now_s=60.0)
    assert mean is not None
    assert mean < 75.0
    assert mean == pytest.approx(75.0 - (1.0 - math.exp(-1.0 / 2880.0)))


def test_first_sample_seeds_and_anchors() -> None:
    assert advance_surface_mean(None, 72.5, anchor_s=None, now_s=10.0) == (72.5, 10.0)


def test_restart_reanchors_without_integrating() -> None:
    """A restored mean has no anchor: the first sample only sets one."""
    assert advance_surface_mean(80.0, 60.0, anchor_s=None, now_s=500.0) == (80.0, 500.0)


def test_same_instant_adds_nothing() -> None:
    assert advance_surface_mean(80.0, 60.0, anchor_s=120.0, now_s=120.0) == (
        80.0,
        120.0,
    )


def test_missing_sample_holds_the_mean_and_drops_the_anchor() -> None:
    assert advance_surface_mean(80.0, None, anchor_s=120.0, now_s=180.0) == (80.0, None)


@pytest.mark.parametrize(
    ("pause_s", "integrated"), [(299.0, True), (300.0, True), (301.0, False)]
)
def test_long_pause_is_skipped_not_integrated(pause_s: float, integrated: bool) -> None:
    mean, anchor = advance_surface_mean(80.0, 60.0, anchor_s=0.0, now_s=pause_s)
    assert anchor == pause_s
    assert (mean != 80.0) is integrated
