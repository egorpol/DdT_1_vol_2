"""Classical computer-vision notehead-position verification for 1892 DdT scans.

Measures where printed noteheads sit relative to the five warped staff lines on
a page scan (with zero AI/VLM calls) and compares those physical positions
against encoded MEI pitches.

Public API
----------
- ``load_page(scan, zones, ...)`` -> ``PageGeometry`` (cached per page)
- ``score_notes(mei, page, ...)`` -> ``PageScoreResult``
- ``judge_edit(before, after, page, ...)`` -> ``EditJudgment``
- ``learn_templates(samples, ...)`` -> ``NoteheadTemplates``

Algorithm follows Opus Appendix B (process review synthesis, Track A1):
1. Binarize scan at grey level 128; crop each system with 150 px vertical margin.
2. Fit the five staff lines in 60 px windows (step 30 px) using thin-run mask
   and interpolate between windows to follow warped/tilted staves.
3. Erase vertical runs of up to 6 px touching fitted staff lines.
4. Match three volume-learned notehead templates (filled, half, whole) via FFT
   zero-mean normalized cross-correlation (ZNCC); merge hits within 12 x 6 px.
5. Convert hit y-coordinates to staff steps (L1=0, S1=1, ..., L5=8).
6. Align encoded onsets with printed columns per bar via dynamic programming
   (±0.5 step vertical, ±30 px horizontal, 0.55x wrong head type).
7. For unmatched notes, probe raw ZNCC score at encoded position (±3 px).
8. On/beyond the first ledger line (pos <= -2 or pos >= 10), also try +0.3,
   +0.6, and +0.9 steps further away from the staff.
9. Check breves and longas separately as two thick horizontal bars >= 26 px wide.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import xml.etree.ElementTree as ET
from collections import OrderedDict, defaultdict
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cached_property
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from scipy.ndimage import find_objects, gaussian_filter, label, maximum_filter, median_filter
from scipy.signal import fftconvolve, find_peaks

from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config

from .dsl import MEI, XML_ID

DEFAULT_THRESHOLD = 0.70
DEFAULT_BREVE_THRESHOLD = 0.50
DEFAULT_GREY_THRESHOLD = 128
SYSTEM_MARGIN_PX = 150
STAFF_WINDOW_W = 60
STAFF_WINDOW_STEP = 30
MAX_STAFF_RUN_PX = 5
STAFF_TRACK_MAX_RUN_PX = 6
ZNCC_BLUR_SIGMA = 1.0
DEFAULT_REF_SCORES: dict[str, float] = {"filled": 0.94, "half": 0.80, "whole": 0.87}
NMS_DX_PX = 12
NMS_DY_PX = 6
HIT_DETECT_FLOOR = 0.40
DP_MAX_VERT_STEPS = 0.5
DP_MAX_HORIZ_PX = 30.0
WRONG_HEAD_WEIGHT = 0.55
PROBE_VERT_PX = 3
LEDGER_EXTRA_STEPS = (0.0, 0.3, 0.6, 0.9)
BREVE_MIN_BAR_WIDTH_PX = 26

DEFAULT_TEMPLATES_PATH = Path(__file__).resolve().parent / "data" / "ddt_band1_templates.npz"
DEFAULT_BAND2_TEMPLATES_PATH = DEFAULT_TEMPLATES_PATH.with_name("ddt_band2_templates.npz")
REFERENCE_STAFF_SPACE_PX = 18.55

_DIATONIC_MAP = {"c": 0, "d": 1, "e": 2, "f": 3, "g": 4, "a": 5, "b": 6}
_DIATONIC_NAMES = ("c", "d", "e", "f", "g", "a", "b")
_CLEF_ANCHOR_DIATONIC = {"G": 4 * 7 + 4, "F": 3 * 7 + 3, "C": 4 * 7 + 0}  # g4, f3, c4
_DUR_QUARTERS: dict[str, Fraction] = {
    "long": Fraction(16, 1),
    "breve": Fraction(8, 1),
    "1": Fraction(4, 1),
    "2": Fraction(2, 1),
    "4": Fraction(1, 1),
    "8": Fraction(1, 2),
    "16": Fraction(1, 4),
    "32": Fraction(1, 8),
    "64": Fraction(1, 16),
    "128": Fraction(1, 32),
}

# Bounded in-memory LRU cache for loaded PageGeometry instances.
_PAGE_CACHE_MAX = 32
_PAGE_CACHE: OrderedDict[tuple[Any, ...], PageGeometry] = OrderedDict()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def clear_page_cache() -> None:
    """Clear the in-memory ``load_page`` cache."""
    _PAGE_CACHE.clear()


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NoteheadTemplates:
    """Normalized float32 templates for filled, half, and whole noteheads."""

    filled: np.ndarray
    half: np.ndarray
    whole: np.ndarray
    staff_space_px: float = 18.4
    ref_scores: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_REF_SCORES))
    metadata: dict[str, Any] = field(default_factory=dict)

    def by_type(self) -> dict[str, np.ndarray]:
        return {"filled": self.filled, "half": self.half, "whole": self.whole}

    def ref_for(self, head_type: str) -> float:
        return max(0.35, float(self.ref_scores.get(head_type, DEFAULT_REF_SCORES.get(head_type, 0.90))))

    def fingerprint(self) -> str:
        h = hashlib.sha256()
        for k in ("filled", "half", "whole"):
            arr = np.ascontiguousarray(getattr(self, k), dtype=np.float32)
            h.update(k.encode("ascii"))
            h.update(str(arr.shape).encode("ascii"))
            h.update(arr.tobytes())
            h.update(f"{self.ref_for(k):.4f}".encode("ascii"))
        h.update(f"{self.staff_space_px:.3f}".encode("ascii"))
        return h.hexdigest()[:16]

    def save(self, path: Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = dict(self.metadata)
        meta["ref_scores"] = {k: round(float(self.ref_for(k)), 4) for k in ("filled", "half", "whole")}
        np.savez_compressed(
            path,
            filled=self.filled.astype(np.float32),
            half=self.half.astype(np.float32),
            whole=self.whole.astype(np.float32),
            staff_space_px=np.array([float(self.staff_space_px)], dtype=np.float32),
            metadata_json=np.array([json.dumps(meta, ensure_ascii=False)]),
        )
        return path

    @classmethod
    def load(cls, path: Path = DEFAULT_TEMPLATES_PATH) -> NoteheadTemplates:
        data = np.load(path, allow_pickle=False)
        meta = {}
        if "metadata_json" in data:
            try:
                meta = json.loads(str(data["metadata_json"][0]))
            except Exception:
                meta = {}
        refs = dict(DEFAULT_REF_SCORES)
        if isinstance(meta.get("ref_scores"), dict):
            for k in ("filled", "half", "whole"):
                if k in meta["ref_scores"]:
                    refs[k] = float(meta["ref_scores"][k])
        return cls(
            filled=data["filled"].astype(np.float32),
            half=data["half"].astype(np.float32),
            whole=data["whole"].astype(np.float32),
            staff_space_px=float(data["staff_space_px"][0]) if "staff_space_px" in data else 18.4,
            ref_scores=refs,
            metadata=meta,
        )


def make_synthetic_templates(staff_space_px: float = 18.4) -> NoteheadTemplates:
    """Fallback analytical notehead templates (used only if calibrated .npz is absent)."""
    d = float(staff_space_px)
    h = max(13, int(round(d * 1.15)) | 1)
    w_sm = max(17, int(round(d * 1.35)) | 1)
    w_wh = max(21, int(round(d * 1.65)) | 1)

    def _oval(hh: int, ww: int, rx: float, ry: float, tilt: float, hollow: bool, irx: float = 0.0, iry: float = 0.0) -> np.ndarray:
        yy, xx = np.mgrid[0:hh, 0:ww]
        cy, cx = (hh - 1) / 2.0, (ww - 1) / 2.0
        dy, dx = yy - cy, xx - cx
        ct, st = math.cos(tilt), math.sin(tilt)
        u = dx * ct + dy * st
        v = -dx * st + dy * ct
        outer = (u / rx) ** 2 + (v / ry) ** 2 <= 1.0
        if hollow:
            inner = (u / irx) ** 2 + (v / iry) ** 2 <= 1.0
            mask = outer & (~inner)
        else:
            mask = outer
        return mask.astype(np.float32)

    filled = _oval(h, w_sm, rx=d * 0.56, ry=d * 0.44, tilt=-0.32, hollow=False)
    half = _oval(h, w_sm, rx=d * 0.60, ry=d * 0.46, tilt=-0.35, hollow=True, irx=d * 0.34, iry=d * 0.21)
    whole = _oval(h, w_wh, rx=d * 0.72, ry=d * 0.47, tilt=0.05, hollow=True, irx=d * 0.36, iry=d * 0.28)
    return NoteheadTemplates(
        filled=filled,
        half=half,
        whole=whole,
        staff_space_px=d,
        metadata={"source": "synthetic"},
    )


def get_default_templates(edition_config: EditionConfig | None = None) -> NoteheadTemplates:
    if edition_config is not None and edition_config.edition.id == "DdT_1_vol_2":
        if DEFAULT_BAND2_TEMPLATES_PATH.is_file():
            return NoteheadTemplates.load(DEFAULT_BAND2_TEMPLATES_PATH)
    if DEFAULT_TEMPLATES_PATH.is_file():
        return NoteheadTemplates.load(DEFAULT_TEMPLATES_PATH)
    return make_synthetic_templates()


def _find_edition_toml(*paths: Path | None) -> Path | None:
    """Find an edition along the input paths, including paths through a symlink."""
    for path in paths:
        if path is None:
            continue
        path = path.absolute()
        for directory in (path, *path.parents) if path.is_dir() else path.parents:
            config = directory / "edition.toml"
            if config.is_file():
                return config
    return None


def _templates_for_paths(*paths: Path | None) -> NoteheadTemplates:
    config = _find_edition_toml(*paths)
    return get_default_templates(load_edition_config(root=config.parent, config_path=config) if config else None)


def _staff_scale_up(d: float) -> float:
    # Keep the original pixel tolerances at and below the reference staff spacing.
    return max(1.0, min(2.0, d / REFERENCE_STAFF_SPACE_PX))


def _resize_template(tpl: np.ndarray, scale: float) -> np.ndarray:
    if abs(scale - 1.0) < 0.04:
        return tpl
    h, w = tpl.shape
    nh = max(7, int(round(h * scale)) | 1)
    nw = max(9, int(round(w * scale)) | 1)
    im = Image.fromarray(np.clip(tpl * 255.0, 0, 255).astype(np.uint8), mode="L")
    resized = im.resize((nw, nh), Image.Resampling.BILINEAR)
    return np.asarray(resized, dtype=np.float32) / 255.0


# ---------------------------------------------------------------------------
# Low-level CV primitives
# ---------------------------------------------------------------------------

def vertical_run_lengths(bw: np.ndarray) -> np.ndarray:
    """Compute exact vertical black-pixel run length at every pixel in ``bw`` (H, W)."""
    H, W = bw.shape
    if H == 0 or W == 0:
        return np.zeros((H, W), dtype=np.int16)
    bf = np.zeros((W, H + 2), dtype=np.int8)
    bf[:, 1:H + 1] = bw.T.astype(np.int8)
    df = np.diff(bf, axis=1)
    sw, sy = np.where(df == 1)
    ew, ey = np.where(df == -1)
    if len(sw) == 0:
        return np.zeros((H, W), dtype=np.int16)
    lengths = (ey - sy).astype(np.int32)
    flat_diff = np.zeros(W * (H + 1), dtype=np.int32)
    flat_diff[sw * (H + 1) + sy] += lengths
    flat_diff[ew * (H + 1) + ey] -= lengths
    out = np.cumsum(flat_diff).reshape(W, H + 1)[:, :H].T
    return out.astype(np.int16)


def _zncc_map(image: np.ndarray, template: np.ndarray, min_std: float = 0.08) -> np.ndarray:
    """Fast FFT zero-mean normalized cross-correlation (same shape as ``image``)."""
    img = np.asarray(image, dtype=np.float32)
    tpl = np.asarray(template, dtype=np.float32)
    H, W = img.shape
    th, tw = tpl.shape
    if H < th or W < tw:
        return np.zeros((H, W), dtype=np.float32)

    t_mean = float(tpl.mean())
    t_zero = tpl - t_mean
    t_norm = float(np.sqrt(np.sum(t_zero * t_zero)))
    if t_norm < 1e-6:
        return np.zeros((H, W), dtype=np.float32)

    # Numerator: cross-correlation of img with zero-mean template (valid mode)
    corr = fftconvolve(img, t_zero[::-1, ::-1], mode="valid")

    # Local sum and sum-of-squares via 2D integral images (float64 for numerical stability)
    n_pix = float(th * tw)
    ii = np.pad(img.astype(np.float64), ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    ii2 = np.pad((img.astype(np.float64) ** 2), ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)

    win_sum = ii[th:, tw:] - ii[:-th, tw:] - ii[th:, :-tw] + ii[:-th, :-tw]
    win_sq = ii2[th:, tw:] - ii2[:-th, tw:] - ii2[th:, :-tw] + ii2[:-th, :-tw]
    var = np.maximum(0.0, win_sq - (win_sum * win_sum) / n_pix)
    denom = np.sqrt(var) * t_norm

    min_denom = min_std * math.sqrt(n_pix) * t_norm
    valid_ncc = np.where(denom > min_denom, corr / np.maximum(denom, 1e-9), 0.0)
    valid_ncc = np.clip(valid_ncc, -1.0, 1.0).astype(np.float32)

    out = np.zeros((H, W), dtype=np.float32)
    y0 = th // 2
    x0 = tw // 2
    out[y0:y0 + valid_ncc.shape[0], x0:x0 + valid_ncc.shape[1]] = valid_ncc
    return out


# ---------------------------------------------------------------------------
# Staff detection, warped tracking, and line erasure
# ---------------------------------------------------------------------------

@dataclass
class StaffTrack:
    """Warped 5-line geometry for one staff inside a system crop."""

    staff_n: int  # 1-based top-to-bottom
    y_top: np.ndarray  # float32 (W,), top line L5 in system-crop y coordinates
    spacing: np.ndarray  # float32 (W,), local inter-line distance d(x)

    def line_y(self, line_idx_from_top: int, x: int | float) -> float:
        xi = int(np.clip(round(float(x)), 0, len(self.y_top) - 1))
        return float(self.y_top[xi] + line_idx_from_top * self.spacing[xi])

    def y_to_pos(self, y: float, x: float) -> float:
        """Convert system-crop y to staff step (L1=0, S1=1, ..., L5=8)."""
        xi = int(np.clip(round(float(x)), 0, len(self.y_top) - 1))
        d = max(1.0, float(self.spacing[xi]))
        return 8.0 - 2.0 * (float(y) - float(self.y_top[xi])) / d

    def pos_to_y(self, pos: float, x: float) -> float:
        """Convert staff step (L1=0, ..., L5=8) to system-crop y."""
        xi = int(np.clip(round(float(x)), 0, len(self.y_top) - 1))
        return float(self.y_top[xi] + (8.0 - float(pos)) * 0.5 * float(self.spacing[xi]))

    def median_spacing(self) -> float:
        return float(np.median(self.spacing))

    def median_center_y(self) -> float:
        return float(np.median(self.y_top + 2.0 * self.spacing))

    def five_lines_at(self, x: float) -> list[float]:
        xi = int(np.clip(round(float(x)), 0, len(self.y_top) - 1))
        yt = float(self.y_top[xi])
        sp = float(self.spacing[xi])
        return [yt + k * sp for k in range(5)]


def _detect_coarse_staves(
    thin: np.ndarray,
    bw: np.ndarray,
    z_uly_rel: int,
    z_lry_rel: int,
    *,
    expected_staves: int | None = None,
    scan_scale: float = 1.0,
) -> list[tuple[float, float]]:
    """Detect initial ``(y_top, spacing)`` for each 5-line staff inside the zone span."""
    H, W = thin.shape
    # Project short slices, then align them to the crop midpoint for each tilt.
    slice_w = min(120, max(30, W // 4))
    step = max(30, slice_w // 2)
    starts = list(range(0, max(1, W - slice_w + 1), step))
    arr_t = np.asarray([thin[:, x:x + slice_w].mean(axis=1) for x in starts], dtype=np.float32)
    arr_b = np.asarray([bw[:, x:x + slice_w].mean(axis=1) for x in starts], dtype=np.float32)
    centers = np.asarray(starts) + min(slice_w, W) / 2
    wide = W > 2900
    tilts = (0, -5, 5, -10, 10, -15, 15, -20, 20, -25, 25, -30, 30) if wide else (0,)
    rows = np.arange(H)
    slice_idx = np.arange(len(starts))[:, None]
    best_rank = (-1, -1.0)
    best_profile: np.ndarray | None = None
    best_staves: list[tuple[float, float]] = []
    best_spacing = 18.4
    for tilt in tilts:
        offsets = np.rint(tilt * (centers / W - 0.5)).astype(int)
        if tilt:
            source_rows = rows + offsets[:, None]
            clipped = np.clip(source_rows, 0, H - 1)
            valid_rows = source_rows == clipped
            aligned_t = arr_t[slice_idx, clipped] * valid_rows
            aligned_b = arr_b[slice_idx, clipped] * valid_rows
        else:
            aligned_t, aligned_b = arr_t, arr_b
        prof_t = np.percentile(aligned_t, 75, axis=0)
        prof_b = np.percentile(aligned_b, 75, axis=0)
        # A rolling max tolerates minor skew within one slice. Thick staff lines
        # on larger scans also need smoothing to put the comb at their centers.
        prof = 0.65 * maximum_filter(prof_t, size=3) + 0.35 * maximum_filter(prof_b, size=3)
        if scan_scale > 1:
            prof = 0.8 * gaussian_filter(0.65 * prof_t + 0.35 * prof_b, sigma=1.5 * scan_scale) + 0.2 * prof
        staves, spacing = _coarse_staves_from_profile(
            prof, prof_b, z_uly_rel, z_lry_rel, expected_staves, scan_scale, strict_zone=wide,
        )
        # Prefer the tilt that recovers the expected in-zone staves. When the
        # counts tie, require a stronger comb to displace the unsheared profile.
        count = len(staves) if expected_staves is not None else 0
        strength = sum(sc for sc, _ in staves)
        rank = (count, strength * (0.985 if tilt else 1.0))
        if rank > best_rank:
            best_staves, best_spacing, best_profile, best_rank = staves, spacing, prof, rank
    if best_profile is None:
        return []
    return _refine_coarse_staves(best_profile, best_staves, best_spacing)


def _coarse_staves_from_profile(
    prof: np.ndarray,
    prof_b: np.ndarray,
    z_uly_rel: int,
    z_lry_rel: int,
    expected_staves: int | None,
    scan_scale: float,
    *,
    strict_zone: bool,
) -> tuple[list[tuple[float, float]], float]:
    H = len(prof)
    # Widen the search for larger scans; dense scores can still have tight spacing.
    y_lo = max(0, z_uly_rel - 35)
    y_hi = min(H - 1, z_lry_rel + 35)
    d_grid = np.arange(14.0 / scan_scale, 24.0 * scan_scale + 0.01, 0.25)

    # Score every (y0, d) comb: 5 staff lines strong AND mid-spaces between lines relatively low
    best_d = 18.4
    best_d_score = -1.0
    for d in d_grid:
        max_y0 = int(y_hi - 4 * d)
        if max_y0 <= y_lo:
            continue
        ys = np.arange(y_lo, max_y0 + 1, dtype=np.float32)
        line_vals = np.stack([prof[np.round(ys + k * d).astype(np.int32)] for k in range(5)], axis=0)
        space_vals = np.stack([prof[np.round(ys + (k + 0.5) * d).astype(np.int32)] for k in range(4)], axis=0)
        comb = line_vals.mean(axis=0) - 0.35 * space_vals.mean(axis=0)
        min_l = line_vals.min(axis=0)
        valid = comb * (min_l > 0.25)
        if strict_zone:
            centers = ys + 2.0 * d
            valid *= (z_uly_rel <= centers) & (centers <= z_lry_rel)
        # Sum of top non-overlapping peaks (up to 4)
        top_score = float(np.sort(valid)[-min(10, len(valid)):].mean())
        if top_score > best_d_score:
            best_d_score = top_score
            best_d = float(d)

    # Evaluate comb at best_d (and refine d around best_d)
    d = best_d
    max_y0 = int(min(H - 1 - 4 * d, y_hi - 3.5 * d))
    if max_y0 <= y_lo:
        return [], d
    ys = np.arange(y_lo, max_y0 + 1, dtype=np.float32)
    line_vals = np.stack([prof[np.round(ys + k * d).astype(np.int32)] for k in range(5)], axis=0)
    space_vals = np.stack([prof[np.round(ys + (k + 0.5) * d).astype(np.int32)] for k in range(4)], axis=0)
    comb = line_vals.mean(axis=0) - 0.35 * space_vals.mean(axis=0)
    min_line = line_vals.min(axis=0)
    max_bw = maximum_filter(prof_b, size=3)
    mean_bw_lines = np.stack([max_bw[np.round(ys + k * d).astype(np.int32)] for k in range(5)], axis=0).mean(axis=0)

    # Keep candidates where all 5 lines exist and mean is strong
    score = np.where((min_line >= 0.22) & (mean_bw_lines >= 0.42), comb, 0.0)
    if strict_zone:
        centers = ys + 2.0 * d
        score *= (z_uly_rel <= centers) & (centers <= z_lry_rel)
    peaks, _ = find_peaks(score, height=0.30, distance=int(round(4.3 * d)))
    # Also check boundaries of score array in case peak is near edge
    cand = [(float(score[p]), float(ys[p])) for p in peaks]
    if not cand and score.max() > 0.20:
        p = int(np.argmax(score))
        cand = [(float(score[p]), float(ys[p]))]

    # Wide crops can include neighboring systems inside the vertical margin.
    margin = 0 if strict_zone else 25
    in_zone = [(sc, y0) for sc, y0 in cand if z_uly_rel - margin <= y0 + 2.0 * d <= z_lry_rel + margin]
    if not in_zone and not strict_zone:
        in_zone = cand

    if expected_staves is not None and len(in_zone) > expected_staves:
        in_zone.sort(key=lambda t: t[0], reverse=True)
        in_zone = in_zone[:expected_staves]

    return in_zone, d


def _refine_coarse_staves(
    prof: np.ndarray, in_zone: list[tuple[float, float]], d: float,
) -> list[tuple[float, float]]:
    """Refine the winning profile at each staff, from top to bottom."""
    H = len(prof)
    in_zone.sort(key=lambda t: t[1])
    out: list[tuple[float, float]] = []
    for _, y0 in in_zone:
        # Refine d within +-1.0 px on this staff
        best_pair = (y0, d)
        best_val = -1.0
        for dd in np.arange(d - 1.0, d + 1.01, 0.2):
            for dy in np.arange(-2.0, 2.01, 0.5):
                yy = y0 + dy
                idxs = np.round(yy + np.arange(5) * dd).astype(np.int32)
                if idxs[0] < 0 or idxs[-1] >= H:
                    continue
                val = float(prof[idxs].mean())
                if val > best_val:
                    best_val = val
                    best_pair = (float(yy), float(dd))
        out.append(best_pair)
    return out


def _fit_warped_staff(
    thin: np.ndarray,
    bw: np.ndarray,
    y0_init: float,
    d_init: float,
    staff_n: int,
    scan_scale: float = 1.0,
) -> StaffTrack:
    """Fit 5 staff lines in 60 px windows stepping by 30 px and interpolate."""
    H, W = thin.shape
    half_w = STAFF_WINDOW_W // 2
    xs = list(range(half_w, max(half_w + 1, W - half_w + 1), STAFF_WINDOW_STEP))
    if not xs:
        xs = [W // 2]

    win_x: list[float] = []
    win_y0: list[float] = []
    win_d: list[float] = []

    y_cur = y0_init
    d_cur = d_init
    centroid_radius = math.ceil(3 * scan_scale)
    # First sweep from the middle outward so we start on strong staff lines
    mid_idx = len(xs) // 2
    order = list(range(mid_idx, len(xs))) + list(range(mid_idx - 1, -1, -1))
    fitted: dict[int, tuple[float, float]] = {}

    for idx in order:
        xc = xs[idx]
        # Seed from nearest already-fitted neighbor if available
        if idx > mid_idx and (idx - 1) in fitted:
            y_ref, d_ref = fitted[idx - 1]
        elif idx < mid_idx and (idx + 1) in fitted:
            y_ref, d_ref = fitted[idx + 1]
        else:
            y_ref, d_ref = y0_init, d_init

        x0 = max(0, xc - half_w)
        x1 = min(W, xc + half_w)
        # Prefer thin_mask (pure staff lines without noteheads), slight blend of bw for broken lines
        prof_t = thin[:, x0:x1].mean(axis=1)
        prof_b = bw[:, x0:x1].mean(axis=1)
        prof = 0.80 * prof_t + 0.20 * prof_b

        # Search y0 in [y_ref - 8, y_ref + 8] step 0.5, d in [d_init - 0.8, d_init + 0.8] step 0.2
        y_lo = max(2, int(math.floor(y_ref - 8)))
        y_hi = min(H - 3 - int(math.ceil(4 * (d_init + 1.0))), int(math.ceil(y_ref + 8)))
        if y_hi < y_lo:
            continue

        # Smooth 3-px weighted average for sub-pixel peak stability
        prof_s = (gaussian_filter(prof, sigma=1.3 * scan_scale) if scan_scale > 1 else
                  np.convolve(prof, np.array([0.25, 0.5, 0.25], dtype=np.float32), mode="same"))

        # Coarse 5-line comb search
        best_sc = -1.0
        best_y = y_ref
        best_d = d_ref
        for d_try in (d_init - 0.6, d_init - 0.3, d_init, d_init + 0.3, d_init + 0.6):
            ys_try = np.arange(y_lo, y_hi + 0.51, 0.5, dtype=np.float32)
            # Linear interpolation of prof_s at 5 line positions
            ks = np.arange(5, dtype=np.float32)[:, None]
            pos_mat = ys_try[None, :] + ks * d_try
            idx0 = np.clip(np.floor(pos_mat).astype(np.int32), 0, H - 2)
            frac = pos_mat - idx0
            vals = prof_s[idx0] * (1.0 - frac) + prof_s[idx0 + 1] * frac
            sc = vals.mean(axis=0)
            j = int(np.argmax(sc))
            if float(sc[j]) > best_sc:
                best_sc = float(sc[j])
                best_y = float(ys_try[j])
                best_d = float(d_try)

        if best_sc < 0.22:
            continue

        # Refine each line with an intensity-weighted centroid at the scan scale.
        found_k: list[float] = []
        found_y: list[float] = []
        for k in range(5):
            yc = best_y + k * best_d
            r0 = max(0, int(round(yc)) - centroid_radius)
            r1 = min(H, int(round(yc)) + centroid_radius + 1)
            seg = prof_t[r0:r1]
            if seg.max() < 0.20:
                seg = prof[r0:r1]
            if seg.max() >= 0.25:
                weights = np.maximum(0.0, seg - 0.15 * float(seg.max()))
                wsum = float(weights.sum())
                if wsum > 1e-6:
                    yk = float(np.sum(np.arange(r0, r1, dtype=np.float64) * weights) / wsum)
                    found_k.append(float(k))
                    found_y.append(yk)

        if len(found_k) >= 4:
            ka = np.asarray(found_k, dtype=np.float64)
            ya = np.asarray(found_y, dtype=np.float64)
            # Ordinary least squares y = y0 + k * d
            km = ka.mean()
            ym = ya.mean()
            denom = float(np.sum((ka - km) ** 2))
            if denom > 0:
                d_fit = float(np.sum((ka - km) * (ya - ym)) / denom)
                y0_fit = float(ym - d_fit * km)
                if abs(d_fit - d_init) <= 1.2 * scan_scale and abs(y0_fit - y_ref) <= 9.0:
                    fitted[idx] = (y0_fit, d_fit)
                    continue

        if best_sc >= 0.30 and abs(best_y - y_ref) <= 8.0:
            fitted[idx] = (best_y, best_d)

    for idx in sorted(fitted):
        win_x.append(float(xs[idx]))
        win_y0.append(fitted[idx][0])
        win_d.append(fitted[idx][1])

    all_x = np.arange(W, dtype=np.float64)
    if len(win_x) == 0:
        y_top_arr = np.full(W, y0_init, dtype=np.float32)
        d_arr = np.full(W, d_init, dtype=np.float32)
    elif len(win_x) == 1:
        y_top_arr = np.full(W, win_y0[0], dtype=np.float32)
        d_arr = np.full(W, win_d[0], dtype=np.float32)
    else:
        wx = np.asarray(win_x, dtype=np.float64)
        wy = np.asarray(win_y0, dtype=np.float64)
        wd = np.asarray(win_d, dtype=np.float64)
        # Median-filter 5-window outlier rejection on warped staff curve
        if len(wy) >= 5:
            med_y = median_filter(wy, size=5, mode="nearest")
            med_d = median_filter(wd, size=5, mode="nearest")
            keep = (np.abs(wy - med_y) <= 3.0) & (np.abs(wd - med_d) <= 0.8)
            if keep.sum() >= 2:
                wx, wy, wd = wx[keep], wy[keep], wd[keep]
        if len(wy) >= 3:
            wy = median_filter(wy, size=3, mode="nearest")
            wd = median_filter(wd, size=3, mode="nearest")
        y_top_arr = np.interp(all_x, wx, wy).astype(np.float32)
        d_arr = np.interp(all_x, wx, wd).astype(np.float32)

    return StaffTrack(staff_n=staff_n, y_top=y_top_arr, spacing=d_arr)


def _erase_staff_lines(
    bw: np.ndarray,
    vrl: np.ndarray,
    staves: list[StaffTrack],
    max_run_px: int = MAX_STAFF_RUN_PX,
    *,
    line_band_px: int = 2,
) -> np.ndarray:
    """Erase vertical runs of <= ``max_run_px`` px touching any fitted staff line."""
    H, W = bw.shape
    erased = bw.copy()
    xs = np.arange(W, dtype=np.int32)
    thin = (vrl > 0) & (vrl <= max_run_px)
    # Mark pixels around any staff line that belong to a short vertical run,
    # and erase the full short run covering that line (at most +-max_run_px).
    line_band = np.zeros((H, W), dtype=bool)
    for st in staves:
        for k in range(5):
            yc = np.round(st.y_top + k * st.spacing).astype(np.int32)
            for dy in range(-line_band_px, line_band_px + 1):
                yy = np.clip(yc + dy, 0, H - 1)
                line_band[yy, xs] = True
    seed = thin & line_band
    # Expand vertically inside `thin` up to max_run_px so the entire staff-line run is erased
    mask = seed.copy()
    for _ in range(max_run_px):
        up = np.zeros_like(mask)
        down = np.zeros_like(mask)
        up[:-1, :] = mask[1:, :]
        down[1:, :] = mask[:-1, :]
        nxt = mask | (thin & (up | down))
        if np.array_equal(nxt, mask):
            break
        mask = nxt
    erased[mask] = False
    return erased


# ---------------------------------------------------------------------------
# Peak detection & NMS
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DetectedHead:
    """A single merged notehead candidate detected on a system crop."""

    x: float  # system-crop x
    y: float  # system-crop y
    head_type: str  # "filled" | "half" | "whole"
    score: float
    staff_n: int  # 1-based nearest staff
    pos: float  # staff step (L1=0 .. L5=8)
    scores_by_type: dict[str, float] = field(default_factory=dict)


def _detect_noteheads_in_system(
    erased_bw: np.ndarray,
    staves: list[StaffTrack],
    templates: NoteheadTemplates,
    *,
    detect_floor: float = HIT_DETECT_FLOOR,
    normalize_by_ref: bool = True,
) -> tuple[dict[str, np.ndarray], list[DetectedHead]]:
    """Compute Gaussian-smoothed, type-normalized ZNCC maps and return merged NMS hits."""
    H, W = erased_bw.shape
    img_f = gaussian_filter(erased_bw.astype(np.float32), sigma=ZNCC_BLUR_SIGMA)
    med_d = float(np.median([s.median_spacing() for s in staves])) if staves else templates.staff_space_px
    scale = med_d / max(1.0, templates.staff_space_px)
    scale_up = _staff_scale_up(med_d)
    nms_dx, nms_dy = round(NMS_DX_PX * scale_up), round(NMS_DY_PX * scale_up)

    score_maps: dict[str, np.ndarray] = {}
    for htype, tpl in templates.by_type().items():
        tpl_s = gaussian_filter(_resize_template(tpl, scale), sigma=ZNCC_BLUR_SIGMA)
        raw_map = _zncc_map(img_f, tpl_s)
        if normalize_by_ref:
            ref = templates.ref_for(htype)
            score_maps[htype] = np.clip(raw_map / ref, 0.0, 1.0).astype(np.float32)
        else:
            score_maps[htype] = np.clip(raw_map, 0.0, 1.0).astype(np.float32)

    if not staves:
        return score_maps, []

    # Find local peaks per template in a neighborhood scaled from 7 by 5 px.
    raw_candidates: list[tuple[float, int, int, str]] = []
    for htype, smap in score_maps.items():
        loc_max = maximum_filter(smap, size=(round(5 * scale_up), round(7 * scale_up)))
        ys, xs = np.where((smap >= detect_floor) & (smap == loc_max))
        for y, x in zip(ys.tolist(), xs.tolist()):
            raw_candidates.append((float(smap[y, x]), x, y, htype))

    raw_candidates.sort(key=lambda t: t[0], reverse=True)

    # Greedy NMS merge within a rectangle scaled from 12 by 6 px.
    merged: list[DetectedHead] = []
    # Each cell can contain only one kept peak. Only adjacent cells can
    # contain another peak within both suppression radii.
    kept_xy: dict[tuple[int, int], tuple[int, int]] = {}
    for sc, x, y, htype in raw_candidates:
        ix, iy = x // (nms_dx + 1), y // (nms_dy + 1)
        neighbors = (
            kept_xy.get((jx, jy))
            for jx in range(ix - 1, ix + 2)
            for jy in range(iy - 1, iy + 2)
        )
        if any(peak is not None and abs(x - peak[0]) <= nms_dx and abs(y - peak[1]) <= nms_dy
               for peak in neighbors):
            continue
        kept_xy[ix, iy] = (x, y)

        # Assign to nearest staff at column x
        best_st = min(staves, key=lambda st: abs(y - (float(st.y_top[x]) + 2.0 * float(st.spacing[x]))))
        pos = best_st.y_to_pos(float(y), float(x))
        # Ignore hits wildly far from any staff (> 16 steps away, e.g. page headers/text)
        if pos < -12.0 or pos > 20.0:
            continue
        sbt = {ht: float(score_maps[ht][y, x]) for ht in ("filled", "half", "whole")}
        merged.append(
            DetectedHead(
                x=float(x),
                y=float(y),
                head_type=htype,
                score=sc,
                staff_n=best_st.staff_n,
                pos=pos,
                scores_by_type=sbt,
            )
        )

    merged.sort(key=lambda h: (h.x, h.staff_n, -h.pos))
    return score_maps, merged


# ---------------------------------------------------------------------------
# Page geometry container and loader
# ---------------------------------------------------------------------------

@dataclass
class SystemGeometry:
    """Measured staff lines, erased image, ZNCC maps, and hits for one system."""

    system_index: int  # 1-based
    crop_ulx: int
    crop_uly: int
    crop_lrx: int
    crop_lry: int
    zones: list[dict[str, Any]]
    staves: list[StaffTrack]
    bw: np.ndarray
    erased_bw: np.ndarray
    vrl: np.ndarray
    score_maps: dict[str, np.ndarray]
    hits: list[DetectedHead]
    staff_run_limit: int = STAFF_TRACK_MAX_RUN_PX
    erase_run_limit: int = MAX_STAFF_RUN_PX
    larger_head_templates: dict[str, tuple[np.ndarray, float]] = field(default_factory=dict)

    @cached_property
    def scale_up(self) -> float:
        d = float(np.median([s.median_spacing() for s in self.staves])) if self.staves else REFERENCE_STAFF_SPACE_PX
        return _staff_scale_up(d)

    def bar_x_span(self, zone: dict[str, Any]) -> tuple[float, float]:
        """Return ``(x0, x1)`` in system-crop coordinates for a measure zone."""
        x0 = max(0.0, float(zone["ulx"] - self.crop_ulx))
        x1 = min(float(self.bw.shape[1] - 1), float(zone["lrx"] - self.crop_ulx))
        return x0, max(x0 + 1.0, x1)

    def staff_by_n(self, staff_n: int) -> StaffTrack | None:
        for st in self.staves:
            if st.staff_n == staff_n:
                return st
        return None

    def ruler_payload(self, *, sample_step_px: int = 80) -> dict[str, Any]:
        """Export compact scan-coordinate warped staff-line geometry for Workbench/overlays."""
        W = self.bw.shape[1]
        xs_rel = list(range(0, W, max(16, int(sample_step_px))))
        if not xs_rel or xs_rel[-1] != W - 1:
            xs_rel.append(max(0, W - 1))
        staves_out = []
        for st in self.staves:
            lines_abs = [
                [
                    [int(self.crop_ulx + x), round(float(self.crop_uly + st.y_top[x] + k * st.spacing[x]), 1)]
                    for x in xs_rel
                ]
                for k in range(5)
            ]
            staves_out.append({
                "staff_n": st.staff_n,
                "median_spacing": round(st.median_spacing(), 2),
                "lines": lines_abs,  # index 0 = top line L5 .. index 4 = bottom line L1
            })
        return {
            "system": self.system_index,
            "crop_box": [self.crop_ulx, self.crop_uly, self.crop_lrx, self.crop_lry],
            "staves": staves_out,
        }


@dataclass
class PageGeometry:
    """Cached CV geometry for all systems of a page scan."""

    scan_path: str
    image_width: int
    image_height: int
    templates_fingerprint: str
    systems: list[SystemGeometry]
    measure_to_system: dict[str, tuple[int, dict[str, Any]]] = field(default_factory=dict)

    def system_for_measure(self, measure_id: str, measure_n: str = "") -> tuple[SystemGeometry | None, dict[str, Any] | None]:
        rec = self.measure_to_system.get(measure_id)
        if rec is None and measure_n:
            rec = self.measure_to_system.get(f"n:{measure_n}")
        if rec is None:
            return None, None
        sys_idx, zone = rec
        if 1 <= sys_idx <= len(self.systems):
            return self.systems[sys_idx - 1], zone
        return None, None

    def staff_ruler_by_system(self, *, sample_step_px: int = 80) -> dict[int, dict[str, Any]]:
        return {s.system_index: s.ruler_payload(sample_step_px=sample_step_px) for s in self.systems}


def _normalize_zone_systems(zones: Any) -> list[list[dict[str, Any]]]:
    """Accept ``zone_systems``, a ``stage0_manifest`` page record, or an MEI path/Element."""
    if isinstance(zones, dict):
        if "zone_systems" in zones:
            return zones["zone_systems"]
        raise ValueError("zones dict must contain 'zone_systems'")
    if isinstance(zones, (str, Path)):
        p = Path(zones)
        if p.suffix.lower() == ".json":
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "zone_systems" in data:
                return data["zone_systems"]
            if isinstance(data, list):
                return data
            raise ValueError(f"Unsupported zones JSON in {p}")
        root = ET.parse(p).getroot()
        return extract_zone_systems_from_mei(root)
    if isinstance(zones, ET.Element):
        return extract_zone_systems_from_mei(zones)
    if isinstance(zones, list):
        if not zones:
            return []
        if isinstance(zones[0], dict):
            return [zones]
        return zones
    raise TypeError(f"Unsupported zones argument type: {type(zones).__name__}")


def extract_zone_systems_from_mei(
    mei_root: ET.Element,
    *,
    surface_index: int = 1,
    image_size: tuple[int, int] | None = None,
) -> list[list[dict[str, Any]]]:
    """Extract ``zone_systems`` from an MEI ``<facsimile>`` + ``<section>``."""
    surfaces = mei_root.findall(f".//{MEI}facsimile/{MEI}surface")
    if not surfaces or surface_index < 1 or surface_index > len(surfaces):
        return []
    surf = surfaces[surface_index - 1]
    surf_id = surf.get(XML_ID, "")
    graphic = surf.find(f"{MEI}graphic")
    g_w = int(round(float(graphic.get("width") or 0))) if graphic is not None else 0
    g_h = int(round(float(graphic.get("height") or 0))) if graphic is not None else 0
    has_four = all(surf.get(k) is not None for k in ("ulx", "uly", "lrx", "lry"))
    s_left = int(round(float(surf.get("ulx") or 0))) if has_four else 0
    s_top = int(round(float(surf.get("uly") or 0))) if has_four else 0
    s_right = int(round(float(surf.get("lrx") or g_w)))
    s_bottom = int(round(float(surf.get("lry") or g_h)))
    sw, sh = s_right - s_left, s_bottom - s_top

    zones_by_id: dict[str, dict[str, Any]] = {}
    for z in surf.findall(f"{MEI}zone"):
        if z.get("type") not in (None, "measure"):
            continue
        zid = z.get(XML_ID, "")
        if not zid:
            continue
        rec = {
            "zone_id": zid,
            "ulx": int(round(float(z.get("ulx") or 0))),
            "uly": int(round(float(z.get("uly") or 0))),
            "lrx": int(round(float(z.get("lrx") or 0))),
            "lry": int(round(float(z.get("lry") or 0))),
        }
        if image_size is not None and sw > 0 and sh > 0 and (s_left, s_top, sw, sh) != (0, 0, image_size[0], image_size[1]):
            iw, ih = image_size
            rec["ulx"] = round((rec["ulx"] - s_left) * iw / sw)
            rec["uly"] = round((rec["uly"] - s_top) * ih / sh)
            rec["lrx"] = round((rec["lrx"] - s_left) * iw / sw)
            rec["lry"] = round((rec["lry"] - s_top) * ih / sh)
        zones_by_id[zid] = rec

    sec = mei_root.find(f".//{MEI}section")
    if sec is None:
        return []

    multi_surf = len(surfaces) > 1
    in_page = not multi_surf
    cur: list[dict[str, Any]] = []
    systems: list[list[dict[str, Any]]] = []
    for ch in sec:
        if not isinstance(ch.tag, str):
            continue
        tag = _local(ch.tag)
        if tag == "pb" and multi_surf:
            pb_surf = (ch.get("facs") or "").removeprefix("#")
            if in_page and cur:
                systems.append(cur)
                cur = []
            in_page = (pb_surf == surf_id) if surf_id else (ch.get("n") == str(surface_index))
        elif tag == "sb" and in_page:
            if cur:
                systems.append(cur)
                cur = []
        elif tag == "measure" and in_page:
            mid = ch.get(XML_ID, "")
            links = (ch.get("facs") or "").split()
            zid = links[0].removeprefix("#") if links else ""
            if zid in zones_by_id:
                zrec = dict(zones_by_id[zid])
                zrec["measure_id"] = mid
                zrec["measure_n"] = ch.get("n", "")
                cur.append(zrec)
    if cur:
        systems.append(cur)
    return systems


def load_page(
    scan: Path | str | Image.Image | np.ndarray,
    zones: Any,
    *,
    templates: NoteheadTemplates | None = None,
    grey_threshold: int = DEFAULT_GREY_THRESHOLD,
    expected_staves: int | None = None,
    use_cache: bool = True,
    detect_noteheads: bool = True,
) -> PageGeometry:
    """Detect warped staff lines and notehead candidates for every system on a page.

    Results are cached in memory by ``(scan_path, mtime, zones_hash, template_fp)``.
    """
    tpl = templates or _templates_for_paths(Path(scan) if isinstance(scan, (str, Path)) else None)
    zone_systems = _normalize_zone_systems(zones)

    scan_key = ""
    cache_key: tuple[Any, ...] | None = None
    if isinstance(scan, (str, Path)):
        scan_path = Path(scan).resolve()
        scan_key = str(scan_path)
        st = scan_path.stat()
        z_hash = hashlib.sha256(
            json.dumps(
                [
                    [
                        (z.get("zone_id"), z.get("measure_id"), z.get("measure_n"), z.get("ulx"), z.get("uly"), z.get("lrx"), z.get("lry"))
                        for z in sys_z
                    ]
                    for sys_z in zone_systems
                ],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]
        cache_key = (scan_key, st.st_mtime_ns, st.st_size, z_hash, tpl.fingerprint(), int(grey_threshold), expected_staves, detect_noteheads)
        if use_cache and cache_key in _PAGE_CACHE:
            _PAGE_CACHE.move_to_end(cache_key)
            return _PAGE_CACHE[cache_key]
        with Image.open(scan_path) as im:
            gray = np.asarray(im.convert("L"), dtype=np.uint8)
    elif isinstance(scan, Image.Image):
        gray = np.asarray(scan.convert("L"), dtype=np.uint8)
        scan_key = "<PIL.Image>"
    elif isinstance(scan, np.ndarray):
        arr = scan
        if arr.ndim == 3:
            gray = np.asarray(Image.fromarray(arr).convert("L"), dtype=np.uint8)
        else:
            gray = arr.astype(np.uint8, copy=False)
        scan_key = "<ndarray>"
    else:
        raise TypeError(f"Unsupported scan type: {type(scan).__name__}")

    img_h, img_w = gray.shape
    bw_full = gray < int(grey_threshold)
    scan_scale = max(1.0, img_w / 2900)
    track_run_px = round(STAFF_TRACK_MAX_RUN_PX * scan_scale)

    systems: list[SystemGeometry] = []
    measure_to_system: dict[str, tuple[int, dict[str, Any]]] = {}

    for sys_idx, sys_z in enumerate(zone_systems, start=1):
        valid_z = [z for z in sys_z if all(k in z for k in ("ulx", "uly", "lrx", "lry"))]
        if not valid_z:
            continue
        ulx = max(0, min(int(z["ulx"]) for z in valid_z))
        lrx = min(img_w, max(int(z["lrx"]) for z in valid_z))
        z_uly = max(0, min(int(z["uly"]) for z in valid_z))
        z_lry = min(img_h, max(int(z["lry"]) for z in valid_z))
        uly = max(0, z_uly - SYSTEM_MARGIN_PX)
        lry = min(img_h, z_lry + SYSTEM_MARGIN_PX)
        if lrx <= ulx or lry <= uly:
            continue

        crop_bw = bw_full[uly:lry, ulx:lrx]
        vrl = vertical_run_lengths(crop_bw)
        thin = (vrl > 0) & (vrl <= track_run_px)
        coarse = _detect_coarse_staves(
            thin,
            crop_bw,
            z_uly_rel=z_uly - uly,
            z_lry_rel=z_lry - uly,
            expected_staves=expected_staves,
            scan_scale=scan_scale,
        )
        staves = [
            _fit_warped_staff(thin, crop_bw, y0_init=y0, d_init=d0, staff_n=s_i, scan_scale=scan_scale)
            for s_i, (y0, d0) in enumerate(coarse, start=1)
        ]
        med_d = float(np.median([s.median_spacing() for s in staves])) if staves else REFERENCE_STAFF_SPACE_PX
        scale_up = _staff_scale_up(med_d)
        erase_run_px = round(MAX_STAFF_RUN_PX * scale_up)
        larger_head_templates = {}
        if detect_noteheads:
            erased_bw = _erase_staff_lines(
                crop_bw, vrl, staves, max_run_px=erase_run_px, line_band_px=round(2 * scale_up),
            )
            score_maps, hits = _detect_noteheads_in_system(erased_bw, staves, tpl)
            if med_d > 21.0 and tpl.staff_space_px > 21.0:
                # Some larger type is wider and taller than the median head.
                # Keep this variant out of hit detection and DP column selection.
                larger_scale = 1.12 * med_d / tpl.staff_space_px
                larger_head_templates = {
                    ht: (gaussian_filter(_resize_template(arr, larger_scale), sigma=ZNCC_BLUR_SIGMA), tpl.ref_for(ht))
                    for ht, arr in tpl.by_type().items()
                }
        else:
            erased_bw, score_maps, hits = crop_bw, {}, []

        sg = SystemGeometry(
            system_index=sys_idx,
            crop_ulx=ulx,
            crop_uly=uly,
            crop_lrx=lrx,
            crop_lry=lry,
            zones=valid_z,
            staves=staves,
            bw=crop_bw,
            erased_bw=erased_bw,
            vrl=vrl,
            score_maps=score_maps,
            hits=hits,
            staff_run_limit=track_run_px,
            erase_run_limit=erase_run_px,
            larger_head_templates=larger_head_templates,
        )
        systems.append(sg)
        for z in valid_z:
            mid = str(z.get("measure_id") or "")
            mn = str(z.get("measure_n") or "")
            if mid:
                measure_to_system[mid] = (len(systems), z)
            if mn and f"n:{mn}" not in measure_to_system:
                measure_to_system[f"n:{mn}"] = (len(systems), z)

    page = PageGeometry(
        scan_path=scan_key,
        image_width=img_w,
        image_height=img_h,
        templates_fingerprint=tpl.fingerprint(),
        systems=systems,
        measure_to_system=measure_to_system,
    )
    if use_cache and cache_key is not None:
        _PAGE_CACHE[cache_key] = page
        while len(_PAGE_CACHE) > _PAGE_CACHE_MAX:
            _PAGE_CACHE.popitem(last=False)
    return page


# ---------------------------------------------------------------------------
# MEI pitch / clef / onset extraction
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EncodedNote:
    measure_id: str
    measure_n: str
    note_id: str
    staff_n: int  # visual staff (accounting for cross-staff @staff)
    home_staff_n: int
    layer_n: str
    onset_q: float  # quarter-note offset from bar start
    pname: str
    oct: int
    dur: str
    head_type: str  # "filled" | "half" | "whole" | "breve" | "long"
    clef: str  # e.g. "G2", "F4", "C3"
    encoded_pos: float  # staff step (L1=0 .. L5=8)
    is_cross_bar_punctus_candidate: bool = False


def pitch_to_staff_pos(pname: str, oct_val: int, clef_shape: str, clef_line: int, clef_dis: int = 0) -> float:
    """Map ``(pname, oct)`` under ``(clef_shape, clef_line)`` to staff step (L1=0..L5=8)."""
    diat = int(oct_val) * 7 + _DIATONIC_MAP[pname.lower()]
    anchor = _CLEF_ANCHOR_DIATONIC[clef_shape.upper()] + clef_dis
    anchor_step = 2 * (int(clef_line) - 1)
    return float(anchor_step + (diat - anchor))


def staff_pos_to_pitch_label(pos: int, clef_shape: str, clef_line: int, clef_dis: int = 0) -> str:
    """Convert an integer staff step ``pos`` back to letter+octave (e.g. ``'d4'``)."""
    anchor = _CLEF_ANCHOR_DIATONIC[clef_shape.upper()] + clef_dis
    anchor_step = 2 * (int(clef_line) - 1)
    diat = anchor + (int(pos) - anchor_step)
    oct_val, step = divmod(diat, 7)
    return f"{_DIATONIC_NAMES[step]}{oct_val}"


def _dur_to_head_type(dur: str) -> str:
    d = (dur or "4").strip().lower()
    if d == "breve":
        return "breve"
    if d == "long":
        return "long"
    if d == "1":
        return "whole"
    if d == "2":
        return "half"
    return "filled"


def _event_duration_quarters(el: ET.Element, tuplet_ratio: Fraction = Fraction(1, 1)) -> Fraction:
    dur = (el.get("dur") or "").strip().lower()
    base = _DUR_QUARTERS.get(dur, Fraction(0, 1))
    if base == 0:
        return Fraction(0, 1)
    dots = int(el.get("dots") or 0)
    mult = Fraction(2 ** (dots + 1) - 1, 2 ** dots) if dots > 0 else Fraction(1, 1)
    return base * mult * tuplet_ratio


def _parse_clef_attrs(el: ET.Element, *, prefix: str = "") -> tuple[str, int, int] | None:
    shape = el.get(f"{prefix}shape")
    line = el.get(f"{prefix}line")
    if not shape or not line:
        return None
    shape_u = shape.strip().upper()
    if shape_u not in _CLEF_ANCHOR_DIATONIC or not str(line).strip().isdigit():
        return None
    dis_raw = el.get(f"{prefix}dis")
    dis_place = (el.get(f"{prefix}dis.place") or "").strip().lower()
    dis = 0
    if dis_raw == "8":
        dis = 7 if dis_place == "above" else -7
    elif dis_raw == "15":
        dis = 14 if dis_place == "above" else -14
    return (shape_u, int(line), dis)


def _extract_measure_notes(
    mei_root: ET.Element,
    *,
    target_measure_ids: set[str] | None = None,
) -> dict[str, list[EncodedNote]]:
    """Walk MEI score in document order, tracking clefs, mid-bar clefs, and onsets."""
    # Active clef per staff_n (int): (shape, line, dis)
    clefs: dict[int, tuple[str, int, int]] = {}
    for sdef in mei_root.findall(f".//{MEI}scoreDef//{MEI}staffDef"):
        sn_raw = sdef.get("n")
        if sn_raw and sn_raw.isdigit():
            c = _parse_clef_attrs(sdef, prefix="clef.")
            if c is None:
                c_el = sdef.find(f"{MEI}clef")
                if c_el is not None:
                    c = _parse_clef_attrs(c_el)
            if c is not None and int(sn_raw) not in clefs:
                clefs[int(sn_raw)] = c

    # Index all elements by xml:id to resolve <clef sameas="#..."/>
    clefs_by_id: dict[str, tuple[str, int, int]] = {}
    for el in mei_root.iter(f"{MEI}clef"):
        xid = el.get(XML_ID, "")
        c = _parse_clef_attrs(el)
        if xid and c is not None:
            clefs_by_id[xid] = c

    def _update_clefs_from_scoredef(sd: ET.Element) -> None:
        for sdef in sd.findall(f".//{MEI}staffDef"):
            sn_raw = sdef.get("n")
            if sn_raw and sn_raw.isdigit():
                c = _parse_clef_attrs(sdef, prefix="clef.")
                if c is None:
                    c_el = sdef.find(f"{MEI}clef")
                    if c_el is not None:
                        c = _parse_clef_attrs(c_el)
                if c is not None:
                    clefs[int(sn_raw)] = c

    def _resolve_clef(el: ET.Element) -> tuple[str, int, int] | None:
        c = _parse_clef_attrs(el)
        if c is not None:
            return c
        sameas = (el.get("sameas") or "").removeprefix("#")
        return clefs_by_id.get(sameas)

    out: dict[str, list[EncodedNote]] = {}
    tie_starts_by_end: dict[str, set[str]] = defaultdict(set)
    for tie in mei_root.iter(f"{MEI}tie"):
        start = (tie.get("startid") or "").removeprefix("#")
        end = (tie.get("endid") or "").removeprefix("#")
        if start and end:
            tie_starts_by_end[end].add(start)
    tie_start_ids = {nid for starts in tie_starts_by_end.values() for nid in starts}
    previous_tie_starts: dict[str, tuple[int, str, int, Fraction]] = {}

    def _walk_section(parent: ET.Element) -> None:
        nonlocal previous_tie_starts
        for ch in parent:
            if not isinstance(ch.tag, str):
                continue
            tag = _local(ch.tag)
            if tag == "scoreDef":
                _update_clefs_from_scoredef(ch)
            elif tag in ("section", "ending"):
                _walk_section(ch)
            elif tag == "measure":
                mid = ch.get(XML_ID, "")
                mn = ch.get("n", "")
                want = (target_measure_ids is None) or (mid in target_measure_ids)

                # First collect all mid-bar clef changes per staff keyed by onset
                # so cross-staff notes and sibling layers always see the exact clef at onset t.
                staff_clef_events: dict[int, list[tuple[Fraction, tuple[str, int, int]]]] = {}
                raw_notes_bar: list[tuple[Fraction, str, int, int, str, str, int, str, Fraction]] = []
                current_tie_starts: dict[str, tuple[int, str, int, Fraction]] = {}

                def _record_note(
                    note: ET.Element,
                    t: Fraction,
                    home_staff: int,
                    layer_n: str,
                    tuplet_ratio: Fraction,
                    chord: ET.Element | None = None,
                ) -> None:
                    nid = note.get(XML_ID, "")
                    if not want and nid not in tie_start_ids:
                        return
                    pname = (note.get("pname") or "").strip().lower()
                    oct_s = note.get("oct")
                    if pname not in _DIATONIC_MAP or oct_s is None or not oct_s.lstrip("-").isdigit():
                        return
                    oct_val = int(oct_s)
                    staff_raw = note.get("staff", "")
                    chord_staff = chord.get("staff", "") if chord is not None else ""
                    vis_staff = (
                        int(staff_raw) if staff_raw.isdigit()
                        else (int(chord_staff) or home_staff) if chord_staff.isdigit()
                        else home_staff
                    )
                    dur_el = chord if chord is not None and not note.get("dur") else note
                    dur = (dur_el.get("dur") or "4").strip().lower()
                    duration = _event_duration_quarters(dur_el, tuplet_ratio)
                    if nid in tie_start_ids and not int(dur_el.get("dots") or 0):
                        current_tie_starts[nid] = (vis_staff, pname, oct_val, duration)
                    if want:
                        raw_notes_bar.append((t, nid, vis_staff, home_staff, layer_n, pname, oct_val, dur, duration))

                def _walk_layer(
                    container: ET.Element,
                    home_staff: int,
                    layer_n: str,
                    t: Fraction,
                    tuplet_ratio: Fraction,
                ) -> Fraction:
                    for item in container:
                        if not isinstance(item.tag, str):
                            continue
                        itag = _local(item.tag)
                        if itag == "clef":
                            c = _resolve_clef(item)
                            if c is not None:
                                staff_clef_events.setdefault(home_staff, []).append((t, c))
                        elif itag in ("beam", "bTrem", "fTrem"):
                            t = _walk_layer(item, home_staff, layer_n, t, tuplet_ratio)
                        elif itag == "tuplet":
                            num = int(item.get("num") or 3)
                            numbase = int(item.get("numbase") or 2)
                            ratio = tuplet_ratio * Fraction(numbase, max(1, num))
                            t = _walk_layer(item, home_staff, layer_n, t, ratio)
                        elif itag == "chord":
                            for cn in item.findall(f"{MEI}note"):
                                _record_note(cn, t, home_staff, layer_n, tuplet_ratio, item)
                            dt = _event_duration_quarters(item, tuplet_ratio)
                            if dt == 0:
                                first_n = item.find(f"{MEI}note")
                                if first_n is not None:
                                    dt = _event_duration_quarters(first_n, tuplet_ratio)
                            t += dt
                        elif itag == "note":
                            if item.get("grace") is not None:
                                continue
                            _record_note(item, t, home_staff, layer_n, tuplet_ratio)
                            t += _event_duration_quarters(item, tuplet_ratio)
                        elif itag in ("rest", "space"):
                            t += _event_duration_quarters(item, tuplet_ratio)
                    return t

                for st_el in ch.findall(f"{MEI}staff"):
                    sn_raw = st_el.get("n")
                    if not sn_raw or not sn_raw.isdigit():
                        continue
                    sn = int(sn_raw)
                    for ly_el in st_el.findall(f"{MEI}layer"):
                        ln = ly_el.get("n", "1")
                        _walk_layer(ly_el, sn, ln, Fraction(0, 1), Fraction(1, 1))

                # Sort clef events per staff and resolve pitches for this measure
                for sn, evs in staff_clef_events.items():
                    evs.sort(key=lambda pair: pair[0])

                if want:
                    bar_notes: list[EncodedNote] = []
                    for t, nid, vis_st, home_st, ln, pname, oct_val, ndur, duration in raw_notes_bar:
                        # Determine active clef on vis_st at onset t
                        clef = clefs.get(vis_st, ("G", 2, 0) if vis_st == 1 else ("F", 4, 0))
                        for ct, cc in staff_clef_events.get(vis_st, ()):
                            if ct <= t:
                                clef = cc
                            else:
                                break
                        pos = pitch_to_staff_pos(pname, oct_val, clef[0], clef[1], clef[2])
                        bar_notes.append(
                            EncodedNote(
                                measure_id=mid,
                                measure_n=mn,
                                note_id=nid,
                                staff_n=vis_st,
                                home_staff_n=home_st,
                                layer_n=ln,
                                onset_q=float(t),
                                pname=pname,
                                oct=oct_val,
                                dur=ndur,
                                head_type=_dur_to_head_type(ndur),
                                clef=f"{clef[0]}{clef[1]}",
                                encoded_pos=pos,
                                is_cross_bar_punctus_candidate=t == 0 and duration > 0 and any(
                                    previous_tie_starts.get(start) == (vis_st, pname, oct_val, 2 * duration)
                                    for start in tie_starts_by_end.get(nid, ())
                                ),
                            )
                        )
                    out[mid] = bar_notes
                previous_tie_starts = current_tie_starts

                # Advance outgoing clefs to the final clef on each staff in this bar
                for sn, evs in staff_clef_events.items():
                    if evs:
                        clefs[sn] = evs[-1][1]

    score = mei_root.find(f".//{MEI}score")
    if score is not None:
        sd0 = score.find(f"{MEI}scoreDef")
        if sd0 is not None:
            _update_clefs_from_scoredef(sd0)
        for sec in score.findall(f"{MEI}section"):
            _walk_section(sec)
    else:
        _walk_section(mei_root)
    return out


# ---------------------------------------------------------------------------
# Scoring: DP onset-to-column alignment + raw probe + ledger offsets + breves
# ---------------------------------------------------------------------------

@dataclass
class NoteScore:
    note_id: str
    measure_id: str
    measure_n: str
    staff_n: int
    layer_n: str
    onset_q: float
    pname: str
    oct: int
    dur: str
    head_type: str
    clef: str
    encoded_pos: float
    best_pos: float | None
    best_pos_score: float
    score: float
    matched_x: float | None
    matched_head_type: str | None
    flagged: bool
    is_breve_like: bool = False
    estimated_x: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "note_id": self.note_id,
            "measure_id": self.measure_id,
            "measure_n": self.measure_n,
            "staff_n": self.staff_n,
            "layer_n": self.layer_n,
            "onset_q": round(self.onset_q, 4),
            "pitch": f"{self.pname}{self.oct}",
            "dur": self.dur,
            "head_type": self.head_type,
            "clef": self.clef,
            "encoded_pos": round(self.encoded_pos, 2),
            "best_pos": round(self.best_pos, 2) if self.best_pos is not None else None,
            "best_pos_score": round(self.best_pos_score, 3),
            "score": round(self.score, 3),
            "matched_x": round(self.matched_x, 1) if self.matched_x is not None else None,
            "matched_head_type": self.matched_head_type,
            "flagged": self.flagged,
            "is_breve_like": self.is_breve_like,
            "estimated_x": round(self.estimated_x, 1) if self.estimated_x is not None else None,
        }


@dataclass
class MeasureScore:
    measure_id: str
    measure_n: str
    system_index: int
    notes: list[NoteScore]
    min_score: float
    ordinary_min_score: float | None
    breve_min_score: float | None
    flagged: bool
    flagged_note_count: int
    ordinary_flagged: bool
    breve_flagged: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "measure_id": self.measure_id,
            "measure_n": self.measure_n,
            "system": self.system_index,
            "note_count": len(self.notes),
            "min_score": round(self.min_score, 3),
            "ordinary_min_score": round(self.ordinary_min_score, 3) if self.ordinary_min_score is not None else None,
            "breve_min_score": round(self.breve_min_score, 3) if self.breve_min_score is not None else None,
            "flagged": self.flagged,
            "ordinary_flagged": self.ordinary_flagged,
            "breve_flagged": self.breve_flagged,
            "flagged_note_count": self.flagged_note_count,
            "flagged_notes": [n.to_dict() for n in self.notes if n.flagged],
            "notes": [n.to_dict() for n in self.notes],
        }


@dataclass
class PageScoreResult:
    scan_path: str
    threshold: float
    breve_threshold: float
    measures: list[MeasureScore]
    by_measure_id: dict[str, MeasureScore]

    @property
    def flagged_measures(self) -> list[MeasureScore]:
        return [m for m in self.measures if m.flagged]

    def to_dict(self, *, include_all_notes: bool = False) -> dict[str, Any]:
        ms = []
        for m in self.measures:
            d = m.to_dict()
            if not include_all_notes:
                d.pop("notes", None)
            ms.append(d)
        return {
            "scan_path": self.scan_path,
            "threshold": self.threshold,
            "breve_threshold": self.breve_threshold,
            "total_measures": len(self.measures),
            "flagged_measure_count": len(self.flagged_measures),
            "flagged_measure_ids": [m.measure_id for m in self.flagged_measures],
            "measures": ms,
        }


def _ledger_positions(encoded_pos: float) -> list[float]:
    """Return candidate staff steps for ``encoded_pos`` (expanding outward on/beyond first ledger line)."""
    if encoded_pos <= -2.0:
        return [encoded_pos - off for off in LEDGER_EXTRA_STEPS]
    if encoded_pos >= 10.0:
        return [encoded_pos + off for off in LEDGER_EXTRA_STEPS]
    return [encoded_pos]


def _probe_raw_score(
    sys_geom: SystemGeometry,
    staff: StaffTrack,
    encoded_pos: float,
    head_type: str,
    x_center: float,
    *,
    dx_px: int = 8,
    dy_px: int | None = None,
    excluded_xy: list[tuple[float, float]] | None = None,
    x_min: float | None = None,
    x_max: float | None = None,
) -> tuple[float, float, str]:
    """Probe raw ZNCC maps at ``(x_center ± dx, y(encoded_pos) ± dy)`` with ledger-line outward offsets.

    Pixels within ``NMS_DX_PX x NMS_DY_PX`` of any ``excluded_xy`` point (already
    claimed by another note) are masked out so one printed head cannot satisfy two
    competing notes.
    """
    H, W = sys_geom.bw.shape
    scale_up = sys_geom.scale_up
    if dy_px is None:
        dy_px = round(PROBE_VERT_PX * scale_up)
    nms_dx, nms_dy = round(NMS_DX_PX * scale_up), round(NMS_DY_PX * scale_up)
    x0 = max(0, int(round(x_center)) - dx_px)
    x1 = min(W, int(round(x_center)) + dx_px + 1)
    if x_min is not None:
        x0 = max(x0, int(math.floor(float(x_min))))
    if x_max is not None:
        x1 = min(x1, int(math.ceil(float(x_max))) + 1)
    if x1 <= x0:
        return 0.0, x_center, head_type

    best_score = 0.0
    best_x = x_center
    best_ht = head_type
    cand_positions = _ledger_positions(encoded_pos)

    for p_try in cand_positions:
        yc = staff.pos_to_y(p_try, x_center)
        y0 = max(0, int(round(yc)) - dy_px)
        y1 = min(H, int(round(yc)) + dy_px + 1)
        if y1 <= y0:
            continue
        excl_mask: np.ndarray | None = None
        if excluded_xy:
            yy = np.arange(y0, y1)[:, None]
            xx = np.arange(x0, x1)[None, :]
            m = np.zeros((y1 - y0, x1 - x0), dtype=bool)
            for ex, ey in excluded_xy:
                m |= (np.abs(xx - ex) <= nms_dx) & (np.abs(yy - ey) <= nms_dy)
            if m.all():
                continue
            excl_mask = m
        for ht, smap in sys_geom.score_maps.items():
            weight = 1.0 if ht == head_type else WRONG_HEAD_WEIGHT
            patch = smap[y0:y1, x0:x1]
            if patch.size == 0:
                continue
            if excl_mask is not None:
                patch = np.where(excl_mask, 0.0, patch)
            val = float(patch.max()) * weight
            if val > best_score:
                best_score = val
                idx = int(np.argmax(patch))
                _, lx = divmod(idx, patch.shape[1])
                best_x = float(x0 + lx)
                best_ht = ht
    return best_score, best_x, best_ht


def _best_printed_pos_near_x(
    sys_geom: SystemGeometry,
    staff: StaffTrack,
    bar_hits: list[DetectedHead],
    head_type: str,
    x_center: float,
    encoded_pos: float,
    *,
    horiz_px: float = DP_MAX_HORIZ_PX,
) -> tuple[float | None, float]:
    """Find the strongest printed head position on ``staff`` near ``x_center``."""
    best_pos: float | None = None
    best_sc = 0.0
    for h in bar_hits:
        if h.staff_n != staff.staff_n:
            continue
        if abs(h.x - x_center) > horiz_px:
            continue
        # Score using matching head type if available, else penalized best
        sc_same = h.scores_by_type.get(head_type, 0.0)
        sc_any = h.score * (1.0 if h.head_type == head_type else WRONG_HEAD_WEIGHT)
        sc = max(sc_same, sc_any)
        # Prefer close pitch on ties
        if sc > best_sc + 1e-4 or (abs(sc - best_sc) <= 1e-4 and best_pos is not None and abs(h.pos - encoded_pos) < abs(best_pos - encoded_pos)):
            best_sc = sc
            best_pos = h.pos
    return best_pos, best_sc


def _score_larger_matched_head(
    sys_geom: SystemGeometry,
    staff: StaffTrack,
    note: EncodedNote,
    hit: DetectedHead,
) -> float:
    """Check a larger template only at an already assigned same-type head."""
    variant = sys_geom.larger_head_templates.get(note.head_type)
    if variant is None or hit.head_type != note.head_type:
        return 0.0
    template, ref = variant
    hh, hw = (n // 2 for n in template.shape)
    x, y = round(hit.x), round(hit.y)
    height, width = sys_geom.erased_bw.shape
    # Include the smoothing margin around the correlation window.
    border = math.ceil(4 * ZNCC_BLUR_SIGMA) + 2
    if x < hw + border or x + hw + border >= width or y < hh + border or y + hh + border >= height:
        return 0.0
    patch = sys_geom.erased_bw[y - hh - border:y + hh + border + 1, x - hw - border:x + hw + border + 1]
    smap = _zncc_map(gaussian_filter(patch.astype(np.float32), sigma=ZNCC_BLUR_SIGMA), template)
    cx, cy = hw + border, hh + border
    positions = _ledger_positions(note.encoded_pos)
    return min(1.0, max(
        (float(smap[cy + dy, cx + dx]) / ref
         for dx in (-2, -1, 0, 1, 2)
         for dy in (-1, 0, 1)
         if any(abs(staff.y_to_pos(y + dy, x + dx) - pos) <= DP_MAX_VERT_STEPS for pos in positions)),
        default=0.0,
    ))


def _match_note_to_hits(
    note: EncodedNote,
    col_x: float,
    bar_hits: list[DetectedHead],
    *,
    horiz_px: float = DP_MAX_HORIZ_PX,
    x_min: float | None = None,
    x_max: float | None = None,
    vert_steps: float = DP_MAX_VERT_STEPS,
) -> tuple[float, DetectedHead | None]:
    """Best score of ``note`` against detected hits near ``col_x``."""
    cand_positions = _ledger_positions(note.encoded_pos)
    lo = col_x - horiz_px if x_min is None else max(col_x - horiz_px, x_min)
    hi = col_x + horiz_px if x_max is None else min(col_x + horiz_px, x_max)
    best_sc = 0.0
    best_hit: DetectedHead | None = None
    for h in bar_hits:
        if h.staff_n != note.staff_n:
            continue
        if h.x < lo or h.x > hi:
            continue
        if not any(abs(h.pos - p_try) <= vert_steps for p_try in cand_positions):
            continue
        sc_same = h.scores_by_type.get(note.head_type, 0.0)
        sc_other = h.score * (1.0 if h.head_type == note.head_type else WRONG_HEAD_WEIGHT)
        sc = max(sc_same, sc_other)
        if sc > best_sc:
            best_sc = sc
            best_hit = h
    return best_sc, best_hit


def _cluster_bar_columns(bar_hits: list[DetectedHead], max_diameter_px: float = 16.0) -> list[float]:
    """Cluster printed hit x-coordinates in a bar into bounded-width vertical columns."""
    if not bar_hits:
        return []
    xs = sorted(h.x for h in bar_hits)
    cols: list[list[float]] = [[xs[0]]]
    for x in xs[1:]:
        if x - cols[-1][0] <= max_diameter_px:
            cols[-1].append(x)
        else:
            cols.append([x])
    return [float(np.median(c)) for c in cols]


def _match_onset_notes_one_to_one(
    notes_i: list[EncodedNote],
    col_x: float,
    bar_hits: list[DetectedHead],
    *,
    horiz_px: float = DP_MAX_HORIZ_PX,
    vert_steps: float = DP_MAX_VERT_STEPS,
    scale_up: float = 1.0,
) -> tuple[float, dict[int, tuple[float, DetectedHead | None]]]:
    """Assign printed hits near ``col_x`` to notes in one onset with 1-to-1 conservation.

    A single physical notehead may be shared ONLY by genuine cross-layer unisons
    (different ``layer_n`` at the exact same ``(staff_n, encoded_pos)``). Notes in
    the same layer (e.g. a chord) or at distinct pitches compete 1-to-1 greedily by
    score so unison-collapse edits (e.g. ``[g4, c5] -> [g4, g4]``) cannot share one
    printed notehead.
    """
    candidates: list[tuple[float, int, int, DetectedHead]] = []
    for k, note in enumerate(notes_i):
        cand_positions = _ledger_positions(note.encoded_pos)
        for h_idx, h in enumerate(bar_hits):
            if h.staff_n != note.staff_n:
                continue
            if abs(h.x - col_x) > horiz_px:
                continue
            if not any(abs(h.pos - p_try) <= vert_steps for p_try in cand_positions):
                continue
            sc_same = h.scores_by_type.get(note.head_type, 0.0)
            sc_other = h.score * (1.0 if h.head_type == note.head_type else WRONG_HEAD_WEIGHT)
            sc = max(sc_same, sc_other)
            if sc > 0.0:
                candidates.append((sc, k, h_idx, h))

    # Prefer hits centered on col_x over a slightly higher-scoring neighbor 20+ px away
    candidates.sort(key=lambda t: (t[0] - 0.008 * abs(t[3].x - col_x) / scale_up, t[0]), reverse=True)
    assigned: dict[int, tuple[float, DetectedHead | None]] = {}
    # Map hit index -> list of (staff_n, layer_n, encoded_pos) claims already attached to it
    hit_claims: dict[int, list[tuple[int, str, float]]] = {}
    total = 0.0

    for sc, k, h_idx, h in candidates:
        if k in assigned:
            continue
        note = notes_i[k]
        claims = hit_claims.get(h_idx)
        if claims:
            # Allow sharing ONLY for genuine cross-layer exact unisons on the same staff
            if any(
                (cl_layer == note.layer_n) or (cl_staff != note.staff_n) or (abs(cl_pos - note.encoded_pos) > 1e-6)
                for cl_staff, cl_layer, cl_pos in claims
            ):
                continue
        assigned[k] = (sc, h)
        hit_claims.setdefault(h_idx, []).append((note.staff_n, note.layer_n, note.encoded_pos))
        # Distance-weighted DP alignment score so true column centers (dx ~ 0) always beat
        # adjacent noise columns 15-25 px away, preventing two onsets from collapsing onto one chord.
        dx = abs(h.x - col_x)
        total += sc * max(0.25, 1.0 - 0.02 * dx / scale_up)

    return total, assigned


def _align_onsets_dp(
    onsets: list[tuple[float, list[EncodedNote]]],
    columns: list[float],
    bar_hits: list[DetectedHead],
    x0: float,
    x1: float,
    *,
    scale_up: float = 1.0,
) -> list[tuple[float | None, dict[int, tuple[float, DetectedHead | None]]]]:
    """Monotonically align encoded onset groups to printed x-columns via DP.

    Returns per-onset ``(aligned_x, {note_idx_in_onset: (score, hit)})``.
    """
    M = len(onsets)
    C = len(columns)
    if M == 0:
        return []
    if C == 0:
        return [(None, {}) for _ in range(M)]

    # Precompute match quality matrix W[i, j] using full DP_MAX_HORIZ_PX (30 px) with
    # 1-to-1 hit conservation inside each onset cell.
    w_mat = np.zeros((M, C), dtype=np.float64)
    cell_matches: list[list[dict[int, tuple[float, DetectedHead | None]]]] = [[{} for _ in range(C)] for _ in range(M)]
    horiz_px = DP_MAX_HORIZ_PX * scale_up

    for i, (_, notes_i) in enumerate(onsets):
        staves_i = {n.staff_n for n in notes_i}
        for j, cx in enumerate(columns):
            total, cm = _match_onset_notes_one_to_one(notes_i, cx, bar_hits, horiz_px=horiz_px, scale_up=scale_up)
            # Small column-existence tie-breaker so shifted notes prefer a real column on their staff
            has_any_staff_hit = any(h.staff_n in staves_i and abs(h.x - cx) <= horiz_px for h in bar_hits)
            if has_any_staff_hit:
                total += 0.04 * len(notes_i)
            # Small positional prior matching fractional onset index to fractional bar x
            frac_i = (i + 0.5) / max(1.0, float(M))
            frac_x = (cx - x0) / max(1.0, x1 - x0)
            total -= 0.03 * abs(frac_i - frac_x)
            w_mat[i, j] = total
            cell_matches[i][j] = cm

    # DP: dp[i, j] = best total score aligning onsets 0..i with onset i assigned to column j.
    # Strongly prefer strict monotonic advance (prev_j < j); same-column reuse carries a penalty
    # larger than any single-note match so a wrong note cannot collapse backward onto a previous
    # onset's column, while genuinely crowded bars (fewer columns than onsets) stay aligned.
    NEG_INF = -1e9
    dp = np.full((M, C), NEG_INF, dtype=np.float64)
    parent = np.full((M, C), -1, dtype=np.int32)

    for j in range(C):
        dp[0, j] = w_mat[0, j]

    for i in range(1, M):
        for j in range(C):
            best_val = NEG_INF
            best_p = -1
            cx_j = columns[j]
            for pj in range(j):
                gap = cx_j - columns[pj]
                # Small penalty if two consecutive onsets land on suspiciously close columns (<18 px)
                close_pen = 0.35 * max(1, len(onsets[i][1])) if gap < 18.0 * scale_up else 0.0
                v = dp[i - 1, pj] + w_mat[i, j] - close_pen
                if v > best_val:
                    best_val = v
                    best_p = pj
            same_val = dp[i - 1, j] + w_mat[i, j] - 1.25 * max(1, len(onsets[i][1]))
            if same_val > best_val:
                best_val = same_val
                best_p = j
            dp[i, j] = best_val
            parent[i, j] = best_p

    # Backtrack from best final column
    end_j = int(np.argmax(dp[M - 1]))
    chosen = [0] * M
    cur = end_j
    for i in range(M - 1, -1, -1):
        chosen[i] = max(0, cur)
        cur = int(parent[i, cur]) if cur >= 0 else 0

    return [(columns[chosen[i]], cell_matches[i][chosen[i]]) for i in range(M)]


# ---------------------------------------------------------------------------
# Breve / Longa detector (Appendix B step 9)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BreveCandidate:
    x_center: float
    y_center: float
    pos: float
    width_px: int
    score: float


def _detect_breves_in_bar(
    sys_geom: SystemGeometry,
    staff: StaffTrack,
    x0: float,
    x1: float,
    *,
    min_width_px: int = BREVE_MIN_BAR_WIDTH_PX,
) -> list[BreveCandidate]:
    """Detect breves/longas as pairs of thick horizontal bars >= ``min_width_px`` wide.

    In 1892 DdT typography, a breve or longa consists of two thick horizontal
    bars (top & bottom rims, each >= 26 px wide and >= 4 px tall after staff
    line erasure) separated vertically by ~0.6..1.15 staff spaces, enclosing a
    hollow interior and flanked by vertical side bars.
    """
    H, W = sys_geom.bw.shape
    ix0 = max(0, int(math.floor(x0)))
    ix1 = min(W, int(math.ceil(x1)))
    xm = 0.5 * (ix0 + ix1)
    d = max(10.0, float(staff.spacing[int(np.clip(round(xm), 0, W - 1))]))
    scale_up = max(1.0, d / REFERENCE_STAFF_SPACE_PX)
    min_width_px = max(min_width_px, round(BREVE_MIN_BAR_WIDTH_PX * scale_up))
    if ix1 - ix0 < min_width_px:
        return []
    max_thick = round(13 * scale_up)
    gap_max = round(4 * scale_up)
    margin_4, margin_5, margin_6, margin_8 = (round(n * scale_up) for n in (4, 5, 6, 8))
    y_min = max(0, int(math.floor(staff.pos_to_y(14.0, xm))))
    y_max = min(H, int(math.ceil(staff.pos_to_y(-6.0, xm))))
    if y_max <= y_min + int(d):
        return []

    # Recover rims overlapping a line using original runs thicker than the erased
    # staff ink. Retain the five-pixel cutoff for the original Band 1 typography.
    thick_vrl_min = 5 if sys_geom.erase_run_limit <= 5 else sys_geom.erase_run_limit + 1
    patch_erased = sys_geom.erased_bw[y_min:y_max, ix0:ix1]
    patch_thick = sys_geom.bw[y_min:y_max, ix0:ix1] & (sys_geom.vrl[y_min:y_max, ix0:ix1] >= thick_vrl_min)
    rim_mask = patch_erased | patch_thick

    # Bridge small horizontal ink dropouts in damaged metal type.
    ph, pw = rim_mask.shape
    closed = rim_mask.copy()
    if pw >= 7:
        for gap in range(1, gap_max + 1):
            step_w = gap + 1
            both = rim_mask[:, :-step_w] & rim_mask[:, step_w:]
            for offset in range(1, step_w):
                closed[:, offset:pw - step_w + offset] |= both

    # Collect thick horizontal bar segments (merged across consecutive rows of same x-span)
    row_bars: list[tuple[int, int, int]] = []  # (y_rel, sx, ex)
    max_bar_w = int(round(d * 7.5))
    for yr in range(ph):
        row = closed[yr]
        if int(row.sum()) < min_width_px:
            continue
        padded = np.concatenate(([0], row.astype(np.int8), [0]))
        diff = np.diff(padded)
        starts = np.where(diff == 1)[0]
        ends = np.where(diff == -1)[0]
        for s, e in zip(starts.tolist(), ends.tolist()):
            w = e - s
            if min_width_px <= w <= max_bar_w:
                # Verify real ink density (not mostly bridged gaps)
                if float(rim_mask[yr, s:e].mean()) >= 0.70:
                    row_bars.append((yr, s, e))

    if not row_bars:
        return []

    # Group consecutive rows with overlapping x-ranges into solid horizontal bars
    # Each bar: (y_top, y_bot, x_start, x_end, thickness)
    bars: list[tuple[float, float, int, int, int]] = []
    used = [False] * len(row_bars)
    for i, (y_i, s_i, e_i) in enumerate(row_bars):
        if used[i]:
            continue
        used[i] = True
        ys_g = [y_i]
        ss_g = [s_i]
        es_g = [e_i]
        for j in range(i + 1, len(row_bars)):
            if used[j]:
                continue
            y_j, s_j, e_j = row_bars[j]
            if y_j > max(ys_g) + 2:
                break
            ov = min(max(es_g), e_j) - max(min(ss_g), s_j)
            min_w = min(e_j - s_j, int(np.median(es_g) - np.median(ss_g)))
            if ov >= 0.55 * max(1, min_w) and ov >= min_width_px:
                used[j] = True
                ys_g.append(y_j)
                ss_g.append(s_j)
                es_g.append(e_j)
        thick = max(ys_g) - min(ys_g) + 1
        if 3 <= thick <= max_thick:
            bars.append((float(min(ys_g)), float(max(ys_g)), int(np.min(ss_g)), int(np.max(es_g)), thick))

    # Pair top & bottom thick horizontal bars separated by 0.55*d .. 1.25*d vertically with aligned x-span
    raw_cands: list[BreveCandidate] = []
    for i in range(len(bars)):
        yt1, yb1, s1, e1, th1 = bars[i]
        yc1 = 0.5 * (yt1 + yb1)
        for j in range(i + 1, len(bars)):
            yt2, yb2, s2, e2, th2 = bars[j]
            yc2 = 0.5 * (yt2 + yb2)
            dy = yc2 - yc1
            if not (0.55 * d <= dy <= 1.28 * d):
                continue
            ov_s = max(s1, s2)
            ov_e = min(e1, e2)
            ov_w = ov_e - ov_s
            if ov_w < min_width_px:
                continue
            # Check hollow interior between the two rims (middle 50% horizontally, strictly between yb1 and yt2)
            in_y0 = int(math.ceil(yb1)) + 1
            in_y1 = int(math.floor(yt2))
            in_x0 = ov_s + max(4, ov_w // 5)
            in_x1 = ov_e - max(4, ov_w // 5)
            if in_y1 <= in_y0 or in_x1 <= in_x0:
                continue
            xc_abs = float(ix0) + 0.5 * (ov_s + ov_e)
            yc_abs = float(y_min) + 0.5 * (yc1 + yc2)
            interior = patch_erased[in_y0:in_y1, in_x0:in_x1]
            interior_ink = float(interior.mean())
            if interior_ink > 0.35 and sys_geom.erase_run_limit > MAX_STAFF_RUN_PX:
                # Worn type can connect the center staff line to the rims,
                # leaving remnants even after erasure. Check for the hollow
                # outside that fitted line before rejecting a line-centered pair.
                line_y = min(staff.five_lines_at(xc_abs), key=lambda ly: abs(ly - yc_abs))
                if abs(line_y - yc_abs) <= 0.20 * d:
                    rows = np.arange(y_min + in_y0, y_min + in_y1)
                    off_line = np.abs(rows - line_y) > (sys_geom.erase_run_limit + 1) / 2
                    if off_line.sum() >= max(2, round(0.1 * d)):
                        interior_ink = float(interior[off_line].mean())
            if interior_ink > 0.35:
                continue  # solid black block or dense beam, not a hollow breve/longa

            # Measure flanking vertical side strokes (or vertical ink near left & right ends of the pair)
            side_y0 = max(0, int(math.floor(yt1)) - margin_4)
            side_y1 = min(ph, int(math.ceil(yb2)) + margin_5)
            left_band = patch_erased[side_y0:side_y1, max(0, ov_s - margin_6):min(pw, ov_s + margin_8)]
            right_band = patch_erased[side_y0:side_y1, max(0, ov_e - margin_8):min(pw, ov_e + margin_6)]
            left_v = float(left_band.max(axis=1).mean()) if left_band.size else 0.0
            right_v = float(right_band.max(axis=1).mean()) if right_band.size else 0.0

            # Width quality + hollowness + vertical sides + rim symmetry
            w_score = min(1.0, ov_w / (34.0 * scale_up))
            hollow_score = max(0.0, 1.0 - interior_ink * 2.0)
            side_score = 0.5 * (left_v + right_v)
            dy_ideal = 0.86 * d
            sep_score = max(0.0, 1.0 - abs(dy - dy_ideal) / (0.55 * d))
            score = 0.30 * w_score + 0.30 * hollow_score + 0.25 * side_score + 0.15 * sep_score

            pos = staff.y_to_pos(yc_abs, xc_abs)
            raw_cands.append(BreveCandidate(x_center=xc_abs, y_center=yc_abs, pos=pos, width_px=int(ov_w), score=float(score)))

    # NMS merge nearby breve candidates
    raw_cands.sort(key=lambda c: c.score, reverse=True)
    kept: list[BreveCandidate] = []
    for c in raw_cands:
        if any(abs(c.x_center - k.x_center) <= 22.0 * scale_up
               and abs(c.y_center - k.y_center) <= 10.0 * scale_up for k in kept):
            continue
        kept.append(c)
    return kept


def _score_breve_note(
    note: EncodedNote,
    sys_geom: SystemGeometry,
    staff: StaffTrack,
    x0: float,
    x1: float,
    breve_cands: list[BreveCandidate],
    *,
    breve_threshold: float,
) -> NoteScore:
    """Score a breve or longa against detected double-bar candidates (with whole-note fallback check)."""
    best_match_sc = 0.0
    best_match_x: float | None = None
    best_any_pos: float | None = None
    best_any_sc = 0.0

    cand_positions = _ledger_positions(note.encoded_pos)
    for c in breve_cands:
        if c.score > best_any_sc:
            best_any_sc = c.score
            best_any_pos = c.pos
        if any(abs(c.pos - p_try) <= 0.65 for p_try in cand_positions):
            if c.score > best_match_sc:
                best_match_sc = c.score
                best_match_x = c.x_center

    return NoteScore(
        note_id=note.note_id,
        measure_id=note.measure_id,
        measure_n=note.measure_n,
        staff_n=note.staff_n,
        layer_n=note.layer_n,
        onset_q=note.onset_q,
        pname=note.pname,
        oct=note.oct,
        dur=note.dur,
        head_type=note.head_type,
        clef=note.clef,
        encoded_pos=note.encoded_pos,
        best_pos=best_any_pos,
        best_pos_score=best_any_sc,
        score=best_match_sc,
        matched_x=best_match_x,
        matched_head_type="breve" if best_match_sc > 0 else None,
        flagged=best_match_sc < breve_threshold,
        is_breve_like=True,
        estimated_x=0.5 * (float(x0) + float(x1)),
    )


def _load_mei_root(mei: Path | str | ET.Element) -> ET.Element:
    if isinstance(mei, ET.Element):
        return mei
    if isinstance(mei, Path):
        return ET.parse(mei).getroot()
    if isinstance(mei, str):
        if mei.lstrip().startswith("<"):
            return ET.fromstring(mei.encode("utf-8"))
        return ET.parse(mei).getroot()
    raise TypeError(f"Unsupported mei argument type: {type(mei).__name__}")


def _expected_mei_staves(root: ET.Element) -> int | None:
    counts = {
        len(score_def.findall(f".//{MEI}staffDef"))
        for score_def in root.iter(f"{MEI}scoreDef")
    } - {0}
    return next(iter(counts)) if len(counts) == 1 else None


def _clamp_x(x: float, x_min: float, x_max: float) -> float:
    return min(max(float(x), float(x_min)), float(x_max))


def _staff_line_x0(sys_geom: SystemGeometry) -> float:
    """Leftmost x where fitted staff lines have thin-run coverage across staves."""
    H, W = sys_geom.bw.shape
    thin = (sys_geom.vrl > 0) & (sys_geom.vrl <= sys_geom.staff_run_limit)
    if not sys_geom.staves or W <= 0:
        return 0.0
    min_hits = max(1, len(sys_geom.staves))
    for x in range(W):
        hits = 0
        for st in sys_geom.staves:
            covered = 0
            for k in range(5):
                yi = int(round(st.line_y(k, x)))
                y0 = max(0, yi - 1)
                y1 = min(H, yi + 2)
                if y1 > y0 and bool(thin[y0:y1, x].any()):
                    covered += 1
            if covered >= 3:
                hits += 1
        if hits >= min_hits:
            return float(x)
    return 0.0


def _is_system_initial_zone(sys_geom: SystemGeometry, zone: dict[str, Any]) -> bool:
    if not sys_geom.zones:
        return False
    first = sys_geom.zones[0]
    if zone is first:
        return True
    if first.get("measure_id") or first.get("zone_id"):
        return (
            str(zone.get("measure_id") or "") == str(first.get("measure_id") or "")
            and str(zone.get("zone_id") or "") == str(first.get("zone_id") or "")
        )
    return bool(first.get("measure_n")) and str(zone.get("measure_n")) == str(first["measure_n"])


def system_initial_music_x0(sys_geom: SystemGeometry, zone: dict[str, Any]) -> float:
    """Ink-aware left music bound for the first bar of a system.

    Returns the zone ``x0`` unchanged unless this zone is system-initial AND
    brace/clef header ink is actually present. Never clips real notes at
    ``>= 5.4 * d`` from ``staff_x0``.
    """
    x0, x1 = sys_geom.bar_x_span(zone)
    if not _is_system_initial_zone(sys_geom, zone) or not sys_geom.staves:
        return x0

    staff_x0 = _staff_line_x0(sys_geom)
    d = float(np.median([st.median_spacing() for st in sys_geom.staves]))
    d = max(8.0, d)
    H, W = sys_geom.erased_bw.shape
    y_top = min(float(st.y_top[int(np.clip(round(staff_x0), 0, max(0, W - 1)))]) for st in sys_geom.staves)
    y_bot = max(
        float(st.y_top[int(np.clip(round(staff_x0), 0, max(0, W - 1)))] + 4.0 * st.spacing[int(np.clip(round(staff_x0), 0, max(0, W - 1)))])
        for st in sys_geom.staves
    )
    band_y0 = max(0, int(math.floor(y_top - d)))
    band_y1 = min(H, int(math.ceil(y_bot + d)))
    win_x0 = max(0, int(math.floor(staff_x0 - 2.0 * d)))
    win_x1 = min(W, int(math.ceil(staff_x0 + 3.0 * d)))
    if band_y1 <= band_y0 or win_x1 <= win_x0:
        return x0
    header = sys_geom.erased_bw[band_y0:band_y1, win_x0:win_x1]
    if header.size == 0 or not bool(header.any()):
        return x0

    cluster_right = float(win_x0)
    col_sums = header.sum(axis=0)
    ink_cols = np.flatnonzero(col_sums > 0)
    if ink_cols.size:
        cluster_right = float(win_x0 + int(ink_cols[-1]) + 1)

    lo = staff_x0 + 2.2 * d
    hi = min(staff_x0 + 3.8 * d, x0 + 0.42 * (x1 - x0), x1 - 2.0 * d)
    if hi < lo:
        return x0
    music_x0 = min(max(cluster_right, lo), hi)
    # Never move the left bound left of the zone start in a way that expands into the previous bar,
    # but DO advance it past the header when the zone starts at the brace/clef.
    return max(x0, music_x0) if music_x0 > x0 else x0


def _detect_barline_punctus(
    note: EncodedNote,
    sys_geom: SystemGeometry,
    bar_hits: list[DetectedHead],
    x0: float,
    x1: float,
    threshold: float,
    *,
    system_initial: bool = False,
    music_x0: float | None = None,
) -> NoteScore | None:
    """Verify isolated dot ink in the opening of a measure (including system openings)."""
    staff = sys_geom.staff_by_n(note.staff_n)
    if staff is None:
        return None
    d = staff.median_spacing()
    anchor_x = music_x0 if (system_initial and music_x0 is not None) else x0
    left = anchor_x + 0.3 * d
    right = min(x1, anchor_x + (6.5 if system_initial else 4.5) * d)
    h, w = sys_geom.erased_bw.shape
    # Pad the search so large symbols crossing its bounds cannot look like dots.
    ix0, ix1 = max(0, math.floor(left - 0.6 * d)), min(w, math.ceil(right + 0.6 * d))
    y = staff.pos_to_y(note.encoded_pos, (left + right) / 2)
    iy0, iy1 = max(0, math.floor(y - 1.3 * d)), min(h, math.ceil(y + 1.3 * d))
    if left > right or ix0 >= ix1 or iy0 >= iy1:
        return None
    components, _ = label(sys_geom.erased_bw[iy0:iy1, ix0:ix1], structure=np.ones((3, 3)))
    dot_steps = (
        (note.encoded_pos,) if round(note.encoded_pos) % 2
        else (note.encoded_pos - 1, note.encoded_pos, note.encoded_pos + 1)
    )
    dots: list[tuple[float, float]] = []
    for index, (ys, xs) in enumerate(find_objects(components), start=1):
        height, width = ys.stop - ys.start, xs.stop - xs.start
        if not (0.22 * d <= width <= 0.78 * d and height <= 1.45 * d):
            continue
        if ys.start == 0 or ys.stop == components.shape[0] or xs.start == 0 or xs.stop == components.shape[1]:
            continue
        # Dots touching a line can retain a thin vertical spur after erasure.
        # Measure the compact core on rows with substantial horizontal ink.
        ink = components[ys, xs] == index
        row_widths = ink.sum(axis=1)
        core_rows = row_widths >= 0.65 * row_widths.max()
        ink_y, ink_x = np.nonzero(ink & core_rows[:, None])
        core_height = int(ink_y[-1] - ink_y[0] + 1)
        if not 0.18 * d <= core_height <= 0.90 * d or max(width, core_height) > 2.25 * min(width, core_height):
            continue
        if len(ink_x) < max(0.05 * d * d, 0.50 * width * core_height):
            continue
        dot_x = ix0 + xs.start + float(ink_x.mean())
        if not left <= dot_x <= right:
            continue
        dot_y = iy0 + ys.start + float(ink_y.mean())
        pos = staff.y_to_pos(dot_y, dot_x)
        if not any(abs(pos - step) <= 0.5 for step in dot_steps):
            continue
        # A printed head followed by an augmentation dot still belongs in DP.
        head_limit = dot_x + 0.5 * d
        head_score, _ = _match_note_to_hits(
            note, anchor_x, bar_hits, horiz_px=head_limit - anchor_x, x_min=anchor_x, x_max=head_limit,
        )
        if head_score < threshold:
            dots.append((dot_x, pos))
    if not dots:
        return None
    dot_x, pos = min(dots)
    return NoteScore(
        note_id=note.note_id,
        measure_id=note.measure_id,
        measure_n=note.measure_n,
        staff_n=note.staff_n,
        layer_n=note.layer_n,
        onset_q=note.onset_q,
        pname=note.pname,
        oct=note.oct,
        dur=note.dur,
        head_type=note.head_type,
        clef=note.clef,
        encoded_pos=note.encoded_pos,
        best_pos=pos,
        best_pos_score=1.0,
        score=max(1.0, threshold),
        matched_x=dot_x,
        matched_head_type="punctus",
        flagged=False,
        is_breve_like=False,
        estimated_x=dot_x,
    )


def score_notes(
    mei: Path | str | ET.Element,
    page: PageGeometry,
    *,
    measure_ids: set[str] | list[str] | None = None,
    threshold: float = DEFAULT_THRESHOLD,
    breve_threshold: float = DEFAULT_BREVE_THRESHOLD,
) -> PageScoreResult:
    """Score every encoded note in ``mei`` against printed heads in ``page``."""
    root = _load_mei_root(mei)
    target_ids = set(measure_ids) if measure_ids is not None else None
    notes_by_mid = _extract_measure_notes(root, target_measure_ids=target_ids)

    measure_scores: list[MeasureScore] = []
    by_mid: dict[str, MeasureScore] = {}

    for mid, notes in notes_by_mid.items():
        if not notes:
            continue
        mn = notes[0].measure_n
        sys_geom, zone = page.system_for_measure(mid, mn)
        if sys_geom is None or zone is None or not sys_geom.staves:
            continue

        x0, x1 = sys_geom.bar_x_span(zone)
        scale_up = sys_geom.scale_up
        horiz_px = DP_MAX_HORIZ_PX * scale_up
        margin = 12.0 * scale_up
        music_x0 = system_initial_music_x0(sys_geom, zone)
        hit_left = music_x0 if music_x0 > x0 else x0 - margin
        bar_hits = [h for h in sys_geom.hits if hit_left <= h.x <= x1 + margin]

        note_scores: list[NoteScore] = []
        ordinary: list[EncodedNote] = []
        breve_like: list[EncodedNote] = []
        system_initial = _is_system_initial_zone(sys_geom, zone)
        for note in notes:
            if note.head_type in ("breve", "long"):
                breve_like.append(note)
                continue
            if note.is_cross_bar_punctus_candidate:
                punctus = _detect_barline_punctus(
                    note, sys_geom, bar_hits, x0, x1, threshold,
                    system_initial=system_initial, music_x0=music_x0,
                )
                if punctus is not None:
                    note_scores.append(punctus)
                    continue
            ordinary.append(note)

        # 1. Ordinary notes: DP align onset columns + raw probe fallback
        if ordinary:
            onset_map: dict[float, list[EncodedNote]] = {}
            for n in ordinary:
                onset_map.setdefault(round(n.onset_q, 6), []).append(n)
            ordered_onsets = sorted(onset_map.items(), key=lambda kv: kv[0])
            columns = _cluster_bar_columns(bar_hits, max_diameter_px=16.0 * scale_up)
            aligned = _align_onsets_dp(ordered_onsets, columns, bar_hits, music_x0, x1, scale_up=scale_up)

            # Enforce global 1-to-1 physical hit conservation across the entire bar via
            # distance-weighted greedy assignment so a note whose preferred hit belongs to
            # a closer neighboring onset cleanly falls back to its own printed notehead.
            bar_candidates: list[tuple[float, float, bool, int, int, int, DetectedHead]] = []
            for idx_o, ((_, notes_i), (cx, _)) in enumerate(zip(ordered_onsets, aligned)):
                if cx is None:
                    continue
                for k, note in enumerate(notes_i):
                    cand_positions = _ledger_positions(note.encoded_pos)
                    for h_idx, h in enumerate(bar_hits):
                        if h.staff_n != note.staff_n:
                            continue
                        dx = abs(h.x - cx)
                        if dx > horiz_px:
                            continue
                        if not any(abs(h.pos - p_try) <= DP_MAX_VERT_STEPS for p_try in cand_positions):
                            continue
                        sc_same = h.scores_by_type.get(note.head_type, 0.0)
                        sc_other = h.score * (1.0 if h.head_type == note.head_type else WRONG_HEAD_WEIGHT)
                        sc = max(sc_same, sc_other)
                        if sc > 0.0:
                            # When DP reuses a column, an unverified opening
                            # tie should lose an otherwise equal claim well
                            # beyond the opening to an ordinary later onset.
                            opening_right = (
                                (music_x0 + 6.5 * REFERENCE_STAFF_SPACE_PX * scale_up)
                                if system_initial
                                else (x0 + 4.5 * REFERENCE_STAFF_SPACE_PX * scale_up)
                            )
                            late_opening_tie = (
                                sys_geom.erase_run_limit > MAX_STAFF_RUN_PX
                                and note.is_cross_bar_punctus_candidate
                                and h.x > opening_right
                            )
                            bar_candidates.append((sc - 0.010 * dx / scale_up, sc, not late_opening_tie,
                                                   idx_o, k, h_idx, h))

            bar_candidates.sort(key=lambda t: t[:3], reverse=True)
            cleaned_cells: list[dict[int, tuple[float, DetectedHead | None]]] = [{} for _ in range(len(ordered_onsets))]
            # hit_claims[h_idx] -> list of (idx_o, staff_n, layer_n, encoded_pos)
            global_hit_claims: dict[int, list[tuple[int, int, str, float]]] = {}
            claimed_by_onset_staff: dict[tuple[int, int], list[tuple[float, float, str, float]]] = {}
            all_claimed_by_staff: dict[int, list[tuple[int, float, float]]] = {}

            for _, sc, _, idx_o, k, h_idx, h in bar_candidates:
                if k in cleaned_cells[idx_o]:
                    continue
                note_k = ordered_onsets[idx_o][1][k]
                claims = global_hit_claims.get(h_idx)
                if claims:
                    # Allow sharing ONLY for genuine cross-layer exact unisons in the SAME onset
                    if any(
                        (cl_o != idx_o)
                        or (cl_layer == note_k.layer_n)
                        or (cl_staff != note_k.staff_n)
                        or (abs(cl_pos - note_k.encoded_pos) > 1e-6)
                        for cl_o, cl_staff, cl_layer, cl_pos in claims
                    ):
                        continue
                cleaned_cells[idx_o][k] = (sc, h)
                global_hit_claims.setdefault(h_idx, []).append((idx_o, note_k.staff_n, note_k.layer_n, note_k.encoded_pos))
                claimed_by_onset_staff.setdefault((idx_o, note_k.staff_n), []).append(
                    (h.x, h.y, note_k.layer_n, note_k.encoded_pos)
                )
                all_claimed_by_staff.setdefault(note_k.staff_n, []).append((idx_o, h.x, h.y))

            # Build monotonic interpolated x fallback for any onset with no matched hit
            n_on = len(ordered_onsets)
            anchor_idx: list[int] = []
            anchor_x: list[float] = []
            for idx_o, ((cx, _), cell_m) in enumerate(zip(aligned, cleaned_cells)):
                if cx is not None and cell_m:
                    anchor_idx.append(idx_o)
                    anchor_x.append(cx)

            est_xs: list[float] = []
            for idx_o, (cx, _) in enumerate(aligned):
                if cx is not None:
                    est_xs.append(_clamp_x(cx, music_x0, x1))
                elif anchor_idx:
                    est_xs.append(_clamp_x(float(np.interp(idx_o, anchor_idx, anchor_x)), music_x0, x1))
                else:
                    est_xs.append(_clamp_x(
                        music_x0 + (x1 - music_x0) * (idx_o + 0.5) / max(1.0, float(n_on)),
                        music_x0, x1,
                    ))

            for idx_o, ((_, notes_i), (cx, _), cell_m) in enumerate(zip(ordered_onsets, aligned, cleaned_cells)):
                est_x = est_xs[idx_o]
                probe_dx = round(16 * scale_up)
                if cx is None:
                    probe_dx = max(probe_dx, int((x1 - x0) / max(2, 2 * n_on)))
                probe_dx = min(round(horiz_px), probe_dx)

                for k, note in enumerate(notes_i):
                    st = sys_geom.staff_by_n(note.staff_n)
                    if st is None:
                        continue
                    match_sc, match_hit = cell_m.get(k, (0.0, None))
                    matched_x = match_hit.x if match_hit is not None else None
                    matched_ht = match_hit.head_type if match_hit is not None else None
                    final_sc = match_sc

                    # Step 7: if unmatched (or low score), probe raw score map at encoded pos (±3 px),
                    # excluding peaks already claimed by other onsets or non-unison siblings in this onset.
                    if match_hit is None or final_sc < threshold:
                        excluded: list[tuple[float, float]] = [
                            (hx, hy)
                            for o_idx, hx, hy in all_claimed_by_staff.get(note.staff_n, ())
                            if o_idx != idx_o
                        ]
                        for hx, hy, cl_layer, cl_pos in claimed_by_onset_staff.get((idx_o, note.staff_n), ()):
                            if match_hit is not None and (hx, hy) == (match_hit.x, match_hit.y):
                                continue
                            # Exclude same-layer siblings and distinct-pitch siblings (only allow cross-layer exact unisons)
                            if (cl_layer == note.layer_n) or (abs(cl_pos - note.encoded_pos) > 1e-6):
                                excluded.append((hx, hy))
                        p_sc, p_x, p_ht = _probe_raw_score(
                            sys_geom,
                            st,
                            note.encoded_pos,
                            note.head_type,
                            est_x,
                            dx_px=probe_dx,
                            excluded_xy=excluded or None,
                            x_min=music_x0,
                            x_max=x1,
                        )
                        if p_sc > final_sc:
                            final_sc = p_sc
                            matched_x = p_x
                            matched_ht = p_ht

                    if final_sc < threshold and match_hit is not None:
                        larger_score = _score_larger_matched_head(sys_geom, st, note, match_hit)
                        if larger_score > final_sc:
                            final_sc = larger_score
                            matched_x = match_hit.x
                            matched_ht = match_hit.head_type

                    best_pos, best_pos_sc = _best_printed_pos_near_x(
                        sys_geom, st, bar_hits, note.head_type, est_x, note.encoded_pos, horiz_px=horiz_px,
                    )
                    note_scores.append(
                        NoteScore(
                            note_id=note.note_id,
                            measure_id=note.measure_id,
                            measure_n=note.measure_n,
                            staff_n=note.staff_n,
                            layer_n=note.layer_n,
                            onset_q=note.onset_q,
                            pname=note.pname,
                            oct=note.oct,
                            dur=note.dur,
                            head_type=note.head_type,
                            clef=note.clef,
                            encoded_pos=note.encoded_pos,
                            best_pos=best_pos,
                            best_pos_score=best_pos_sc,
                            score=final_sc,
                            matched_x=matched_x,
                            matched_head_type=matched_ht,
                            flagged=final_sc < threshold,
                            is_breve_like=False,
                            estimated_x=_clamp_x(est_x, music_x0, x1),
                        )
                    )

        # 2. Breves and longas (Appendix B step 9)
        if breve_like:
            breve_cache_by_staff: dict[int, list[BreveCandidate]] = {}
            for note in breve_like:
                st = sys_geom.staff_by_n(note.staff_n)
                if st is None:
                    continue
                if note.staff_n not in breve_cache_by_staff:
                    breve_cache_by_staff[note.staff_n] = _detect_breves_in_bar(sys_geom, st, music_x0, x1)
                note_scores.append(
                    _score_breve_note(
                        note,
                        sys_geom,
                        st,
                        music_x0,
                        x1,
                        breve_cache_by_staff[note.staff_n],
                        breve_threshold=breve_threshold,
                    )
                )

        if not note_scores:
            continue
        ord_scores = [ns.score for ns in note_scores if not ns.is_breve_like]
        brv_scores = [ns.score for ns in note_scores if ns.is_breve_like]
        ord_flagged = any(ns.flagged for ns in note_scores if not ns.is_breve_like)
        brv_flagged = any(ns.flagged for ns in note_scores if ns.is_breve_like)
        flagged_cnt = sum(1 for ns in note_scores if ns.flagged)
        ms = MeasureScore(
            measure_id=mid,
            measure_n=mn,
            system_index=sys_geom.system_index,
            notes=note_scores,
            min_score=min(ns.score for ns in note_scores),
            ordinary_min_score=min(ord_scores) if ord_scores else None,
            breve_min_score=min(brv_scores) if brv_scores else None,
            flagged=ord_flagged or brv_flagged,
            flagged_note_count=flagged_cnt,
            ordinary_flagged=ord_flagged,
            breve_flagged=brv_flagged,
        )
        measure_scores.append(ms)
        by_mid[mid] = ms

    return PageScoreResult(
        scan_path=page.scan_path,
        threshold=threshold,
        breve_threshold=breve_threshold,
        measures=measure_scores,
        by_measure_id=by_mid,
    )


# ---------------------------------------------------------------------------
# Pitch-edit gate: judge_edit(before, after, page)
# ---------------------------------------------------------------------------

@dataclass
class EditJudgment:
    decision: str  # "accept" | "hold"
    reason: str
    changed_measure_ids: list[str]
    details: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "changed_measure_ids": self.changed_measure_ids,
            "details": self.details,
        }


def _bar_pitch_multiset(notes: list[EncodedNote]) -> list[tuple[int, float, str, int, str]]:
    return sorted((n.staff_n, round(n.onset_q, 4), n.pname, n.oct, n.dur) for n in notes)


def judge_edit(
    before: Path | str | ET.Element,
    after: Path | str | ET.Element,
    page: PageGeometry,
    *,
    measure_ids: set[str] | list[str] | None = None,
    threshold: float = DEFAULT_THRESHOLD,
    breve_threshold: float = DEFAULT_BREVE_THRESHOLD,
    min_improvement: float = 0.03,
) -> EditJudgment:
    """Decide whether a proposed MEI edit improves physical notehead fit on ``page``.

    Returns ``decision='accept'`` only if:
    - no pitch/note changes occurred (``reason='no_pitch_change'``), OR
    - for every pitch-modified measure, the edited notes fit the scan strictly
      better after the edit AND no note in that measure is left without a
      printed notehead (``score < threshold`` for ordinary notes or
      ``< breve_threshold`` for breves/longas).

    Otherwise returns ``decision='hold'`` with per-measure optical diagnostics.
    """
    before_root = _load_mei_root(before)
    after_root = _load_mei_root(after)
    target_ids = set(measure_ids) if measure_ids is not None else None

    before_notes = _extract_measure_notes(before_root, target_measure_ids=target_ids)
    after_notes = _extract_measure_notes(after_root, target_measure_ids=target_ids)

    changed_mids: list[str] = []
    all_mids = list(dict.fromkeys([*before_notes.keys(), *after_notes.keys()]))
    for mid in all_mids:
        b_sig = _bar_pitch_multiset(before_notes.get(mid, []))
        a_sig = _bar_pitch_multiset(after_notes.get(mid, []))
        if b_sig != a_sig:
            changed_mids.append(mid)

    if not changed_mids:
        return EditJudgment(
            decision="accept",
            reason="no_pitch_change",
            changed_measure_ids=[],
            details=[],
        )

    before_scored = score_notes(before_root, page, measure_ids=changed_mids, threshold=threshold, breve_threshold=breve_threshold)
    after_scored = score_notes(after_root, page, measure_ids=changed_mids, threshold=threshold, breve_threshold=breve_threshold)

    details: list[dict[str, Any]] = []
    hold_reasons: list[str] = []

    for mid in changed_mids:
        bm = before_scored.by_measure_id.get(mid)
        am = after_scored.by_measure_id.get(mid)
        if bm is None or am is None:
            details.append({"measure_id": mid, "status": "unscored", "reason": "measure_not_in_page_geometry"})
            hold_reasons.append(f"{mid}: measure not mapped in page geometry")
            continue

        # Identify multiset differences (handling duplicate pitches/chords cleanly)
        from collections import Counter

        def _note_key(n: NoteScore) -> tuple[int, float, str, int, str]:
            return (n.staff_n, round(n.onset_q, 4), n.pname, n.oct, n.dur)

        b_counts = Counter(_note_key(n) for n in bm.notes)
        a_counts = Counter(_note_key(n) for n in am.notes)

        rem_need = b_counts - a_counts
        add_need = a_counts - b_counts
        removed_notes: list[NoteScore] = []
        for n in bm.notes:
            k = _note_key(n)
            if rem_need[k] > 0:
                removed_notes.append(n)
                rem_need[k] -= 1
        added_notes: list[NoteScore] = []
        for n in am.notes:
            k = _note_key(n)
            if add_need[k] > 0:
                added_notes.append(n)
                add_need[k] -= 1

        b_mean = float(np.mean([n.score for n in bm.notes])) if bm.notes else 0.0
        a_mean = float(np.mean([n.score for n in am.notes])) if am.notes else 0.0
        b_chg_mean = float(np.mean([n.score for n in removed_notes])) if removed_notes else b_mean
        a_chg_mean = float(np.mean([n.score for n in added_notes])) if added_notes else a_mean

        unsupported_after = [n for n in am.notes if n.flagged]
        unsupported_changed = [n for n in added_notes if n.flagged]

        # Accept condition:
        # 1. No note in the edited bar is left without a printed head (am.flagged is False)
        # 2. For pure note additions (no removed notes): every added note is supported and bar fit does not degrade.
        # 3. For pure note deletions (no added notes): deleted notes were unsupported and bar fit improves.
        # 4. For pitch/note substitutions: changed notes strictly improve scan fit and overall bar fit does not degrade.
        if not removed_notes and added_notes:
            improves = (len(unsupported_changed) == 0) and (a_mean >= b_mean - 0.005)
        elif removed_notes and not added_notes:
            removed_unsupported = any(n.flagged for n in removed_notes)
            improves = removed_unsupported and (a_mean >= b_mean + min_improvement)
        else:
            improves = (a_chg_mean >= b_chg_mean + min_improvement) and (a_mean >= b_mean - 0.005)
        bar_ok = (len(unsupported_after) == 0) and (len(unsupported_changed) == 0) and improves

        bar_reasons: list[str] = []
        if not improves:
            bar_reasons.append(
                f"m.{am.measure_n} ({mid}): edited notes do not improve scan fit "
                f"(changed {b_chg_mean:.3f} -> {a_chg_mean:.3f}, bar {b_mean:.3f} -> {a_mean:.3f})"
            )
        if unsupported_after:
            worst = min(unsupported_after, key=lambda n: n.score)
            bar_reasons.append(
                f"m.{am.measure_n} ({mid}): {len(unsupported_after)} note(s) unsupported after edit "
                f"(worst {worst.pname}{worst.oct} st.{worst.staff_n} score={worst.score:.3f})"
            )

        rec = {
            "measure_id": mid,
            "measure_n": am.measure_n,
            "system": am.system_index,
            "before_mean": round(b_mean, 3),
            "after_mean": round(a_mean, 3),
            "before_min": round(bm.min_score, 3),
            "after_min": round(am.min_score, 3),
            "before_changed_mean": round(b_chg_mean, 3),
            "after_changed_mean": round(a_chg_mean, 3),
            "improves": improves,
            "unsupported_after_count": len(unsupported_after),
            "unsupported_after": [n.to_dict() for n in unsupported_after],
            "removed_notes": [n.to_dict() for n in removed_notes],
            "added_notes": [n.to_dict() for n in added_notes],
            "status": "accept" if bar_ok else "hold",
            "reason": "; ".join(bar_reasons) if bar_reasons else "improved_and_supported",
        }
        details.append(rec)
        if not bar_ok:
            hold_reasons.extend(bar_reasons)

    if hold_reasons:
        return EditJudgment(
            decision="hold",
            reason="; ".join(hold_reasons),
            changed_measure_ids=changed_mids,
            details=details,
        )
    return EditJudgment(
        decision="accept",
        reason="improved_and_supported",
        changed_measure_ids=changed_mids,
        details=details,
    )


# ---------------------------------------------------------------------------
# Template learning from clean corpus pages
# ---------------------------------------------------------------------------

def _center_and_symmetrize_template(tpl: np.ndarray) -> np.ndarray:
    """Center a learned notehead template on its ink centroid and enforce 180-deg symmetry.

    All three standard notehead shapes (filled, half, whole) are 180-degree
    rotationally symmetric around their musical pitch center, whereas stems,
    dots, and adjacent beams are asymmetric. Centering + symmetrizing locks
    the template's pitch reference to exact (0, 0) and suppresses stem bias.
    """
    h, w = tpl.shape
    cy_t, cx_t = (h - 1) / 2.0, (w - 1) / 2.0
    # Compute centroid of ink pixels above median threshold inside central oval region
    yy, xx = np.mgrid[0:h, 0:w]
    weight = np.maximum(0.0, tpl - 0.25)
    wsum = float(weight.sum())
    if wsum > 1e-6:
        cy = float(np.sum(yy * weight) / wsum)
        cx = float(np.sum(xx * weight) / wsum)
        dy = int(round(cy_t - cy))
        dx = int(round(cx_t - cx))
        if dy != 0 or dx != 0:
            shifted = np.zeros_like(tpl)
            sy0 = max(0, -dy)
            sy1 = min(h, h - dy)
            sx0 = max(0, -dx)
            sx1 = min(w, w - dx)
            shifted[sy0 + dy:sy1 + dy, sx0 + dx:sx1 + dx] = tpl[sy0:sy1, sx0:sx1]
            tpl = shifted
    return (0.5 * (tpl + tpl[::-1, ::-1])).astype(np.float32)


def learn_templates(
    samples: list[tuple[Path, Any, Path | ET.Element]],
    *,
    grey_threshold: int = DEFAULT_GREY_THRESHOLD,
    min_init_score: float = 0.45,
    max_patches_per_type: int = 1200,
    refinement_passes: int = 2,
    target_shapes: dict[str, tuple[int, int]] | None = None,
    bootstrap_templates: NoteheadTemplates | None = None,
) -> NoteheadTemplates:
    """Learn empirical ``(filled, half, whole)`` notehead templates from ``(scan, zones, mei)`` pages.

    Uses a synthetic bootstrap by default to locate isolated printed noteheads.
    Refinement averages pitch-anchored patches from the line-erased images and
    centers and symmetrizes the results. The measured staff spacing sets the
    default patch dimensions.
    """
    cur_tpl = bootstrap_templates or make_synthetic_templates()
    training_stems = list(dict.fromkeys(Path(scan_path).stem for scan_path, _, _ in samples))
    training_pages = []
    spacings: list[float] = []
    for scan_path, zones, mei in samples:
        root = _load_mei_root(mei)
        expected = _expected_mei_staves(root)
        training_pages.append((scan_path, zones, root, expected))
        page = load_page(
            scan_path, zones, templates=cur_tpl, grey_threshold=grey_threshold,
            expected_staves=expected, use_cache=False, detect_noteheads=False,
        )
        spacings.extend(st.median_spacing() for sg in page.systems for st in sg.staves)
    med_d = float(np.median(spacings)) if spacings else cur_tpl.staff_space_px
    if target_shapes is None:
        if med_d <= 21.0:
            target_shapes = {"filled": (19, 21), "half": (21, 23), "whole": (21, 29)}
        else:
            height = round(1.36 * med_d) | 1
            target_shapes = {
                ht: (height, round(factor * med_d) | 1)
                for ht, factor in (("filled", 1.36), ("half", 1.44), ("whole", 1.75))
            }
    counts: dict[str, int] = {}

    for pass_idx in range(max(1, int(refinement_passes))):
        patches: dict[str, list[tuple[str, np.ndarray]]] = {"filled": [], "half": [], "whole": []}
        min_sc = min_init_score if pass_idx == 0 else min_init_score + 0.08

        for scan_path, zones, root, expected in training_pages:
            page = load_page(
                scan_path, zones, templates=cur_tpl, grey_threshold=grey_threshold,
                expected_staves=expected, use_cache=False,
            )
            scored = score_notes(root, page, threshold=min_sc)

            for ms in scored.measures:
                sys_geom, _ = page.system_for_measure(ms.measure_id, ms.measure_n)
                if sys_geom is None:
                    continue
                H, W = sys_geom.erased_bw.shape
                anchor_dy, anchor_dx = round(2 * sys_geom.scale_up), round(4 * sys_geom.scale_up)
                by_onset_staff: dict[tuple[float, int], list[NoteScore]] = {}
                for ns in ms.notes:
                    by_onset_staff.setdefault((round(ns.onset_q, 4), ns.staff_n), []).append(ns)

                for ns in ms.notes:
                    if ns.head_type not in patches:
                        continue
                    if ns.score < min_sc or ns.matched_x is None or ns.matched_head_type == "punctus":
                        continue
                    if not (0.0 <= ns.encoded_pos <= 8.0):
                        continue
                    sibs = by_onset_staff[(round(ns.onset_q, 4), ns.staff_n)]
                    if any(o is not ns and abs(o.encoded_pos - ns.encoded_pos) <= 2.5 for o in sibs):
                        continue
                    st = sys_geom.staff_by_n(ns.staff_n)
                    if st is None:
                        continue
                    th, tw = target_shapes[ns.head_type]
                    hh, hw = th // 2, tw // 2
                    # Anchor vertically tightly to true encoded staff-line pitch (±2 px)
                    # and horizontally to local ZNCC peak (±4 px) so template stays pitch-centered!
                    ey = int(round(st.pos_to_y(ns.encoded_pos, ns.matched_x)))
                    ex = int(round(ns.matched_x))
                    smap = sys_geom.score_maps[ns.head_type]
                    sy0, sy1 = max(0, ey - anchor_dy), min(H, ey + anchor_dy + 1)
                    sx0, sx1 = max(0, ex - anchor_dx), min(W, ex + anchor_dx + 1)
                    sub = smap[sy0:sy1, sx0:sx1]
                    if sub.size == 0 or float(sub.max()) < min_sc:
                        continue
                    ly, lx = divmod(int(np.argmax(sub)), sub.shape[1])
                    cy, cx = sy0 + ly, sx0 + lx
                    py, px = cy - hh, cx - hw
                    if py < 0 or py + th > H or px < 0 or px + tw > W:
                        continue
                    patch = sys_geom.erased_bw[py:py + th, px:px + tw].astype(np.float32)
                    patches[ns.head_type].append((Path(scan_path).stem, patch))

        learned: dict[str, np.ndarray] = {}
        patch_counts_by_scan: dict[str, dict[str, int]] = defaultdict(dict)
        for htype in ("filled", "half", "whole"):
            candidates = patches[htype]
            counts[htype] = min(len(candidates), max(0, max_patches_per_type))
            if counts[htype] >= 10:
                # Sample the entire cohort when the patch cap binds.
                selected = np.linspace(0, len(candidates) - 1, num=counts[htype], dtype=int)
                stack = np.stack([candidates[i][1] for i in selected], axis=0)
                mean1 = stack.mean(axis=0)
                m1_z = mean1 - mean1.mean()
                m1_n = float(np.sqrt(np.sum(m1_z * m1_z))) + 1e-9
                corrs = []
                for p in stack:
                    pz = p - p.mean()
                    pn = float(np.sqrt(np.sum(pz * pz))) + 1e-9
                    corrs.append(float(np.sum(pz * m1_z) / (pn * m1_n)))
                cutoff = float(np.percentile(corrs, 25))
                keep = np.asarray(corrs) >= cutoff
                learned[htype] = _center_and_symmetrize_template(stack[keep].mean(axis=0).astype(np.float32))
                for i in selected[keep]:
                    by_type = patch_counts_by_scan[candidates[i][0]]
                    by_type[htype] = by_type.get(htype, 0) + 1
            else:
                learned[htype] = getattr(cur_tpl, htype)

        cur_tpl = NoteheadTemplates(
            filled=learned["filled"],
            half=learned["half"],
            whole=learned["whole"],
            staff_space_px=med_d,
            ref_scores=dict(DEFAULT_REF_SCORES),
            metadata={
                "source": "learned",
                "pages": len(training_stems),
                "training_stems": training_stems,
                "refinement_passes": pass_idx + 1,
                "patch_counts": dict(counts),
                "patch_counts_by_scan": dict(patch_counts_by_scan),
            },
        )

    # Calibrate empirical per-head-type ref_scores (median raw Gaussian ZNCC of clean heads)
    # on a subset of the training pages so scores are volume-normalized onto [0, 1].
    raw_by_type: dict[str, list[float]] = {"filled": [], "half": [], "whole": []}
    for scan_path, zones, root, expected in training_pages[:12]:
        page = load_page(
            scan_path, zones, templates=cur_tpl, grey_threshold=grey_threshold,
            expected_staves=expected, use_cache=False,
        )
        for sg in page.systems:
            if not sg.staves:
                continue
            # Compute unnormalized Gaussian ZNCC maps for calibration
            unnorm_maps, _ = _detect_noteheads_in_system(sg.erased_bw, sg.staves, cur_tpl, normalize_by_ref=False)
            res = score_notes(root, page, threshold=0.55)
            anchor_dy, anchor_dx = round(2 * sg.scale_up), round(3 * sg.scale_up)
            for ms in res.measures:
                if ms.system_index != sg.system_index:
                    continue
                for ns in ms.notes:
                    if (ns.head_type not in raw_by_type or ns.matched_x is None
                            or ns.score < 0.70 or ns.matched_head_type == "punctus"):
                        continue
                    if not (0.0 <= ns.encoded_pos <= 8.0):
                        continue
                    st = sg.staff_by_n(ns.staff_n)
                    if st is None:
                        continue
                    ey = int(round(st.pos_to_y(ns.encoded_pos, ns.matched_x)))
                    ex = int(round(ns.matched_x))
                    H, W = sg.bw.shape
                    sub = unnorm_maps[ns.head_type][
                        max(0, ey - anchor_dy):min(H, ey + anchor_dy + 1),
                        max(0, ex - anchor_dx):min(W, ex + anchor_dx + 1),
                    ]
                    if sub.size:
                        raw_by_type[ns.head_type].append(float(sub.max()))
            break  # 1 system per calibration page keeps runtime crisp

    cal_refs = dict(DEFAULT_REF_SCORES)
    for ht in ("filled", "half", "whole"):
        if len(raw_by_type[ht]) >= 15:
            cal_refs[ht] = float(np.clip(np.median(raw_by_type[ht]), 0.55, 0.98))

    return NoteheadTemplates(
        filled=cur_tpl.filled,
        half=cur_tpl.half,
        whole=cur_tpl.whole,
        staff_space_px=cur_tpl.staff_space_px,
        ref_scores=cal_refs,
        metadata={
            **cur_tpl.metadata,
            "ref_scores": {k: round(v, 4) for k, v in cal_refs.items()},
        },
    )


# ---------------------------------------------------------------------------
# Staff ruler crop rendering helper (for human verification & Workbench)
# ---------------------------------------------------------------------------

def _iter_ruler_clef_plans(
    root: ET.Element,
) -> Iterator[tuple[str, dict[int, tuple[str, int]], list[int], dict[str, str]]]:
    """Track entering and exiting clefs once per measure, including sibling layers."""
    clef_nodes = {el.get(XML_ID): el for el in root.iter(f"{MEI}clef") if el.get(XML_ID)}
    resolved: dict[str, tuple[str, int, int] | None] = {}

    def resolve(el: ET.Element) -> tuple[str, int, int] | None:
        seen = set()
        while True:
            clef = _parse_clef_attrs(el)
            ref = (el.get("sameas") or "").removeprefix("#")
            if clef is not None or ref not in clef_nodes or ref in seen:
                break
            if ref in resolved:
                clef = resolved[ref]
                break
            seen.add(ref)
            el = clef_nodes[ref]
        resolved.update(dict.fromkeys(seen, clef))
        return clef

    active: dict[int, tuple[str, int]] = {}

    def apply_scoredef(scoredef: ET.Element) -> None:
        for staffdef in scoredef.iter(f"{MEI}staffDef"):
            n = staffdef.get("n", "")
            if not n.isdigit():
                continue
            node = staffdef.find(f"{MEI}clef")
            clef = (resolve(node) if node is not None else None) or _parse_clef_attrs(staffdef, prefix="clef.")
            if clef is not None:
                active[int(n)] = clef[:2]

    def visit(parent: ET.Element) -> Iterator[ET.Element]:
        for child in parent:
            if child.tag == f"{MEI}scoreDef":
                apply_scoredef(child)
            elif child.tag in (f"{MEI}section", f"{MEI}ending"):
                yield from visit(child)
            elif child.tag == f"{MEI}measure":
                yield child

    score = root if root.tag == f"{MEI}score" else root.find(f".//{MEI}score")
    parent = score if score is not None else root
    for measure in visit(parent):
        entering = {str(n): f"{shape}{line}" for n, (shape, line) in active.items()}
        labels = dict(active)
        mixed = []
        notes: dict[int, list[Fraction]] = defaultdict(list)
        changes: dict[int, list[tuple[Fraction, tuple[str, int], ET.Element]]] = defaultdict(list)
        staffs = set()

        def walk_layer(container: ET.Element, staff: int, t: Fraction, ratio: Fraction) -> Fraction:
            for event in container:
                if not isinstance(event.tag, str):
                    continue
                tag = _local(event.tag)
                if tag == "clef":
                    clef = resolve(event)
                    if clef is not None:
                        changes[staff].append((t, clef[:2], event))
                elif tag == "tuplet":
                    raw_num = str(event.get("num") or "").strip()
                    raw_numbase = str(event.get("numbase") or "").strip()
                    num = int(raw_num) if raw_num.isdigit() and int(raw_num) > 0 else 3
                    numbase = int(raw_numbase) if raw_numbase.isdigit() and int(raw_numbase) > 0 else 2
                    t = walk_layer(event, staff, t, ratio * Fraction(numbase, num))
                elif tag in {"beam", "bTrem", "fTrem", "ligature"}:
                    t = walk_layer(event, staff, t, ratio)
                elif tag in {"note", "chord", "rest", "space", "mRest", "mSpace"}:
                    if tag in {"note", "chord"}:
                        sounding = event.findall(f"{MEI}note") if tag == "chord" else []
                        for note in sounding or [event]:
                            visual_staff = note.get("staff") or event.get("staff") or str(staff)
                            notes[int(visual_staff) if visual_staff.isdigit() else staff].append(t)
                    dt = _event_duration_quarters(event, ratio)
                    if not dt and tag == "chord":
                        first_note = event.find(f"{MEI}note")
                        if first_note is not None:
                            dt = _event_duration_quarters(first_note, ratio)
                    if event.get("grace") is None:
                        t += dt or ratio
            return t

        for staff in measure.findall(f"{MEI}staff"):
            n = staff.get("n", "")
            if not n.isdigit():
                continue
            staff_n = int(n)
            staffs.add(staff_n)
            layers = staff.findall(f"{MEI}layer")
            for layer in layers or [staff]:
                walk_layer(layer, staff_n, Fraction(), Fraction(1))

        for n in sorted(staffs | notes.keys()):
            labels.setdefault(n, ("G", 2) if n == 1 else ("F", 4))
            local_clefs = {node.get(XML_ID) for _, _, node in changes[n] if node.get(XML_ID)}
            events = [(t, clef) for t, clef, node in changes[n]
                      if (node.get("sameas") or "").removeprefix("#") not in local_clefs]
            if not events:
                continue
            # Keep document order for simultaneous clefs and carry the last clef
            # forward even when it follows the last sounding event in this bar.
            active[n] = max(reversed(events), key=lambda event: event[0])[1]
            if notes[n]:
                first, last = min(notes[n]), max(notes[n])
                if any(first < t <= last for t, _ in events):
                    mixed.append(n)
                leading = [event for event in events if event[0] <= first]
                if leading:
                    labels[n] = max(reversed(leading), key=lambda event: event[0])[1]
        yield measure.get(XML_ID, ""), labels, mixed, entering


def plan_page_ruler_clefs(mei: Path | str | ET.Element) -> dict[str, tuple[dict[int, tuple[str, int]], list[int]]]:
    """Return display clefs and pitchless staff numbers by measure ID."""
    return {mid: (labels, mixed) for mid, labels, mixed, _ in _iter_ruler_clef_plans(_load_mei_root(mei)) if mid}


def plan_measure_ruler_clefs(
    mei: Path | str | ET.Element, measure_id: str,
) -> tuple[dict[int, tuple[str, int]], list[int], dict[str, str]]:
    """Return display clefs, mixed staves, and entering clef tokens for one bar."""
    for mid, labels, mixed, entering in _iter_ruler_clef_plans(_load_mei_root(mei)):
        if mid == measure_id:
            return labels, mixed, entering
    raise ValueError(f"Measure {measure_id!r} not found in MEI")


def render_staff_ruler_overlay(
    scan: Path | str | Image.Image,
    page: PageGeometry,
    measure_id: str,
    *,
    clefs_by_staff: dict[int, tuple[str, int]] | None = None,
    measure_score: MeasureScore | None = None,
    pitchless_staves: Collection[int] | None = None,
    neutral: bool = False,
    label_mode: str | None = None,
    scale: float = 2.0,
    pad_x: int = 36,
    pad_y: int = 56,
) -> Image.Image:
    """Render a zoomed measure crop with measured warped staff-line ruler and optional labels.

    ``label_mode`` selects ``"pitch"`` (clef-derived pitch names), ``"line_number"``
    (clef-blind ``L5``..``L1`` tags on both margins with alternating blue/teal lines),
    or ``"none"`` (blue lines only). Defaults to ``"none"`` when ``neutral=True`` else
    ``"pitch"``.
    """
    from PIL import ImageDraw, ImageFont

    resolved_mode = label_mode if label_mode is not None else ("none" if neutral else "pitch")
    if resolved_mode not in ("pitch", "line_number", "none"):
        raise ValueError(f"Unsupported staff-ruler label_mode: {resolved_mode!r}")

    sys_geom, zone = page.system_for_measure(measure_id)
    if sys_geom is None or zone is None:
        raise ValueError(f"Measure {measure_id!r} not found in PageGeometry")

    if isinstance(scan, Image.Image):
        im = scan if scan.mode == "RGB" else scan.convert("RGB")
    else:
        with Image.open(scan) as src:
            im = src.convert("RGB")

    iw, ih = im.size
    ulx = max(0, int(zone["ulx"]) - pad_x)
    lrx = min(iw, int(zone["lrx"]) + pad_x)
    uly = max(0, int(zone["uly"]) - pad_y)
    lry = min(ih, int(zone["lry"]) + pad_y)
    crop = im.crop((ulx, uly, lrx, lry))
    if scale != 1.0:
        crop = crop.resize((int(round(crop.width * scale)), int(round(crop.height * scale))), Image.Resampling.BICUBIC)

    draw = ImageDraw.Draw(crop, "RGBA")
    # Draw the five measured staff lines, with optional pitch or clef-blind L1..L5 labels.
    xm_rel = 0.5 * ((zone["ulx"] - sys_geom.crop_ulx) + (zone["lrx"] - sys_geom.crop_ulx))
    for st in sys_geom.staves:
        for k in range(5):
            pts = []
            for x_abs in (*range(ulx, lrx - 1, 16), lrx - 1):
                xr = int(np.clip(x_abs - sys_geom.crop_ulx, 0, sys_geom.bw.shape[1] - 1))
                y_abs = sys_geom.crop_uly + float(st.y_top[xr] + k * st.spacing[xr])
                pts.append(((x_abs - ulx) * scale, (y_abs - uly) * scale))
            if len(pts) >= 2:
                if resolved_mode == "line_number":
                    line_color = (37, 99, 235, 135) if (k % 2 == 0) else (13, 148, 136, 135)
                else:
                    line_color = (37, 99, 235, 110)
                draw.line(pts, fill=line_color, width=max(1, int(round(scale * 0.75))))

        if resolved_mode == "line_number":
            first_x = max(0, min(len(st.spacing) - 1, ulx - sys_geom.crop_ulx))
            last_x = max(first_x + 1, min(len(st.spacing), lrx - sys_geom.crop_ulx))
            spacing_px = float(np.median(st.spacing[first_x:last_x])) * scale
            font_size = max(12, min(28, int(round(spacing_px * 0.58))))
            try:
                font = ImageFont.load_default(size=font_size)
            except TypeError:
                font = ImageFont.load_default()
            x_left_rel = max(0, min(len(st.y_top) - 1, ulx - sys_geom.crop_ulx))
            x_right_rel = max(0, min(len(st.y_top) - 1, lrx - 1 - sys_geom.crop_ulx))
            for k in range(5):
                lnum = 5 - k
                lbl = f"L{lnum}"
                text_color = (37, 99, 235, 230) if (k % 2 == 0) else (13, 148, 136, 230)
                left, top, right, bottom = draw.textbbox((0, 0), lbl, font=font)
                tw = right - left
                for side_x, x_rel in ((5 - left, x_left_rel), (crop.width - tw - 5 - left, x_right_rel)):
                    y_lbl = (sys_geom.crop_uly + float(st.y_top[x_rel] + k * st.spacing[x_rel]) - uly) * scale
                    y = round(y_lbl - (top + bottom) / 2)
                    draw.rounded_rectangle(
                        (side_x + left - 3, y + top - 2, side_x + right + 3, y + bottom + 2),
                        radius=4, fill=(255, 255, 255, 230),
                    )
                    draw.text((side_x, y), lbl, font=font, fill=text_color)
        elif resolved_mode == "pitch" and st.staff_n not in (pitchless_staves or ()):
            clef_shape, clef_line = (clefs_by_staff or {}).get(st.staff_n, ("G", 2) if st.staff_n == 1 else ("F", 4))
            first_x = max(0, min(len(st.spacing) - 1, ulx - sys_geom.crop_ulx))
            last_x = max(first_x + 1, min(len(st.spacing), lrx - sys_geom.crop_ulx))
            spacing_px = float(np.median(st.spacing[first_x:last_x])) * scale
            font_size = max(12, min(28, int(round(spacing_px * 0.62))))
            try:
                font = ImageFont.load_default(size=font_size)
            except TypeError:
                font = ImageFont.load_default()
            for k in range(5):
                pos = 8 - 2 * k
                lbl = staff_pos_to_pitch_label(pos, clef_shape, clef_line)
                y_lbl = (sys_geom.crop_uly + st.pos_to_y(float(pos), xm_rel) - uly) * scale
                left, top, right, bottom = draw.textbbox((0, 0), lbl, font=font)
                x = 5 - left
                y = round(y_lbl - (top + bottom) / 2)
                draw.rounded_rectangle(
                    (x + left - 3, y + top - 2, x + right + 3, y + bottom + 2),
                    radius=4, fill=(255, 255, 255, 225),
                )
                draw.text((x, y), lbl, font=font, fill=(37, 99, 235, 220))

        # Highlight flagged notes if MeasureScore provided
        if measure_score is not None:
            for ns in measure_score.notes:
                if ns.staff_n != st.staff_n or not ns.flagged:
                    continue
                if ns.matched_x is not None:
                    x_rel = ns.matched_x
                elif ns.estimated_x is not None:
                    x_rel = ns.estimated_x
                else:
                    x_rel = xm_rel
                x_px = (sys_geom.crop_ulx + x_rel - ulx) * scale
                y_enc = (sys_geom.crop_uly + st.pos_to_y(ns.encoded_pos, x_rel) - uly) * scale
                r = max(5, int(round(7 * scale)))
                draw.ellipse((x_px - r, y_enc - r, x_px + r, y_enc + r), outline=(220, 38, 38, 230), width=max(2, int(round(scale))))
                if ns.best_pos is not None:
                    y_best = (sys_geom.crop_uly + st.pos_to_y(ns.best_pos, x_rel) - uly) * scale
                    draw.ellipse((x_px - r, y_best - r, x_px + r, y_best + r), outline=(22, 163, 74, 230), width=max(2, int(round(scale))))

    return crop


def render_page_staff_ruler_crops(
    img_path: Path,
    mei_path: Path,
    zone_systems: list[list[dict[str, Any]]],
    out_dir: Path,
    *,
    prefix: str = "ruler",
    scale: float = 2.0,
    pad_x: int = 36,
    pad_y: int = 56,
    neutral: bool = False,
    label_mode: str | None = None,
    line_ruler_out_dir: Path | None = None,
    line_ruler_prefix: str = "line_ruler",
) -> dict[str, Any]:
    """Render Stage 0 ruler crops, skipping bars without usable scan geometry."""
    zones = {z["measure_id"]: z for system in zone_systems for z in system if z.get("measure_id")}
    pngs: dict[str, str] = {}
    line_pngs: dict[str, str] = {}
    mixed: dict[str, list[int]] = {}
    errors: dict[str, str] = {}
    result = {
        "measure_pngs": pngs, "mixed_clef_measures": mixed,
        "scale": scale, "pad_x": pad_x, "pad_y": pad_y, "neutral": neutral,
        "source": "stage0_mei",
        "expected_staves": None, "staff_count_mismatches": [],
    }
    if line_ruler_out_dir is not None:
        result["line_ruler_measure_pngs"] = line_pngs
    try:
        plans = plan_page_ruler_clefs(mei_path)
        mixed.update({mid: plans[mid][1] for mid in zones if mid in plans and plans[mid][1]})
        with Image.open(img_path) as source:
            scan = source.convert("RGB")
        expected = {len(clefs) for clefs, _ in plans.values()} - {0}
        expected_staves = next(iter(expected)) if len(expected) == 1 else None
        result["expected_staves"] = expected_staves
        page = load_page(scan, zone_systems, detect_noteheads=False,
                         expected_staves=expected_staves)
        result["staves_per_system"] = [len(system.staves) for system in page.systems]
        mismatches = {
            id(system): f"System {index}: detected {len(system.staves)} staves, expected {expected_staves}"
            for index, system in enumerate(page.systems, start=1)
            if expected_staves is not None and len(system.staves) != expected_staves
        }
        result["staff_count_mismatches"] = list(mismatches.values())
        out_dir.mkdir(parents=True, exist_ok=True)
        if line_ruler_out_dir is not None:
            line_ruler_out_dir.mkdir(parents=True, exist_ok=True)
        for index, (mid, zone) in enumerate(zones.items(), start=1):
            system, _ = page.system_for_measure(mid)
            mismatch = mismatches.get(id(system))
            if mismatch and (label_mode == "line_number" or line_ruler_out_dir is not None):
                errors[mid] = mismatch
                if label_mode == "line_number":
                    continue
            if mid not in plans or system is None or not system.staves:
                continue
            x0, x1 = max(0, zone["ulx"] - system.crop_ulx), min(system.bw.shape[1], zone["lrx"] - system.crop_ulx)
            y0, y1 = max(0, zone["uly"] - system.crop_uly), min(system.bw.shape[0], zone["lry"] - system.crop_uly)
            if x1 <= x0 or y1 <= y0 or not system.bw[y0:y1, x0:x1].any():
                continue
            clefs, pitchless = plans[mid]
            try:
                crop = render_staff_ruler_overlay(
                    scan, page, mid, clefs_by_staff=clefs, pitchless_staves=pitchless,
                    scale=scale, pad_x=pad_x, pad_y=pad_y, neutral=neutral, label_mode=label_mode,
                )
                destination = out_dir / f"{prefix}_{index:03d}.png"
                crop.save(destination)
                pngs[mid] = str(destination.absolute())
                if line_ruler_out_dir is not None and not mismatch:
                    line_crop = render_staff_ruler_overlay(
                        scan, page, mid, scale=scale, pad_x=pad_x, pad_y=pad_y,
                        label_mode="line_number",
                    )
                    line_dest = line_ruler_out_dir / f"{line_ruler_prefix}_{index:03d}.png"
                    line_crop.save(line_dest)
                    line_pngs[mid] = str(line_dest.absolute())
            except Exception as exc:
                errors[mid] = str(exc)
    except Exception as exc:
        result["error"] = str(exc)
    if errors:
        result["measure_errors"] = errors
    return {**result, "rendered_count": len(pngs), "fallback_measure_ids": [mid for mid in zones if mid not in pngs]}


# ---------------------------------------------------------------------------
# Pipeline & Workbench integration helpers
# ---------------------------------------------------------------------------

def resolve_scan_for_mei(
    mei_root: ET.Element,
    *,
    surface_index: int = 1,
    explicit_scan: Path | None = None,
    corpus_root: Path | None = None,
    edition_config: EditionConfig | None = None,
) -> Path | None:
    """Resolve the local BSB scan JPEG for an MEI surface if available on disk."""
    if explicit_scan is not None and Path(explicit_scan).is_file():
        return Path(explicit_scan).resolve()
    surfaces = mei_root.findall(f".//{MEI}facsimile/{MEI}surface")
    if not surfaces or surface_index < 1 or surface_index > len(surfaces):
        return None
    surf = surfaces[surface_index - 1]
    g = surf.find(f"{MEI}graphic")
    target = g.get("target", "") if g is not None else ""
    repo_root = corpus_root or Path(__file__).resolve().parents[2]
    cfg = edition_config or load_edition_config(repo_root)
    number = cfg.parse_page_number(target)
    if number is None:
        number = cfg.parse_page_number(surf.get(XML_ID, ""))
    if number is None:
        number = cfg.parse_page_number(surf.get("corresp", ""))
    if number is None:
        return None
    cand = cfg.img_path(repo_root, cfg.page_stem(number))
    return cand if cand.is_file() else None


def load_page_for_mei(
    mei: Path | str | ET.Element,
    *,
    scan_path: Path | None = None,
    zones: Any = None,
    surface_index: int = 1,
    corpus_root: Path | None = None,
    templates: NoteheadTemplates | None = None,
    expected_staves: int | None = None,
    use_cache: bool = True,
) -> PageGeometry | None:
    """Load ``PageGeometry`` for one page/surface of an MEI file, or return ``None`` if scan is unavailable."""
    root = _load_mei_root(mei)
    mei_path = Path(mei) if isinstance(mei, Path) or isinstance(mei, str) and not mei.lstrip().startswith("<") else None
    lookup_root = corpus_root if corpus_root is not None else edition_root_for(mei_path) if mei_path else None
    scan = resolve_scan_for_mei(root, surface_index=surface_index, explicit_scan=scan_path, corpus_root=lookup_root)
    if scan is None:
        return None
    if zones is not None:
        zone_systems = _normalize_zone_systems(zones)
    else:
        with Image.open(scan) as im:
            im_size = im.size
        zone_systems = extract_zone_systems_from_mei(root, surface_index=surface_index, image_size=im_size)
    if not zone_systems:
        return None
    if templates is None:
        input_scan = Path(scan_path) if scan_path is not None and Path(scan_path).is_file() else None
        if input_scan is None and corpus_root is None and mei_path is None:
            input_scan = scan
        templates = _templates_for_paths(input_scan, corpus_root, mei_path)
    if expected_staves is None:
        expected_staves = _expected_mei_staves(root)
    return load_page(scan, zone_systems, templates=templates, expected_staves=expected_staves, use_cache=use_cache)


def append_position_holds(
    holds_path: Path,
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Atomically append/upsert held pitch-edit records into ``stage3/position_holds.json``."""
    holds_path = Path(holds_path)
    holds_path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if holds_path.is_file():
        try:
            raw = json.loads(holds_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("holds"), list):
                existing = list(raw["holds"])
            elif isinstance(raw, list):
                existing = list(raw)
        except Exception:
            existing = []

    by_key: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
    for rec in existing:
        k = (str(rec.get("source") or ""), str(rec.get("mei_in") or ""), str(rec.get("measure_id") or ""))
        by_key[k] = rec
    for rec in entries:
        k = (str(rec.get("source") or ""), str(rec.get("mei_in") or ""), str(rec.get("measure_id") or ""))
        by_key[k] = rec

    payload = {
        "schema_version": 1,
        "hold_count": len(by_key),
        "holds": list(by_key.values()),
    }
    tmp = holds_path.with_name(f".{holds_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, holds_path)
    return payload


_VALID_DECISION_STATUSES = frozenset({
    "keep",
    "corrected",
    "verified_print",
    "editorial_exception",
    "dismissed_false_alarm",
})


def _load_position_decisions(decisions_path: Path | None) -> dict[tuple[str, str], dict[str, Any]]:
    """Load recorded human/editorial resolutions for position flags and holds."""
    if decisions_path is None or not Path(decisions_path).is_file():
        return {}
    raw = json.loads(Path(decisions_path).read_text(encoding="utf-8"))
    items = raw.get("decisions", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("decision") or item.get("status") or "").strip().lower()
        mid = str(item.get("measure_id") or "").strip()
        if not mid or status not in _VALID_DECISION_STATUSES:
            continue
        unit = str(item.get("unit_id") or item.get("stem") or "*").strip() or "*"
        out[(unit, mid)] = item
    return out


def check_unresolved_position_flags(
    *,
    stage2_dir: Path | None = None,
    stage3_dir: Path | None = None,
    decisions_path: Path | None = None,
    unit_stems: set[str] | list[str] | None = None,
) -> dict[str, Any]:
    """Check Stage 2 position flags and Stage 3/Workbench holds against recorded decisions.

    Returns ``{"passed": bool, "unresolved_flags": [...], "unresolved_holds": [...], "resolved_count": int}``.
    When no flag/hold files exist in the inspected directories, returns ``passed=True`` with empty lists.
    """
    allowed_units = set(unit_stems) if unit_stems is not None else None
    if decisions_path is None and stage3_dir is not None:
        cand = Path(stage3_dir) / "position_decisions.json"
        if cand.is_file():
            decisions_path = cand
    decisions = _load_position_decisions(decisions_path)

    def _is_resolved(unit: str, mid: str) -> bool:
        return (unit, mid) in decisions or ("*", mid) in decisions

    unresolved_flags: list[dict[str, Any]] = []
    unresolved_holds: list[dict[str, Any]] = []
    resolved_count = 0
    files_checked: list[str] = []

    if stage2_dir is not None and Path(stage2_dir).is_dir():
        for fpath in sorted(Path(stage2_dir).glob("*_position_flags.json")):
            unit = fpath.name.removesuffix("_position_flags.json")
            if allowed_units is not None and unit not in allowed_units:
                continue
            files_checked.append(str(fpath))
            data = json.loads(fpath.read_text(encoding="utf-8"))
            for m in data.get("measures", []):
                if not m.get("flagged"):
                    continue
                mid = str(m.get("measure_id") or "")
                if not mid:
                    continue
                if _is_resolved(unit, mid):
                    resolved_count += 1
                else:
                    unresolved_flags.append({
                        "unit_id": unit,
                        "measure_id": mid,
                        "measure_n": str(m.get("measure_n") or ""),
                        "system": m.get("system"),
                        "min_score": m.get("min_score"),
                        "flagged_note_count": m.get("flagged_note_count"),
                        "source_file": str(fpath),
                    })

    if stage3_dir is not None and Path(stage3_dir).is_dir():
        holds_file = Path(stage3_dir) / "position_holds.json"
        if holds_file.is_file():
            files_checked.append(str(holds_file))
            data = json.loads(holds_file.read_text(encoding="utf-8"))
            holds = data.get("holds", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for rec in holds:
                mid = str(rec.get("measure_id") or "")
                unit = str(rec.get("unit_id") or Path(str(rec.get("mei_in") or "")).stem.replace("_stage2", "").replace("_stage3", ""))
                if allowed_units is not None and unit and unit not in allowed_units:
                    continue
                if not mid:
                    continue
                if _is_resolved(unit, mid):
                    resolved_count += 1
                else:
                    unresolved_holds.append({
                        "unit_id": unit,
                        "measure_id": mid,
                        "measure_n": str(rec.get("measure_n") or ""),
                        "source": rec.get("source"),
                        "reason": rec.get("reason"),
                        "source_file": str(holds_file),
                    })

    return {
        "passed": (len(unresolved_flags) == 0 and len(unresolved_holds) == 0),
        "files_checked": files_checked,
        "decisions_path": str(decisions_path) if decisions_path is not None else None,
        "resolved_count": resolved_count,
        "unresolved_flag_count": len(unresolved_flags),
        "unresolved_hold_count": len(unresolved_holds),
        "unresolved_flags": unresolved_flags,
        "unresolved_holds": unresolved_holds,
    }


def build_workbench_position_data(
    mei: Path | str | ET.Element,
    page: PageGeometry,
    score_result: PageScoreResult,
    *,
    sample_step_px: int = 80,
) -> dict[str, Any]:
    """Build compact JSON payload for Review Workbench (flagged bars + warped Staff Ruler)."""
    root = _load_mei_root(mei)
    # Extract entering clefs per system (from first measure's notes in that system)
    sys_clefs: dict[int, dict[int, str]] = {}
    measures_out: dict[str, dict[str, Any]] = {}

    for ms in score_result.measures:
        sg, z = page.system_for_measure(ms.measure_id, ms.measure_n)
        for ns in ms.notes:
            sys_clefs.setdefault(ms.system_index, {}).setdefault(ns.staff_n, ns.clef)
        flagged_notes_out: list[dict[str, Any]] = []
        for ns in ms.notes:
            if not ns.flagged:
                continue
            item = ns.to_dict()
            # Map note coordinates into full-scan pixel space for SVG ruler markers
            if sg is not None and z is not None:
                st = sg.staff_by_n(ns.staff_n)
                if st is not None:
                    x0, x1 = sg.bar_x_span(z)
                    if ns.matched_x is not None:
                        xr = ns.matched_x
                    elif ns.estimated_x is not None:
                        xr = ns.estimated_x
                    else:
                        xr = 0.5 * (x0 + x1)
                    item["abs_x"] = round(float(sg.crop_ulx + xr), 1)
                    item["abs_y_enc"] = round(float(sg.crop_uly + st.pos_to_y(ns.encoded_pos, xr)), 1)
                    if ns.best_pos is not None:
                        item["abs_y_best"] = round(float(sg.crop_uly + st.pos_to_y(ns.best_pos, xr)), 1)
                        c_shape = ns.clef[0] if ns.clef else "G"
                        c_line = int(ns.clef[1:]) if len(ns.clef) >= 2 and ns.clef[1:].isdigit() else 2
                        item["best_pitch_label"] = staff_pos_to_pitch_label(int(round(ns.best_pos)), c_shape, c_line)
            flagged_notes_out.append(item)

        measures_out[ms.measure_id] = {
            "measure_id": ms.measure_id,
            "measure_n": ms.measure_n,
            "system": ms.system_index,
            "flagged": ms.flagged,
            "ordinary_flagged": ms.ordinary_flagged,
            "breve_flagged": ms.breve_flagged,
            "min_score": round(ms.min_score, 3),
            "flagged_note_count": ms.flagged_note_count,
            "flagged_notes": flagged_notes_out,
        }

    rulers_by_system: dict[str, Any] = {}
    for sg in page.systems:
        rp = sg.ruler_payload(sample_step_px=sample_step_px)
        clefs_s = sys_clefs.get(sg.system_index, {})
        for st_rec in rp["staves"]:
            sn = int(st_rec["staff_n"])
            clef_str = clefs_s.get(sn, "G2" if sn == 1 else "F4")
            c_shape = clef_str[0] if clef_str else "G"
            c_line = int(clef_str[1:]) if len(clef_str) >= 2 and clef_str[1:].isdigit() else 2
            st_rec["clef"] = clef_str
            # Pitch labels for the 5 lines L5 (pos 8) down to L1 (pos 0)
            st_rec["line_labels"] = [
                staff_pos_to_pitch_label(8 - 2 * k, c_shape, c_line) for k in range(5)
            ]
        rulers_by_system[str(sg.system_index)] = rp

    return {
        "threshold": score_result.threshold,
        "breve_threshold": score_result.breve_threshold,
        "image_size": [page.image_width, page.image_height],
        "flagged_measure_count": len(score_result.flagged_measures),
        "flagged_measure_ids": [m.measure_id for m in score_result.flagged_measures],
        "measures": measures_out,
        "rulers_by_system": rulers_by_system,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--scan", type=Path, help="BSB scan image path")
    ap.add_argument("--zones", type=Path, help="Stage 0 manifest/zones JSON or MEI file")
    ap.add_argument("--unit", default=None, help="Optional unit_id or bsb_stem inside stage0_manifest.json")
    ap.add_argument("--mei", type=Path, help="MEI file to score")
    ap.add_argument("--after-mei", type=Path, default=None, help="Optional post-edit MEI for judge_edit(before, after)")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    ap.add_argument("--breve-threshold", type=float, default=DEFAULT_BREVE_THRESHOLD)
    ap.add_argument("--templates", type=Path, default=None)
    ap.add_argument("--expected-staves", type=int, default=None)
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args(argv)

    if not args.scan or not args.zones or not args.mei:
        ap.error("--scan, --zones, and --mei are required")

    zones_input: Any = args.zones
    if args.zones.suffix.lower() == ".json":
        raw = json.loads(args.zones.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "pages" in raw:
            stem = args.unit or args.scan.stem
            rec = next((p for p in raw["pages"] if p.get("unit_id") == stem or p.get("bsb_stem") == stem), None)
            if rec is None:
                raise SystemExit(f"Unit/stem {stem!r} not found in {args.zones}")
            zones_input = rec["zone_systems"]
        else:
            zones_input = raw

    root = _load_mei_root(args.mei)
    tpl = NoteheadTemplates.load(args.templates) if args.templates else _templates_for_paths(args.scan, args.mei)
    expected_staves = args.expected_staves if args.expected_staves is not None else _expected_mei_staves(root)
    page = load_page(args.scan, zones_input, templates=tpl, expected_staves=expected_staves)
    if args.after_mei is not None:
        res = judge_edit(root, args.after_mei, page, threshold=args.threshold, breve_threshold=args.breve_threshold)
        payload = res.to_dict()
    else:
        res = score_notes(root, page, threshold=args.threshold, breve_threshold=args.breve_threshold)
        payload = res.to_dict()

    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
