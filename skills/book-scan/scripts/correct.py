# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
# ]
# ///
"""撮影画像から紙面を切り出して PNG に保存する。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from itertools import combinations
from math import atan, ceil, degrees, radians, sin
from pathlib import Path

import cli

import cv2
import numpy as np

SHOT_ID_RE = re.compile(r"[0-9]{4}")
_GUIDES_LOCK = threading.Lock()
# find_page_regions やマスクなど、切り出し処理を変更したら上げる。
CROP_VERSION = 12
# 手は紙より小さいため、明部に肌色が多ければ紙の色とみなす。
MAX_BRIGHT_SKIN_FRACTION = 0.4
# 紙の高さや幅の大半にわたる肌色は、端から入る手より黄ばみと考えられる。
MIN_YELLOWED_SPAN_FRACTION = 0.6
LINE_DETECTION_SCALE = 0.5
MIN_STRAIGHTEN_LINES = 3
MIN_SKEW_DEG = 0.15
MAX_SKEW_DEG = 10.0
MAX_SKEW_IQR_DEG = 2.0
MIN_MARGIN_LINES = 5
MIN_MARGIN_HEIGHT_FRACTION = 0.4
LINE_MODEL_STEP = 8
LINE_MODEL_ITERATIONS = 8
LINE_MODEL_SIGMA = 3.0
PAPER_MASK_SCALE = 0.25
PAPER_EDGE_KERNEL_SIZE = 3
PAPER_EDGE_MARGIN = 1
BACKGROUND_MAX_VALUE = 80
BACKGROUND_MIN_AREA_FRACTION = 0.005


def find_page_regions(img: np.ndarray, guide: float | None = None) -> dict:
    """紙の範囲と、見開きならのどを、元の解像度の座標で返す。"""
    height, width = img.shape[:2]
    small_w = max(1, width // 8)
    small_h = max(1, height // 8)
    small = cv2.resize(img, (small_w, small_h), interpolation=cv2.INTER_AREA)
    left, top, right, bottom = _paper_bounds(small)
    x0 = int(np.floor(left * width / small_w))
    y0 = int(np.floor(top * height / small_h))
    x1 = int(np.ceil(right * width / small_w))
    y1 = int(np.ceil(bottom * height / small_h))
    x0 = min(max(0, x0), width)
    y0 = min(max(0, y0), height)
    x1 = min(max(x0, x1), width)
    y1 = min(max(y0, y1), height)
    margin_x = (x1 - x0) * 0.01
    margin_y = (y1 - y0) * 0.01
    x0 = max(0, int(np.floor(x0 - margin_x)))
    y0 = max(0, int(np.floor(y0 - margin_y)))
    x1 = min(width, int(np.ceil(x1 + margin_x)))
    y1 = min(height, int(np.ceil(y1 + margin_y)))
    paper = [x0, y0, x1, y1]
    paper_w = x1 - x0
    paper_h = y1 - y0
    if paper_h <= 0 or paper_w < 2 or paper_w / paper_h < 1.1:
        return {"paper": paper, "gutter": None, "gutter_source": None,
                "pages": [{"id_suffix": "", "box": [x0, y0, x1, y1]}]}
    gx = round(guide * width) if guide is not None and 0 <= guide <= 1 else x0
    if x0 < gx < x1 and 10 * min(gx - x0, x1 - gx) >= paper_w:
        gutter, gutter_source = gx, "guide"
    else:
        gutter, gutter_source = _gutter_x(_to_gray(img), x0, y0, x1, y1), "auto"
    return {
        "paper": paper,
        "gutter": gutter,
        "gutter_source": gutter_source,
        "pages": [
            {"id_suffix": "L", "box": [x0, y0, gutter, y1]},
            {"id_suffix": "R", "box": [gutter, y0, x1, y1]},
        ],
    }


def _exclude_edge_skin(bright: np.ndarray, skin: np.ndarray) -> np.ndarray:
    """明部から、画像の端にある小さな肌色の塊を除く。"""
    if np.count_nonzero(skin & (bright != 0)) > MAX_BRIGHT_SKIN_FRACTION * np.count_nonzero(bright):
        return bright

    count, labels, stats, _ = cv2.connectedComponentsWithStats(skin.astype(np.uint8), connectivity=8)
    touches_edge = np.zeros(count, dtype=bool)
    touches_edge[labels[[0, -1], :]] = True
    touches_edge[labels[:, [0, -1]]] = True
    touches_edge[0] = False  # 肌色以外の画素は除外しない。
    _, _, bright_width, bright_height = cv2.boundingRect(bright)
    spans_paper = (
        (stats[:, cv2.CC_STAT_HEIGHT] >= MIN_YELLOWED_SPAN_FRACTION * bright_height)
        | (stats[:, cv2.CC_STAT_WIDTH] >= MIN_YELLOWED_SPAN_FRACTION * bright_width)
    )
    remove_skin = touches_edge & ~spans_paper
    return np.where(remove_skin[labels], 0, bright).astype(np.uint8)


def _paper_bounds(small: np.ndarray) -> tuple[int, int, int, int]:
    if small.ndim == 2:
        value = small
        skin = None
    else:
        hsv = cv2.cvtColor(small[:, :, :3], cv2.COLOR_BGR2HSV)
        hue, saturation, value = cv2.split(hsv)
        skin = ((hue <= 20) | (hue >= 165)) & (saturation >= 40) & (saturation <= 180)
    _, bright = cv2.threshold(value, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    mask = bright if skin is None else _exclude_edge_skin(bright, skin)
    opening = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, opening)
    height, width = mask.shape
    kernel_size = max(5, min(width, height) // 15)
    if kernel_size % 2 == 0:
        kernel_size += 1
    closing = cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_size, kernel_size))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, closing)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
    if count <= 1:
        return 0, 0, width, height

    index = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    left, top, box_w, box_h, _ = map(int, stats[index])
    component = labels == index
    rows = np.flatnonzero(2 * np.count_nonzero(component, axis=1) >= box_w)
    cols = np.flatnonzero(2 * np.count_nonzero(component, axis=0) >= box_h)
    if rows.size:
        top, bottom = int(rows[0]), int(rows[-1]) + 1
    else:
        bottom = top + box_h
    if cols.size:
        left, right = int(cols[0]), int(cols[-1]) + 1
    else:
        right = left + box_w
    return left, top, right, bottom


def _to_gray(img: np.ndarray) -> np.ndarray:
    if img.ndim == 2:
        return img
    if img.shape[2] == 4:
        img = img[:, :, :3]
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def _gutter_x(gray: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> int:
    columns = gray[y0:y1, x0:x1]
    if columns.size == 0:
        return x0 + max(1, (x1 - x0) // 2)
    width = columns.shape[1]
    blurred = cv2.blur(columns, (31, 31))
    ink = cv2.subtract(blurred, columns) > 25
    lo = int(width * 0.35)
    hi = max(lo + 1, int(width * 0.65))
    profile = _smooth(ink.mean(axis=0))[lo:hi]
    gap = _widest_ink_gap(profile)
    if gap is not None:
        gutter = x0 + lo + gap
    else:
        smoothed = _smooth(columns.mean(axis=0))
        lo = int(width * 0.30)
        hi = max(lo + 1, int(width * 0.70))
        gutter = x0 + lo + _darkest_index(smoothed[lo:hi])
    return min(max(gutter, x0 + 1), x1 - 1)


def _widest_ink_gap(profile: np.ndarray) -> int | None:
    low = float(profile.min())
    limit = low + (float(profile.max()) - low) * 0.1
    edges = np.flatnonzero(np.diff(profile <= limit, prepend=False, append=False))
    # 探索範囲の端に続く空白だけでは、左右の文字の間にあるのどと判断できない。
    gaps = [(start, end) for start, end in edges.reshape(-1, 2) if start > 0 and end < len(profile)]
    if not gaps:
        return None
    start, end = max(gaps, key=lambda gap: gap[1] - gap[0])
    return int((start + end - 1) // 2)


def _smooth(values: np.ndarray) -> np.ndarray:
    count = int(values.shape[0])
    if count < 3:
        return values
    kernel_size = max(3, count // 50)
    if kernel_size % 2 == 0:
        kernel_size += 1
    if kernel_size >= count:
        kernel_size = count if count % 2 == 1 else count - 1
    if kernel_size < 3:
        return values
    kernel = np.ones(kernel_size, dtype=np.float64) / kernel_size
    return np.convolve(values, kernel, mode="same")


def _darkest_index(values: np.ndarray) -> int:
    low = float(values.min())
    span = float(values.max()) - low
    tolerance = max(1e-6, span * 0.05)
    indexes = np.flatnonzero(values <= low + tolerance)
    return int((int(indexes[0]) + int(indexes[-1])) // 2)


def _line_curves(gray: np.ndarray) -> tuple[list[tuple[int, int, np.ndarray]], int]:
    height, width = gray.shape
    ink = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15)
    # 小さい連結成分の高さの中央値を、文字の高さの目安にする。
    _, _, stats, _ = cv2.connectedComponentsWithStats(ink)
    heights = stats[1:, cv2.CC_STAT_HEIGHT]
    heights = heights[(heights > 4) & (heights < height // 20)]
    char_height = int(np.median(heights)) if len(heights) else 20
    closing = cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, char_height * 2), 1))
    opening = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(1, char_height // 3)))
    blobs = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, closing)
    blobs = cv2.morphologyEx(blobs, cv2.MORPH_OPEN, opening)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(blobs)
    curves: list[tuple[int, int, np.ndarray]] = []
    for index in range(1, count):
        x, y, box_w, box_h, area = map(int, stats[index])
        if box_w < width * 0.25 or area / box_w > char_height * 2 or area / box_w < char_height * 0.4:
            continue
        component = labels[y:y + box_h, x:x + box_w] == index
        xs, ys, extents = [], [], []
        for column in range(0, box_w, max(1, char_height // 2)):
            rows = np.flatnonzero(component[:, column])
            if len(rows):
                xs.append(x + column)
                ys.append(y + (rows[0] + rows[-1]) / 2)
                extents.append(rows[-1] - rows[0])
        if not extents or np.median(extents) > char_height * 2:
            continue
        if len(xs) < 6:
            continue
        degree = 3 if box_w > width * 0.5 else 2
        coefficients = np.polyfit(xs, ys, degree)
        residuals = np.abs(np.polyval(coefficients, xs) - ys)
        if np.median(residuals) > char_height * 0.4:
            continue
        curves.append((x, x + box_w, coefficients))
    return curves, char_height


def _smooth_fill(values: np.ndarray, sigma: float) -> np.ndarray:
    indexes = np.arange(len(values))
    valid = np.isfinite(values)
    if not valid.any():
        return np.zeros_like(values)
    filled = np.interp(indexes, indexes[valid], values[valid])
    kernel_size = int(sigma * 3) * 2 + 1
    padded = np.pad(filled, kernel_size, mode="edge")
    kernel = cv2.getGaussianKernel(kernel_size, sigma).ravel()
    return np.convolve(padded, kernel, mode="same")[kernel_size:-kernel_size]


def _fit_line_model(
    curves: list[tuple[int, int, np.ndarray]], width: int, char_height: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """列ごとに src_y = a(x) + s(x) * t を全行に同時に当てはめる。"""
    grid = np.arange(0, width, LINE_MODEL_STEP, dtype=float)
    samples = np.full((len(curves), len(grid)), np.nan)
    for index, (x0, x1, coefficients) in enumerate(curves):
        in_line = (grid >= x0) & (grid <= x1)
        samples[index, in_line] = np.polyval(coefficients, grid[in_line])
    t = np.nanmedian(samples, axis=1)
    for _ in range(LINE_MODEL_ITERATIONS):
        a = np.full(len(grid), np.nan)
        s = np.full(len(grid), np.nan)
        for column in range(len(grid)):
            valid = np.isfinite(samples[:, column])
            if valid.sum() >= MIN_STRAIGHTEN_LINES and np.ptp(t[valid]) > char_height * 6:
                design = np.stack([np.ones(valid.sum()), t[valid]], axis=1)
                (a[column], s[column]), *_ = np.linalg.lstsq(design, samples[valid, column], rcond=None)
                if not np.isfinite(a[column]) or not np.isfinite(s[column]) or s[column] <= 0:
                    return None
        if not np.isfinite(s).any():
            return None
        a = _smooth_fill(a, LINE_MODEL_SIGMA)
        s = _smooth_fill(s, LINE_MODEL_SIGMA)
        # 行位置の平行移動と拡大の自由度を固定するため、a と s の平均をそろえる。
        mean_a, mean_s = a.mean(), s.mean()
        if not np.isfinite(mean_a) or not np.isfinite(mean_s) or mean_s <= 0:
            return None
        t = mean_a + mean_s * t
        a = (a - mean_a) / mean_s
        s = s / mean_s
        if not np.isfinite(a).all() or not np.isfinite(s).all() or (s <= 0).any():
            return None
        t = np.array([np.nanmedian((row - a) / s) for row in samples])
    return grid, a, s


def _line_detection_gray(page: np.ndarray) -> np.ndarray | None:
    if round(min(page.shape[:2]) * LINE_DETECTION_SCALE) < 1:
        return None
    small = cv2.resize(
        page, None, fx=LINE_DETECTION_SCALE, fy=LINE_DETECTION_SCALE, interpolation=cv2.INTER_AREA,
    )
    return _to_gray(small)


def estimate_skew(page: np.ndarray) -> float | None:
    """文字の行を水平にする回転角を度で返す。"""
    gray = _line_detection_gray(page)
    if gray is None:
        return None
    curves, _ = _line_curves(gray)
    if len(curves) < MIN_STRAIGHTEN_LINES:
        return None

    angles_and_widths = []
    for x0, x1, coefficients in curves:
        width = x1 - x0
        # 曲線の全幅に直線を当て、端の曲がりの影響を抑える。
        columns = np.linspace(x0, x1 - 1, 17)
        slope, _ = np.polyfit(columns, np.polyval(coefficients, columns), 1)
        angles_and_widths.append((degrees(atan(slope)), width))
    angles, widths = np.array(sorted(angles_and_widths)).T
    cumulative = np.cumsum(widths)
    quartiles = angles[np.searchsorted(cumulative, cumulative[-1] * np.array([0.25, 0.5, 0.75]))]
    lower, median, upper = quartiles
    return float(median) if upper - lower <= MAX_SKEW_IQR_DEG else None


def deskew_page(page: np.ndarray) -> tuple[np.ndarray, float]:
    """ページを回転させ、適用した角度を返す。"""
    angle = estimate_skew(page)
    if angle is None or not MIN_SKEW_DEG <= abs(angle) <= MAX_SKEW_DEG:
        return page, 0.0

    height, width = page.shape[:2]
    center = ((width - 1) / 2, (height - 1) / 2)
    matrix = cv2.getRotationMatrix2D(center, angle, 1.0)
    cos_angle, sin_angle = abs(matrix[0, 0]), abs(matrix[0, 1])
    rotated_width = ceil(width * cos_angle + height * sin_angle)
    rotated_height = ceil(height * cos_angle + width * sin_angle)
    matrix[:, 2] += ((rotated_width - width) / 2, (rotated_height - height) / 2)
    # 紙が切り出しの端に触れている場合も、その端の色で補う。
    rotated = cv2.warpAffine(
        page, matrix, (rotated_width, rotated_height), flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )
    return rotated, angle


def straighten_lines(page: np.ndarray) -> tuple[np.ndarray, int]:
    """文字の行を補正した画像と、補正に使った行数を返す。"""
    height, width = page.shape[:2]
    gray = _line_detection_gray(page)
    if gray is None:
        return page, 0
    curves, char_height = _line_curves(gray)
    if len(curves) < MIN_STRAIGHTEN_LINES:
        return page, 0

    model = _fit_line_model(curves, gray.shape[1], char_height)
    if model is None:
        return page, 0
    grid, a, s = model
    columns = np.arange(gray.shape[1], dtype=float)
    a_x = np.interp(columns, grid, a)
    s_x = np.interp(columns, grid, s)
    a_full = cv2.resize(a_x[None, :].astype(np.float32), (width, 1), interpolation=cv2.INTER_LINEAR)[0]
    a_full /= LINE_DETECTION_SCALE
    s_full = cv2.resize(s_x[None, :].astype(np.float32), (width, 1), interpolation=cv2.INTER_LINEAR)[0]
    rows = np.arange(height, dtype=np.float32)[:, None]
    map_y = a_full[None, :] + s_full[None, :] * rows
    map_x = np.tile(np.arange(width, dtype=np.float32), (height, 1))
    corrected = cv2.remap(page, map_x, map_y, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    return corrected, len(curves)


def align_left_margin(page: np.ndarray, *, left_padding: int = 0) -> tuple[np.ndarray, float]:
    """回転で広がった左側の幅 (元の解像度の px) を除き、本文の左端をそろえる。"""
    gray = _line_detection_gray(page)
    if gray is None:
        return page, 0.0
    curves, char_height = _line_curves(gray)
    min_left = left_padding * LINE_DETECTION_SCALE + char_height
    margin_points = []
    for x0, x1, coefficients in curves:
        if x0 <= min_left:
            continue
        # 行の左に紙の余白が見えるか、その行の左端付近で確かめる。
        left_y = round(float(np.polyval(coefficients, x0)))
        top = max(0, left_y - char_height // 2)
        bottom = min(gray.shape[0], left_y + char_height // 2 + 1)
        margin = gray[top:bottom, x0 - char_height:x0]
        if margin.size and np.median(margin) >= BACKGROUND_MAX_VALUE:
            center_y = np.polyval(coefficients, (x0 + x1 - 1) / 2)
            margin_points.append((x0, center_y))
    if len(margin_points) < MIN_MARGIN_LINES:
        return page, 0.0

    lefts, centers_y = np.array(margin_points).T
    tolerance = char_height / 2
    best_inliers = np.zeros(len(lefts), dtype=bool)
    best_score = (0, 0.0)
    # すべての行の組を試し、字下げや見出しより本文の左端に多く合う直線を選ぶ。
    for i, j in combinations(range(len(lefts)), 2):
        dy = centers_y[j] - centers_y[i]
        if dy == 0:
            continue
        slope = (lefts[j] - lefts[i]) / dy
        residuals = np.abs(lefts - (lefts[i] + slope * (centers_y - centers_y[i])))
        inliers = residuals <= tolerance
        score = (np.count_nonzero(inliers), -float(residuals[inliers].sum()))
        if score > best_score:
            best_score, best_inliers = score, inliers

    inlier_y = centers_y[best_inliers]
    min_span = page.shape[0] * LINE_DETECTION_SCALE * MIN_MARGIN_HEIGHT_FRACTION
    if len(inlier_y) < MIN_MARGIN_LINES or np.ptp(inlier_y) < min_span:
        return page, 0.0
    slope, intercept = np.polyfit(inlier_y, lefts[best_inliers], 1)
    angle = degrees(atan(slope))
    if not MIN_SKEW_DEG <= abs(angle) <= MAX_SKEW_DEG:
        return page, 0.0
    inlier_y = centers_y[np.abs(lefts - (slope * centers_y + intercept)) <= tolerance]
    if len(inlier_y) < MIN_MARGIN_LINES or np.ptp(inlier_y) < min_span:
        return page, 0.0

    height, width = page.shape[:2]
    y_ref = np.median(inlier_y) / LINE_DETECTION_SCALE
    rows = np.arange(height, dtype=np.float32)[:, None]
    shifts = np.float32(slope) * (rows - np.float32(y_ref))
    top_shift, bottom_shift = shifts[[0, -1], 0]
    left = ceil(max(0, top_shift, bottom_shift))
    right = ceil(max(0, -top_shift, -bottom_shift))
    output_width = width + left + right
    columns = np.arange(output_width, dtype=np.float32)
    map_x = columns - left + shifts
    map_y = np.repeat(rows, output_width, axis=1)
    aligned = cv2.remap(page, map_x, map_y, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    if left or right:
        # 広げた部分には、端の小さな黒い印を引き伸ばさず、文字の高さ程度の暗い印を消した背景を複製する。
        # 大きな紙の外のマットは残るので、広げた部分もマットの色で埋まる。
        size = max(3, round(char_height / LINE_DETECTION_SCALE))
        background = cv2.dilate(page, np.ones((size, size), dtype=np.uint8))
        filled = cv2.remap(background, map_x, map_y, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        inside = np.full((height, width), 255, dtype=np.uint8)
        outside = cv2.remap(
            inside, map_x, map_y, cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT, borderValue=0
        ) == 0
        aligned[outside] = filled[outside]
    return aligned, float(slope)


def _paper_region(page: np.ndarray) -> np.ndarray | None:
    height, width = page.shape[:2]
    if round(min(height, width) * PAPER_MASK_SCALE) < 1:
        return None
    small = cv2.resize(page, None, fx=PAPER_MASK_SCALE, fy=PAPER_MASK_SCALE, interpolation=cv2.INTER_AREA)
    hue, saturation, value = cv2.split(cv2.cvtColor(small, cv2.COLOR_BGR2HSV))
    bright = value >= BACKGROUND_MAX_VALUE
    dark = (~bright).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(dark)
    touches_edge = np.zeros(count, dtype=bool)
    touches_edge[labels[[0, -1], :]] = True
    touches_edge[labels[:, [0, -1]]] = True
    background = touches_edge & (stats[:, cv2.CC_STAT_AREA] >= BACKGROUND_MIN_AREA_FRACTION * dark.size)
    background[0] = False  # ラベル 0 は暗い塊に属さない。

    skin = bright & ((hue <= 20) | (hue >= 165)) & (saturation >= 40) & (saturation <= 180)
    bright_without_edge_skin = _exclude_edge_skin(bright.astype(np.uint8), skin)
    edge_skin = bright & (bright_without_edge_skin == 0)
    outside = (background[labels] | edge_skin).astype(np.uint8)
    kernel = np.ones((PAPER_EDGE_KERNEL_SIZE, PAPER_EDGE_KERNEL_SIZE), dtype=np.uint8)
    outside = cv2.dilate(outside, kernel, iterations=PAPER_EDGE_MARGIN)
    paper = cv2.resize(1 - outside, (width, height), interpolation=cv2.INTER_NEAREST)
    # 最近傍で拡大した境界のずれを、縮小画像の 1 画素ぶん見込む。
    paper = cv2.erode(paper, kernel, iterations=ceil(1 / PAPER_MASK_SCALE))
    if not paper.any():
        return None
    return paper


def whiten_outside_paper(page: np.ndarray) -> np.ndarray:
    """紙の外を白くし、紙の外接矩形で切り出す。"""
    mask = _paper_region(page)
    if mask is None:
        return page
    x, y, width, height = cv2.boundingRect(mask)
    crop = page[y:y + height, x:x + width].copy()
    crop[mask[y:y + height, x:x + width] == 0] = 255
    return crop


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("correct", description="撮影画像から紙面を切り出す")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR または リポジトリ直下の books）")
    parser.add_argument("--force", action="store_true", help="既にあるページも作り直す")
    parser.add_argument("--pages", type=cli.page_numbers, help="対象の撮影番号（例 1-3,5）")
    return parser.parse_args(argv)


def source_fingerprint(path: Path) -> dict[str, int | str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
    return {"bytes": size, "sha256": digest.hexdigest()}


def source_stat(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def prepare_crops(raw_path: Path, guide: float | None = None) -> tuple[dict, dict[str, list[int]], dict[str, bytes]]:
    data = np.fromfile(raw_path, dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    if image is None:
        raise ValueError("画像を読めませんでした")
    regions = find_page_regions(image, guide)
    entries = []
    sizes = {}
    pending = {}
    for region in regions["pages"]:
        page_id = raw_path.stem + region["id_suffix"]
        x0, y0, x1, y1 = region["box"]
        crop = image[y0:y1, x0:x1]
        crop, skew_deg = deskew_page(crop)
        crop, lines = straighten_lines(crop)
        # 回転で斜めになった元の左端が入り得る範囲を、余白の候補から外す。
        left_padding = ceil((y1 - y0) * abs(sin(radians(skew_deg))))
        crop, margin_shear = align_left_margin(crop, left_padding=left_padding)
        crop = whiten_outside_paper(crop)
        height, width = crop.shape[:2]
        size = [width, height]
        ok, encoded = cv2.imencode(".png", crop, [cv2.IMWRITE_PNG_COMPRESSION, 3])
        if not ok:
            raise ValueError(f"{page_id} を PNG に符号化できませんでした")
        pending[f"{page_id}.png"] = encoded.tobytes()
        entries.append({
            "id": page_id, "box": region["box"], "lines": lines, "size": size,
            "skew_deg": skew_deg, "margin_shear": margin_shear,
        })
        sizes[page_id] = size

    meta = {"paper": regions["paper"], "gutter": regions["gutter"], "guide": guide,
            "gutter_source": regions["gutter_source"], "pages": entries}
    return meta, sizes, pending


def write_metadata(path: Path, metadata: dict) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)


def write_crops(stem: str, pages_dir: Path, pending: dict[str, bytes]) -> None:
    with tempfile.TemporaryDirectory(dir=pages_dir) as tmp:
        staged = Path(tmp)
        for name, encoded in pending.items():
            (staged / name).write_bytes(encoded)
        for name in pending:
            (staged / name).replace(pages_dir / name)
    for stale in pages_dir.glob(f"{stem}*.png"):
        if stale.name not in pending and stale.is_file():
            stale.unlink()


def existing_page_ids(
    stem: str, pages_dir: Path, metadata: object, source: dict[str, int | str], guide: float | None = None,
) -> list[str]:
    if (
        not isinstance(metadata, dict)
        or metadata.get("complete") is not True
        or metadata.get("source") != source
        or metadata.get("crop_version") != CROP_VERSION
        or metadata.get("guide") != guide
        or not isinstance(metadata.get("pages"), list)
    ):
        return []
    entries = metadata["pages"]
    if not all(isinstance(page, dict) for page in entries):
        return []
    ids = [page.get("id") for page in entries]
    if ids not in ([stem], [f"{stem}L", f"{stem}R"]):
        return []
    if all((pages_dir / f"{page_id}.png").is_file() for page_id in ids):
        return ids
    return []


def read_guides(raw_dir: Path, notes: list[str]) -> dict[str, float]:
    path = raw_dir / "guides.json"
    try:
        for attempt in range(5):
            try:
                contents = path.read_text(encoding="utf-8-sig")
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(.05)
        guides = json.loads(contents)
        if not isinstance(guides, dict):
            raise ValueError("形式が不正")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        notes.append("raw/guides.json を読めないため、中央線を自動で探す")
        return {}
    return {shot: x for shot, x in guides.items() if type(x) in (int, float) and 0 <= x <= 1}


def guide_for(raw_dir: Path, shot: str) -> float | None:
    return read_guides(raw_dir, []).get(shot)


def write_guide(raw_dir: Path, shot: str, guide: float | None) -> None:
    path = raw_dir / "guides.json"
    with _GUIDES_LOCK:
        try:
            guides = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            guides = {}
        except (ValueError, RecursionError) as exc:
            raise ValueError("中央線の記録の形式が不正") from exc
        if not isinstance(guides, dict):
            raise ValueError("中央線の記録の形式が不正")
        if guide is None:
            if shot not in guides:
                return
            del guides[shot]
        else:
            current = guides.get(shot)
            if type(current) in (int, float) and current == guide:
                return
            guides[shot] = guide

        with tempfile.NamedTemporaryFile(dir=raw_dir, suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
        try:
            temporary.write_text(json.dumps(guides, ensure_ascii=False, allow_nan=False) + "\n",
                                 encoding="utf-8", newline="\n")
            for attempt in range(4):
                try:
                    temporary.replace(path)
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 3:
                        raise
                    time.sleep(.05)
        finally:
            temporary.unlink(missing_ok=True)


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = cli.resolve_books_dir(args.books_dir) / args.book
    raw_dir = book / "raw"
    if not raw_dir.is_dir():
        return cli.emit_summary("correct", args.book, started, error="raw フォルダがありません")
    numbers = args.pages

    if numbers is None:
        shots = sorted(
            path for path in raw_dir.glob("*.jpg")
            if SHOT_ID_RE.fullmatch(path.stem) and path.is_file()
        )
    else:
        shots = [raw_dir / f"{number:04d}.jpg" for number in sorted(numbers)]
    if not shots:
        return cli.emit_summary("correct", args.book, started, error="raw に撮影画像がありません")

    pages_dir = book / "pages"
    meta_path = pages_dir / "pages.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    if not isinstance(metadata, dict):
        return cli.emit_summary("correct", args.book, started, error="pages/pages.json の形式が不正です")
    pages_dir.mkdir(exist_ok=True)
    sizes: dict[str, list[int]] = {}
    pages: list[str] = []
    skipped: list[str] = []
    failed: list[dict[str, str]] = []
    notes: list[str] = []
    guides = read_guides(raw_dir, notes)
    for raw_path in shots:
        try:
            stem = raw_path.stem
            guide = guides.get(stem)
            initial_stat = source_stat(raw_path)
            source = source_fingerprint(raw_path)
            if not args.force:
                page_ids = existing_page_ids(stem, pages_dir, metadata.get(stem), source, guide)
                if page_ids:
                    pages.extend(page_ids)
                    skipped.extend(page_ids)
                    continue
            meta, shot_sizes, pending = prepare_crops(raw_path, guide)
            metadata[stem] = {**meta, "source": source, "crop_version": CROP_VERSION, "complete": False}
            write_metadata(meta_path, metadata)
            write_crops(stem, pages_dir, pending)
            if source_stat(raw_path) != initial_stat:
                raise ValueError("切り出し中に撮影画像が変更されました")
            completed = {**metadata, stem: {**metadata[stem], "complete": True}}
            write_metadata(meta_path, completed)
            metadata = completed
        except (OSError, ValueError, cv2.error) as exc:
            failure = cli.failure(raw_path.stem, "切り出しに失敗しました", cli.safe_message(exc))
            failed.append(failure)
            notes.append(f"raw/{raw_path.name}: {failure['reason']}")
            continue
        pages.extend(shot_sizes)
        sizes.update(shot_sizes)
    return cli.emit_summary(
        "correct", args.book, started, pages=pages, skipped=skipped, failed=failed, warnings=notes, sizes=sizes,
        error="切り出しに失敗した撮影画像があります" if failed else None,
    )


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli("correct", argv, parse_args, run)


if __name__ == "__main__":
    sys.exit(main())
