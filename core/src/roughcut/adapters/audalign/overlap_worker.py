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


def localize_waveform(
    main,
    auxiliary,
    minimum_samples: int,
    exclusion_samples: int,
) -> tuple[int | None, str]:
    if min(main.size, auxiliary.size) < minimum_samples:
        return None, "insufficient_probes"
    main64 = main.astype(np.float64, copy=False)
    aux64 = auxiliary.astype(np.float64, copy=False)
    if any(
        not np.isfinite(side).all() or float(np.std(side)) < 1e-6
        for side in (main64, aux64)
    ):
        return None, "insufficient_probes"

    lags = np.arange(minimum_samples - aux64.size, main64.size - minimum_samples + 1)
    left, right = np.maximum(lags, 0), np.maximum(-lags, 0)
    count = np.minimum(main64.size - left, aux64.size - right)

    def window_sums(values, start):
        prefix = np.concatenate(([0.0], np.cumsum(values)))
        return prefix[start + count] - prefix[start]

    fft_size = 1 << (main64.size + aux64.size - 2).bit_length()
    products = np.fft.rfft(main64, fft_size) * np.conj(np.fft.rfft(aux64, fft_size))
    cross = np.fft.irfft(products, fft_size)[lags % fft_size]
    left_sum, right_sum = window_sums(main64, left), window_sums(aux64, right)
    left_variance = window_sums(main64 * main64, left) - left_sum * left_sum / count
    right_variance = window_sums(aux64 * aux64, right) - right_sum * right_sum / count
    denominator = np.sqrt(np.maximum(left_variance, 0.0) * np.maximum(right_variance, 0.0))
    valid = (left_variance > 1e-12 * count) & (right_variance > 1e-12 * count) & (denominator > 1e-12)
    if not np.any(valid):
        return None, "insufficient_probes"
    scores = np.divide(
        cross - left_sum * right_sum / count,
        denominator,
        out=np.zeros_like(cross),
        where=valid,
    )
    abs_scores = np.minimum(1.0, np.abs(scores))
    ref_count = float(min(40_000, main64.size, aux64.size))
    weight = np.minimum(1.0, np.sqrt(count / max(ref_count, 1.0)))
    ranked = abs_scores * weight
    best = int(ranked.argmax())
    lag = int(lags[best])
    peak_raw = float(abs_scores[best])
    peak_ranked = float(ranked[best])
    rival_mask = (np.abs(lags - lag) >= exclusion_samples) & valid
    bg_mask = (np.abs(lags - lag) >= max(exclusion_samples, 2_000)) & valid
    if not np.any(rival_mask):
        return None, "insufficient_probes"
    if not np.any(bg_mask):
        bg_mask = rival_mask
    bg_rms = float(np.sqrt(np.mean((scores[bg_mask] * weight[bg_mask]) ** 2)))
    peak_z = peak_ranked / (bg_rms + 1e-12)
    rival = float(ranked[rival_mask].max())
    peak_ratio = peak_ranked / (rival + 1e-12)
    standard_ok = peak_raw >= 0.03 and peak_z >= 6.0
    tonal_floor_ok = peak_raw >= 0.35 and peak_z >= 2.5 and peak_ratio >= 1.80
    if not (standard_ok or tonal_floor_ok):
        return None, "no_candidate"
    if peak_ratio < 1.25:
        return None, "insufficient_probes"
    return lag, "localized"


