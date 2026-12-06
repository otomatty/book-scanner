# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
# ]
# ///
"""縮小映像から撮影を判定し、録画から同じ判定を再生する。"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, fields
from itertools import islice
from pathlib import Path
from statistics import median

import cv2
import numpy as np


@dataclass
class Config:
    dark_max: int = 40
    paper_v_min: int = 150
    paper_s_max: int = 60
    book_close_px: int = 9
    book_area_min: float = 0.04
    book_fill_min: float = 0.8
    book_sides_max: int = 1
    motion_pixel_diff: int = 18
    motion_max: float = 0.004
    edge_margin: float = 0.12
    skin_s_min: int = 40
    skin_s_max: int = 180
    skin_v_min: int = 60
    hand_max: float = 0.01
    still_s: float = 0.6
    same_page_min_inliers: int = 80
    orb_features: int = 1500
    min_interval_s: float = 1.0
    dedupe_window: int = 3
    blur_max: float = 0.17
    improve_interval_s: float = 10.0
    improve_retry_s: float = 2.0
    improve_max: int = 30
    improve_margin: float = 0.01
    improve_hand_ok: float = 0.001
    quality_hand_weight: float = 10.0
    quality_shape_weight: float = 0.5
    ledger_candidates: int = 6
    ledger_span_pages: int = 20
    keep_replaced: bool = True
    attention_s: float = 3.0
    attention_lost_s: float = 10.0
    initial_feature_wait_s: float = 3.0


def load_config(path: Path | None = None) -> Config:
    if path is None:
        path = Path(__file__).resolve().parents[1] / "scan_config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Config()
    if not isinstance(data, dict):
        raise ValueError("設定は JSON オブジェクトで指定してください")

    config = Config()
    for field in fields(config):
        if field.name not in data:
            continue
        value = data[field.name]
        if type(field.default) is bool:
            if type(value) is not bool:
                raise ValueError(f"{field.name} は true か false で指定してください")
        elif type(field.default) is int:
            if type(value) is not int:
                raise ValueError(f"{field.name} は整数で指定してください")
        else:
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{field.name} は有限の数値で指定してください")
            value = float(value)
        setattr(config, field.name, value)
    return config


def downscale(frame_bgr: np.ndarray, factor: int = 8) -> np.ndarray:
    height, width = frame_bgr.shape[:2]
    size = (max(1, width // factor), max(1, height // factor))
    return cv2.resize(frame_bgr, size, interpolation=cv2.INTER_AREA)


def blur_score(image: np.ndarray) -> float:
    """中央部分を再ぼかしして、撮影画像のぼけを 0〜1 で測る。"""
    h, w = image.shape[:2]
    center = image[h // 6:h * 5 // 6, w // 6:w * 5 // 6]
    if min(center.shape[:2]) < 2:
        return 1.0
    small = cv2.resize(center, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)

    bv = cv2.blur(gray, (1, 9))
    bh = cv2.blur(gray, (9, 1))
    dv = np.abs(np.diff(gray, axis=0))
    dh = np.abs(np.diff(gray, axis=1))
    dbv = np.abs(np.diff(bv, axis=0))
    dbh = np.abs(np.diff(bh, axis=1))
    vv = np.maximum(0, dv - dbv)
    vh = np.maximum(0, dh - dbh)
    sv, sh = dv.sum(), dh.sum()
    if sv == 0 or sh == 0:
        return 1.0
    bvv = (sv - vv.sum()) / sv
    bvh = (sh - vh.sum()) / sh
    return float(np.clip(max(bvv, bvh), 0.0, 1.0))


def _measure_component(
    labels: np.ndarray, stats_row: np.ndarray, label: int, frame_shape: tuple[int, int]
) -> tuple[float, float, int]:
    """1 成分の穴を埋めた面積(画素数)、矩形充填率、画面端に接する辺の数を返す。"""
    x, y, width, height, _ = map(int, stats_row)
    component = (labels[y:y + height, x:x + width] == label).astype(np.uint8)
    contours, _ = cv2.findContours(component, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contour = max(contours, key=cv2.contourArea)
    filled = np.zeros_like(component)
    cv2.drawContours(filled, [contour], -1, 1, thickness=cv2.FILLED)
    area = cv2.countNonZero(filled)
    _, (rect_width, rect_height), _ = cv2.minAreaRect(contour)
    rect_area = rect_width * rect_height
    frame_height, frame_width = frame_shape
    sides = sum((x <= 1, y <= 1, frame_width - x - width <= 1, frame_height - y - height <= 1))
    return float(area), area / rect_area if rect_area else 0.0, sides


def measure_book(
    paper: np.ndarray,
    close_px: int,
    area_min: float = 0.0,
    fill_min: float = 0.0,
    sides_max: int = 4,
) -> tuple[float, float, int]:
    """成分の穴を埋めて面積率と矩形充填率を求め、画面端への接触数を返す。

    面積の大きい順に見て、本の条件を満たす最初の成分の値を返す。
    満たす成分がなければ最大の成分の値を返す。
    """
    kernel = np.ones((close_px, close_px), dtype=np.uint8)
    closed = cv2.morphologyEx(paper, cv2.MORPH_CLOSE, kernel)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(closed)
    if count == 1:
        return 0.0, 0.0, 0

    order = 1 + np.argsort(-stats[1:, cv2.CC_STAT_AREA], kind="stable")
    first: tuple[float, float, int] | None = None
    for label in order:
        label = int(label)
        row = stats[label]
        if first is not None and (
            int(row[cv2.CC_STAT_WIDTH]) * int(row[cv2.CC_STAT_HEIGHT]) < area_min * paper.size
        ):
            break
        area, fill, sides = _measure_component(labels, row, label, paper.shape)
        measured = (area / paper.size, fill, sides)
        if first is None:
            first = measured
        if measured[0] >= area_min and fill >= fill_min and sides <= sides_max:
            return measured
    assert first is not None
    return first


@dataclass
class Decision:
    state: str
    capture: bool
    warnings: list[str]
    features: dict[str, float]
    match: str | None = None
    candidate: str | None = None


@dataclass
class PageFeatures:
    points: np.ndarray
    descriptors: np.ndarray | None


def _paper_features(
    hsv: np.ndarray, gray: np.ndarray, paper: np.ndarray, config: Config
) -> tuple[float, float]:
    _, _, stats, _ = cv2.connectedComponentsWithStats(paper)
    largest = 1 + int(stats[1:, cv2.CC_STAT_AREA].argmax())
    x, y, width, height, _ = map(int, stats[largest])
    page = gray[y:y + height, x:x + width]
    dx, dy = int(width * config.edge_margin), int(height * config.edge_margin)
    inner = hsv[y + dy:y + height - dy, x + dx:x + width - dx]
    if inner.size == 0:
        return 0.0, 0.0
    low_hue = cv2.inRange(
        inner, (0, config.skin_s_min, config.skin_v_min + 1), (25, config.skin_s_max, 255)
    )
    high_hue = cv2.inRange(
        inner, (160, config.skin_s_min, config.skin_v_min + 1), (180, config.skin_s_max, 255)
    )
    hand_frac = (cv2.countNonZero(low_hue) + cv2.countNonZero(high_hue)) / (
        inner.shape[0] * inner.shape[1]
    )
    core = page[dy:height - dy, dx:width - dx]
    laplacian = cv2.Laplacian(core, cv2.CV_16S)
    sharpness = float(cv2.meanStdDev(laplacian)[1][0, 0] ** 2)
    return hand_frac, sharpness


def frame_features(
    small_bgr: np.ndarray, config: Config
) -> tuple[dict[str, float], np.ndarray, np.ndarray]:
    """動きと照合を除く特徴量、グレー画像、紙のマスクを返す。"""
    gray = cv2.cvtColor(small_bgr, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(small_bgr, cv2.COLOR_BGR2HSV)
    paper = cv2.inRange(
        hsv, (0, 0, config.paper_v_min + 1), (180, config.paper_s_max - 1, 255)
    )
    paper_count = cv2.countNonZero(paper)
    book_area, book_fill, book_sides = measure_book(
        paper,
        config.book_close_px,
        area_min=config.book_area_min,
        fill_min=config.book_fill_min,
        sides_max=config.book_sides_max,
    )
    features = {
        "brightness": cv2.mean(gray)[0],
        "paper_frac": paper_count / gray.size,
        "book_area": book_area,
        "book_fill": book_fill,
        "book_sides": book_sides,
        "hand_frac": 0.0,
        "sharpness": 0.0,
    }
    if paper_count:
        hand_frac, sharpness = _paper_features(hsv, gray, paper, config)
        features["hand_frac"] = hand_frac
        features["sharpness"] = sharpness
    return features, gray, paper


def _describe_page(
    gray: np.ndarray, paper: np.ndarray, orb: cv2.ORB, kernel: np.ndarray
) -> PageFeatures:
    mask = cv2.dilate(paper, kernel)
    keypoints, descriptors = orb.detectAndCompute(gray, mask)
    points = np.array([keypoint.pt for keypoint in keypoints], dtype=np.float32).reshape(-1, 2)
    return PageFeatures(points, descriptors)


def describe_page(small_bgr: np.ndarray, config: Config) -> PageFeatures:
    """呼び出しごとに独立した ORB で紙面の特徴点を求める。"""
    _, gray, paper = frame_features(small_bgr, config)
    orb = cv2.ORB_create(nfeatures=config.orb_features, fastThreshold=10)
    return _describe_page(gray, paper, orb, np.ones((15, 15), dtype=np.uint8))


def shot_quality(blur: float, features: dict[str, float], config: Config) -> dict:
    """ぼけと指のかかり方、紙面の形から点数を求める。小さいほどよい。"""
    hand_frac, book_fill, book_sides = (features[key] for key in ("hand_frac", "book_fill", "book_sides"))
    score = (
        blur + config.quality_hand_weight * hand_frac + config.quality_shape_weight * (1 - book_fill)
        + (1.0 if book_sides > config.book_sides_max else 0.0)
    )
    return {
        "blur": round(blur, 4), "hand_frac": round(hand_frac, 4), "book_fill": round(book_fill, 4),
        "book_sides": int(book_sides), "score": round(score, 4),
        "good": blur <= config.blur_max and hand_frac <= config.improve_hand_ok,
    }


def better(new: dict, old: dict, config: Config) -> bool:
    """点数が置き換えに必要な幅を超えて改善したかを返す。"""
    return new["score"] < old["score"] - config.improve_margin


def match_features(
    current: PageFeatures, previous: PageFeatures, matcher: cv2.BFMatcher | None = None
) -> int:
    """二つの紙面の特徴を照合し、ホモグラフィの RANSAC で残った点の数を返す。"""
    if (
        len(current.points) < 8 or len(previous.points) < 8
        or current.descriptors is None or previous.descriptors is None
    ):
        return 0
    if matcher is None:
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    pairs = matcher.knnMatch(current.descriptors, previous.descriptors, k=2)
    good = [near for near, far in (p for p in pairs if len(p) == 2) if near.distance < 0.75 * far.distance]
    if len(good) < 8:
        return 0

    source = current.points[[match.queryIdx for match in good]]
    target = previous.points[[match.trainIdx for match in good]]
    homography, inliers = cv2.findHomography(source, target, cv2.RANSAC, 4.0)
    return int(np.count_nonzero(inliers)) if homography is not None and inliers is not None else 0


def same_spread(small_a: np.ndarray, small_b: np.ndarray, config: Config) -> bool:
    """二つの縮小画像が同じ見開きかを、左右の半分ごとの照合で確かめる。

    半分ずつ紙面の特徴を求めて照合し、両方が same_page_min_inliers の半分以上なら同じ見開きとする。
    片側に紙面がほとんどない（単ページなど）ときは、もう一方も同じ側の紙面が 5% 未満なら、その側は省く。
    ただし、少なくとも一方の側を実際に照合して通らなければ、同じ見開きとは判定しない。
    """
    orb = cv2.ORB_create(nfeatures=config.orb_features, fastThreshold=10)
    kernel = np.ones((15, 15), dtype=np.uint8)
    need = config.same_page_min_inliers // 2
    halves = []
    for small in (small_a, small_b):
        _, gray, paper = frame_features(small, config)
        center = gray.shape[1] // 2
        sides = []
        for lo, hi in ((0, center), (center, gray.shape[1])):
            part = np.zeros_like(paper)
            part[:, lo:hi] = paper[:, lo:hi]
            frac = float(np.count_nonzero(part)) / max(1, gray.shape[0] * (hi - lo))
            sides.append((_describe_page(gray, part, orb, kernel), frac))
        halves.append(sides)
    matched = False
    for (page_a, frac_a), (page_b, frac_b) in zip(*halves):
        if frac_a < 0.05 or frac_b < 0.05:
            if frac_a < 0.05 and frac_b < 0.05:
                continue
            return False
        if match_features(page_a, page_b) < need:
            return False
        matched = True
    return matched


class Detector:
    def __init__(self, config: Config, improve: bool = True):
        if config.dedupe_window < 1:
            raise ValueError("dedupe_window は 1 以上で指定してください")
        if config.ledger_candidates < 0:
            raise ValueError("ledger_candidates は 0 以上で指定してください")
        if config.improve_max < 0:
            raise ValueError("improve_max は 0 以上で指定してください")
        if config.initial_feature_wait_s < 0:
            raise ValueError("initial_feature_wait_s は 0 以上で指定してください")
        self.config = config
        self.improve = improve
        self.moved_since_capture = False
        self._previous_blur: np.ndarray | None = None
        self._previous_mean = 0.0
        self._still_since: float | None = None
        self._page_match: tuple[int, str | None] | None = None
        self._captures: list[tuple[float, str | None, PageFeatures]] = []
        self._named_captures: dict[str, PageFeatures] = {}
        self._known: dict[str, PageFeatures] = {}
        self._candidate_names: list[str] = []
        self._candidate_since: dict[str, float] = {}
        self._candidate_count: Counter[str] = Counter()
        self._needs_better: dict[str, bool] = {}
        self._orb = cv2.ORB_create(nfeatures=config.orb_features, fastThreshold=10)
        self._orb_mask_kernel = np.ones((15, 15), dtype=np.uint8)
        self._matcher = cv2.BFMatcher(cv2.NORM_HAMMING)

    def bind_last(self, name: str) -> None:
        """直前の撮影に番号を付ける。"""
        t, old, features = self._captures[-1]
        if old is not None:
            self.rebind(old, name)
        else:
            self._captures[-1] = t, name, features
            self._named_captures[name] = features
            self._candidate_since[name] = t

    def rebind(self, old: str, new: str) -> None:
        """撮影の番号が変わったときに、照合と候補の記録も付け替える。"""
        if old == new or old not in self._named_captures:
            return
        for index, (t, name, features) in enumerate(self._captures):
            if name == old:
                self._captures[index] = t, new, features
        for entries in (
            self._named_captures, self._candidate_since,
            self._candidate_count, self._needs_better,
        ):
            if old in entries:
                entries[new] = entries.pop(old)
        if old not in self._known:
            self._candidate_names = [new if name == old else name for name in self._candidate_names]
        if self._page_match is not None and self._page_match[1] == old:
            self._page_match = self._page_match[0], new

    def add_known(self, name: str, features: PageFeatures) -> str | None:
        """以前の撮影の特徴を登録し、照合候補にない古い登録から捨てる。"""
        self._known.pop(name, None)
        self._known[name] = features
        if len(self._known) > 64:
            candidates = set(self._candidate_names)
            discarded = next(
                (name for name in self._known if name not in candidates), next(iter(self._known)),
            )
            del self._known[discarded]
            return discarded
        return None

    def replace_features(self, name: str, features: PageFeatures) -> None:
        """置き換えた画像の特徴を、登録済みの照合先に反映する。"""
        if name in self._named_captures:
            self._named_captures[name] = features
            for index, (t, shot, _) in enumerate(self._captures):
                if shot == name:
                    self._captures[index] = t, name, features
                    break
        if name in self._known:
            self._known[name] = features

    def set_candidates(self, names: list[str]) -> None:
        """台帳で選んだ照合先を近い順に受け取る。"""
        self._candidate_names = list(names)

    def set_needs_better(self, name: str, flag: bool) -> None:
        """いまの画像の点数に応じて、その撮影の次の候補の間隔を選ぶ。"""
        self._needs_better[name] = flag

    def _motion(self, gray: np.ndarray) -> float:
        blur = cv2.GaussianBlur(gray, (5, 5), 0)
        mean = cv2.mean(blur)[0]
        motion = 0.0
        if self._previous_blur is not None:
            diff = cv2.addWeighted(
                blur, 1, self._previous_blur, -1, self._previous_mean - mean,
                dtype=cv2.CV_32F,
            )
            changed = cv2.compare(cv2.absdiff(diff, 0), self.config.motion_pixel_diff, cv2.CMP_GT)
            motion = cv2.countNonZero(changed) / gray.size
        self._previous_blur = blur
        self._previous_mean = mean
        return motion

    def _describe_page(self, gray: np.ndarray, paper: np.ndarray) -> PageFeatures:
        return _describe_page(gray, paper, self._orb, self._orb_mask_kernel)

    def _match_pages(self, current: PageFeatures, previous: PageFeatures) -> int:
        return match_features(current, previous, self._matcher)

    def _extra_pages(self, first_recent: int, seen: set[str]) -> Iterator[tuple[str | None, PageFeatures]]:
        for name in self._candidate_names:
            if name in seen:
                continue
            page = self._named_captures.get(name, self._known.get(name))
            if page is not None:
                seen.add(name)
                yield name, page
        for index in range(first_recent - 1, -1, -1):
            _, name, page = self._captures[index]
            if name is None:
                yield name, page
            elif name not in seen:
                seen.add(name)
                yield name, page

    def _find_page_match(self, current: PageFeatures, features: dict[str, float]) -> tuple[int, str | None]:
        best, match, checked = -1, None, 0
        first_recent = max(0, len(self._captures) - self.config.dedupe_window)
        recent = self._captures[first_recent:]
        for _, name, page in reversed(recent):
            inliers = self._match_pages(current, page)
            checked += 1
            if inliers > best:
                best, match = inliers, name
        if best < self.config.same_page_min_inliers:
            seen = {name for _, name, _ in recent if name is not None}
            for name, page in islice(self._extra_pages(first_recent, seen), self.config.ledger_candidates):
                inliers = self._match_pages(current, page)
                checked += 1
                if inliers > best:
                    best, match = inliers, name
                if best >= self.config.same_page_min_inliers:
                    break
        if checked:
            features["page_match"] = best
            features["match_checked"] = checked
        return best, match

    def _improve_candidate(self, name: str | None, t: float) -> str | None:
        if not self.improve or name is None:
            return None
        since = self._candidate_since.setdefault(name, t)
        if self._candidate_count[name] >= self.config.improve_max:
            return None
        interval = self.config.improve_retry_s if self._needs_better.get(name) else self.config.improve_interval_s
        if t < since + interval:
            return None
        self._candidate_since[name] = t
        self._candidate_count[name] += 1
        return name

    def update(self, t: float, small_bgr: np.ndarray) -> Decision:
        config = self.config
        features, gray, paper = frame_features(small_bgr, config)
        features["motion"] = self._motion(gray)
        features["page_match"] = -1
        features["match_checked"] = -1

        if features["brightness"] < config.dark_max:
            state, warnings = "dark", ["dark"]
        elif features["book_area"] < config.book_area_min or features["book_fill"] < config.book_fill_min:
            state, warnings = "no_book", []
        elif features["book_sides"] > config.book_sides_max:
            state, warnings = "no_book", ["edge"]
        elif features["motion"] > config.motion_max:
            state, warnings = "moving", []
        elif features["hand_frac"] > config.hand_max:
            state, warnings = "hand", ["hand"]
        else:
            return self._still_decision(t, features, gray, paper)
        if state in ("dark", "no_book", "moving"):
            self.moved_since_capture = True
        self._still_since = None
        self._page_match = None
        return Decision(state, False, warnings, features)

    def _still_decision(
        self, t: float, features: dict[str, float], gray: np.ndarray, paper: np.ndarray
    ) -> Decision:
        if self._still_since is None:
            self._still_since = t
        if t < self._still_since + self.config.still_s:
            return Decision("settling", False, [], features)
        current = None
        if self._captures:
            last_t, last_name, _ = self._captures[-1]
            if not self.moved_since_capture:
                return Decision(
                    "captured", False, [], features, match=last_name,
                    candidate=self._improve_candidate(last_name, t),
                )
        if self._captures or (self.config.ledger_candidates and self._known and self._candidate_names):
            if self._page_match is None:
                current = self._describe_page(gray, paper)
                # 同じ静止の間は判定だけに使い、録画には照合したフレームで記録する。
                self._page_match = self._find_page_match(current, features)
            inliers, name = self._page_match
            if inliers >= self.config.same_page_min_inliers:
                return Decision(
                    "same_page", False, [], features, match=name,
                    candidate=self._improve_candidate(name, t),
                )
        if self._captures and t < last_t + self.config.min_interval_s:
            return Decision("settling", False, [], features)
        if current is None:
            current = self._describe_page(gray, paper)
        self._captures.append((t, None, current))
        self.moved_since_capture = False
        return Decision("captured", True, [], features)

    def undo_last(self) -> None:
        if self._captures:
            _, name, _ = self._captures.pop()
            if name is not None:
                self._named_captures.pop(name, None)
                self._known.pop(name, None)
                self._candidate_since.pop(name, None)
                self._candidate_count.pop(name, None)
                self._needs_better.pop(name, None)
                self._candidate_names = [candidate for candidate in self._candidate_names if candidate != name]
            self._still_since = None
        self._page_match = None
        self.moved_since_capture = True


def _read_frame(path: Path) -> np.ndarray:
    # Windows の日本語パスでも JPEG を読み込めるようにする。
    frame = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError("録画フレームを復号できませんでした")
    return frame


def replay(rec: Path, config_path: Path | None = None) -> dict:
    """録画から判定を再生する。

    撮影中と同じく、撮影と置き換えの点数で候補の間隔を切り替え、置き換えた候補の特徴で照合する。
    台帳の候補（set_candidates）と以前の撮影の回の特徴（add_known）は録画にないので使わない。
    ぼけの記録がなければ縮小画像で測るため、元の解像度での値とは異なる。
    quality、candidates、matches、replacements の shot は再生内の連番にする。
    置き換えは撮影中と同じく、候補が現在の画像と見開き全体で一致するときだけ行う。
    candidates_rejected は、点数が improve_margin を超えて改善したが、見開き全体の照合に通らなかった候補だけを数える。
    録画と再生が同じフレームで新規に撮影し、そのフレームの quality イベントに撮影番号があるときだけ
    recorded_shot に入れ、それ以外（候補のフレームなど）は null にする。
    """
    if config_path is not None and not config_path.is_file():
        raise FileNotFoundError(config_path)
    detector = Detector(load_config(rec / "config.json" if config_path is None else config_path))
    with (rec / "frames.jsonl").open(encoding="utf-8") as log:
        records = [json.loads(line) for line in log]
    # 旧形式は時刻順。イベントを含む録画はフレームと操作の書き込み順で再生する。
    if not any("event" in row for row in records):
        records.sort(key=lambda row: row["t"])
    recorded_blur = {row["i"]: row["blur"] for row in records if row.get("event") == "quality"}
    recorded_shot_by_frame = {}
    for row in records:
        if row.get("event") == "quality" and "shot" in row and "i" in row:
            recorded_shot_by_frame.setdefault(row["i"], row["shot"])

    captures = []
    active_shots: list[str] = []
    candidates = []
    matches = []
    quality = []
    replacements = []
    current_quality: dict[str, dict] = {}
    # 照合に使う現在の画像は、縮小画像を持たず録画のファイル名だけ覚えて、必要なときに読み直す。
    current_file: dict[str, str] = {}
    keep_files = detector.config.improve_max > 0
    rejected = 0
    replay_to_recorded: dict[str, str] = {}
    recorded_captures = []
    retakes = 0
    states: Counter[str] = Counter()
    features: dict[str, list[float]] = {"page_match": [], "match_checked": []}

    def stamp_recorded(shot_name: str | None = None) -> None:
        for group in (quality, candidates, matches, replacements):
            for item in group:
                if "recorded_shot" in item:
                    continue
                if shot_name is not None and item["shot"] != shot_name:
                    continue
                item["recorded_shot"] = replay_to_recorded.get(item["shot"])

    for row in records:
        if "event" in row:
            if row["event"] == "retake":
                detector.undo_last()
                if active_shots:
                    removed = active_shots.pop()
                    current_quality.pop(removed)
                    current_file.pop(removed, None)
                    # 取り消した連番は次の撮影で再利用される。対応はここで確定し、推測で引き継がない。
                    stamp_recorded(removed)
                    replay_to_recorded.pop(removed, None)
                retakes += 1
            continue
        index, t, filename = row["i"], row["t"], row["file"]
        if Path(filename).name != filename:
            raise ValueError("録画フレームにはファイル名を指定してください")
        frame = _read_frame(rec / filename)
        decision = detector.update(t, frame)
        shot = decision.candidate
        if decision.capture:
            captures.append({"i": index, "t": t})
            shot = f"{len(active_shots) + 1:04d}"
            detector.bind_last(shot)
            active_shots.append(shot)
        elif shot is not None:
            candidates.append({"i": index, "t": t, "shot": shot})
        # 録画と再生の両方が同じフレームで新規に撮影したときだけ対応づける。候補のフレームからは作らない。
        if decision.capture and row["capture"] and shot not in replay_to_recorded:
            recorded_shot = recorded_shot_by_frame.get(index)
            if recorded_shot is not None:
                replay_to_recorded[shot] = recorded_shot
        latest = active_shots[-1] if active_shots else None
        if decision.state == "same_page" and decision.match is not None and decision.match != latest:
            matches.append({"i": index, "t": t, "shot": decision.match})
        if shot is not None:
            if index in recorded_blur:
                blur, source = recorded_blur[index], "recorded"
            else:
                # 縮小フレームで測ったぼけは元の解像度での値とは異なる。
                blur, source = blur_score(frame), "small"
            measured = shot_quality(blur, decision.features, detector.config)
            quality.append({"i": index, "t": t, "shot": shot, "blur_source": source, **measured})
            # 候補を見送った場合は、現在の画像の画質と再試行間隔を保つ。
            if decision.capture:
                current_quality[shot] = measured
                if keep_files:
                    current_file[shot] = filename
                detector.set_needs_better(shot, not measured["good"])
            elif better(measured, current_quality[shot], detector.config):
                if same_spread(frame, _read_frame(rec / current_file[shot]), detector.config):
                    replacements.append({
                        "i": index, "shot": shot, "from": current_quality[shot]["score"], "to": measured["score"],
                    })
                    current_quality[shot] = measured
                    current_file[shot] = filename
                    detector.set_needs_better(shot, not measured["good"])
                    detector.replace_features(shot, describe_page(frame, detector.config))
                else:
                    # 撮影中と同じく、見開き全体で一致しない候補は使わない。
                    rejected += 1
        if row["capture"]:
            recorded_captures.append(index)
        states[decision.state] += 1
        for name, value in decision.features.items():
            if name in ("page_match", "match_checked") and value == -1:
                continue
            features.setdefault(name, []).append(value)

    stamp_recorded()
    replay_indices = {shot["i"] for shot in captures}
    recorded_indices = set(recorded_captures)
    return {
        "frames": sum(states.values()),
        "retakes": retakes,
        "captures": captures,
        "candidates": candidates,
        "matches": matches,
        "quality": quality,
        "replacements": replacements,
        "candidates_rejected": rejected,
        "recorded_captures": recorded_captures,
        "only_replay": sorted(replay_indices - recorded_indices),
        "only_recorded": sorted(recorded_indices - replay_indices),
        "states": dict(states),
        "features": {
            name: {"min": min(values), "median": median(values), "max": max(values)} if values else None
            for name, values in features.items()
        },
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="めくり検知の録画を再生する")
    commands = parser.add_subparsers(dest="command", required=True)
    replay_parser = commands.add_parser("replay", help="録画フレームを判定し、結果を比較する")
    replay_parser.add_argument("--rec", required=True, type=Path, help="録画フォルダ")
    replay_parser.add_argument("--config", type=Path, help="設定ファイル（既定は録画内の config.json）")
    args = parser.parse_args(argv)
    try:
        summary = replay(args.rec, args.config)
    except OSError:
        error = "設定または録画ファイルを読み込めませんでした"
    except (KeyError, TypeError, ValueError, OverflowError, cv2.error):
        error = "設定または録画の形式が正しくありません"
    else:
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        return 0
    print(json.dumps({"error": error}, ensure_ascii=False, indent=2), flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
