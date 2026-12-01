"""Overlap-normalized FFT correlation in the existing managed numerical runtime."""

from __future__ import annotations

import json
import sys

import numpy as np


def localize(main, auxiliary, minimum_bins: int) -> tuple[int | None, str]:
    if min(main.size, auxiliary.size) < minimum_bins:
        return None, "insufficient_probes"
    if any(
        not np.isfinite(side).all() or side.max() - side.min() < 1e-5
        for side in (main, auxiliary)
    ):
        return None, "insufficient_probes"

    def features(side):
        # Compress channel gain differences, and suppress slow loudness changes
        # so speech rhythm contributes more than long quiet or loud regions.
        compressed = np.sqrt(side / side.max(), dtype=np.float64)
        return compressed - np.convolve(compressed, np.full(21, 1 / 21), mode="same")

    main, auxiliary = features(main), features(auxiliary)
    lags = np.arange(minimum_bins - auxiliary.size, main.size - minimum_bins + 1)
    left, right = np.maximum(lags, 0), np.maximum(-lags, 0)
    count = np.minimum(main.size - left, auxiliary.size - right)

    def window_sums(values, start):
        prefix = np.concatenate(([0.0], np.cumsum(values)))
        return prefix[start + count] - prefix[start]

    fft_size = 1 << (main.size + auxiliary.size - 2).bit_length()
    products = np.fft.rfft(main, fft_size) * np.conj(np.fft.rfft(auxiliary, fft_size))
    cross = np.fft.irfft(products, fft_size)[lags % fft_size]
    left_sum, right_sum = window_sums(main, left), window_sums(auxiliary, right)
    left_variance = window_sums(main**2, left) - left_sum**2 / count
    right_variance = window_sums(auxiliary**2, right) - right_sum**2 / count
    denominator = np.sqrt(np.maximum(left_variance, 0) * np.maximum(right_variance, 0))
    scores = np.divide(
        cross - left_sum * right_sum / count,
        denominator,
        out=np.zeros_like(cross),
        where=denominator > 1e-9,
    )
    # An extreme lag with a few coincidental syllables has weaker support.
    # Do not downweight any overlap above ten seconds, regardless of roll length.
    scores *= np.minimum(1, np.sqrt(count / 500))
    best = int(scores.argmax())
    lag, peak = int(lags[best]), float(scores[best])
    other = scores[np.abs(lags - lag) >= 20]
    margin = peak - float(other.max()) if other.size else peak
    if peak < 0.30 or (peak < 0.50 and margin < 0.10):
        return None, "no_candidate"
    if margin < 0.06:
        return None, "insufficient_probes"
    return lag, "localized"


if __name__ == "__main__":
    main_path, auxiliary_path, minimum_bins = sys.argv[1:]
    result = localize(
        np.fromfile(main_path, dtype=np.float32),
        np.fromfile(auxiliary_path, dtype=np.float32),
        int(minimum_bins),
    )
    print(json.dumps(result, allow_nan=False))
