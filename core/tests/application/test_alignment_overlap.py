"""Deterministic source-local overlap fixtures without private media."""

from random import Random

from roughcut.application import alignment_profile
from roughcut.domain.time import TICKS_PER_SECOND


def test_long_auxiliary_maps_both_main_rolls_and_preserves_late_start() -> None:
    # Distinct, repeating within each 10 ms energy cell but never across cells.
    rng = Random(1919)
    envelope = [rng.randrange(1, 30_000) for _ in range(3_000)]
    auxiliary = envelope[300:2700]
    find_overlap = alignment_profile.locate_correlation_overlap
    # B = main time - auxiliary time, normalized independently for each roll.
    assert find_overlap(envelope[:1100], auxiliary) == 3 * TICKS_PER_SECOND
    assert find_overlap(envelope[1900:], auxiliary) == -16 * TICKS_PER_SECOND
    assert find_overlap(auxiliary, envelope[1900:]) == 16 * TICKS_PER_SECOND
    assert find_overlap(envelope[:1100], envelope[2200:]) is None


def test_short_overlap_below_half_the_shorter_source_and_ambiguity() -> None:
    rng = Random(40)
    envelope = [rng.randrange(1, 30_000) for _ in range(3_000)]
    find_overlap = alignment_profile.locate_correlation_overlap
    assert find_overlap(envelope[:1500], envelope[1200:]) == 12 * TICKS_PER_SECOND
    assert find_overlap(envelope[:700], envelope[:700] * 2) is None