def verify_window(
    main,
    auxiliary,
    exclusion_samples: int,
    edge_margin_samples: int,
) -> dict[str, object]:
    main64 = main.astype(np.float64, copy=False)
    aux64 = auxiliary.astype(np.float64, copy=False)
    if (
        aux64.size < 400
        or main64.size < aux64.size
        or not np.isfinite(main64).all()
        or not np.isfinite(aux64).all()
        or float(np.std(aux64)) < 1e-6
        or float(np.std(main64)) < 1e-6
    ):
        return {
            "status": "silent",
            "lag_samples": None,
            "peak_score": None,
            "peak_z": None,
            "peak_ratio": None,
        }

    aux_centered = aux64 - float(np.mean(aux64))
    aux_norm = float(np.linalg.norm(aux_centered))
    if aux_norm <= 1e-9:
        return {
            "status": "silent",
            "lag_samples": None,
            "peak_score": None,
            "peak_z": None,
            "peak_ratio": None,
        }

    n = aux_centered.size
    m = main64.size
    lag_count = m - n + 1
    fft_size = 1 << (m + n - 2).bit_length()
    cross = np.fft.irfft(
        np.fft.rfft(main64, fft_size) * np.conj(np.fft.rfft(aux_centered, fft_size)),
        fft_size,
    )[:lag_count]
    prefix = np.concatenate(([0.0], np.cumsum(main64)))
    prefix_sq = np.concatenate(([0.0], np.cumsum(main64 * main64)))
    y_sum = prefix[n:] - prefix[:-n]
    y_var = np.maximum(0.0, (prefix_sq[n:] - prefix_sq[:-n]) - (y_sum * y_sum) / n)
    valid = y_var > 1e-12 * n
    if not np.any(valid):
        return {
            "status": "silent",
            "lag_samples": None,
            "peak_score": None,
            "peak_z": None,
            "peak_ratio": None,
        }

    denom = np.sqrt(y_var) * aux_norm
    r = np.divide(cross, denom, out=np.zeros_like(cross), where=valid)
    abs_r = np.minimum(1.0, np.abs(r))
    lags = np.arange(lag_count)
    best = int(abs_r.argmax())
    peak_score = min(1.0, max(0.0, float(abs_r[best])))
    bg_mask = (np.abs(lags - best) >= exclusion_samples) & valid
    if not np.any(bg_mask):
        return {
            "status": "unmatched",
            "lag_samples": None,
            "peak_score": f"{peak_score:.6f}",
            "peak_z": "0.0000",
            "peak_ratio": "0.0000",
        }
    bg_rms = float(np.sqrt(np.mean(r[bg_mask] ** 2)))
    peak_z = min(999_999.0, peak_score / (bg_rms + 1e-12))
    rival_score = float(abs_r[bg_mask].max())
    peak_ratio = min(999_999.0, peak_score / (rival_score + 1e-12))

    score_text = f"{peak_score:.6f}"
    z_text = f"{peak_z:.4f}"
    ratio_text = f"{peak_ratio:.4f}"
    # Gate against the rounded decimal values persisted into domain evidence.
    score_r = float(score_text)
    z_r = float(z_text)
    ratio_r = float(ratio_text)
    in_interior = edge_margin_samples <= best <= (lag_count - 1 - edge_margin_samples)
    standard_peak = score_r >= 0.05 and z_r >= 7.0
    tonal_floor_peak = score_r >= 0.35 and z_r >= 2.5
    if in_interior and (
        (standard_peak and ratio_r >= 1.35)
        or (tonal_floor_peak and ratio_r >= 1.80)
    ):
        return {
            "status": "verified",
            "lag_samples": best,
            "peak_score": score_text,
            "peak_z": z_text,
            "peak_ratio": ratio_text,
        }
    if in_interior and (standard_peak or tonal_floor_peak):
        return {
            "status": "ambiguous",
            "lag_samples": None,
            "peak_score": score_text,
            "peak_z": z_text,
            "peak_ratio": ratio_text,
        }
    return {
        "status": "unmatched",
        "lag_samples": None,
        "peak_score": score_text,
        "peak_z": z_text,
        "peak_ratio": ratio_text,
    }


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--waveform-localize":
        main_path, auxiliary_path, minimum_samples, exclusion_samples = sys.argv[2:]
        result = localize_waveform(
            np.fromfile(main_path, dtype=np.float32),
            np.fromfile(auxiliary_path, dtype=np.float32),
            int(minimum_samples),
            int(exclusion_samples),
        )
        print(json.dumps(result, allow_nan=False))
    elif len(sys.argv) >= 2 and sys.argv[1] == "--verify":
        main_path, auxiliary_path, exclusion_samples, edge_margin_samples = sys.argv[2:]
        result = verify_window(
            np.fromfile(main_path, dtype=np.float32),
            np.fromfile(auxiliary_path, dtype=np.float32),
            int(exclusion_samples),
            int(edge_margin_samples),
        )
        print(json.dumps(result, allow_nan=False))
    else:
        main_path, auxiliary_path, minimum_bins = sys.argv[1:]
        result = localize(
            np.fromfile(main_path, dtype=np.float32),
            np.fromfile(auxiliary_path, dtype=np.float32),
            int(minimum_bins),
        )
        print(json.dumps(result, allow_nan=False))
