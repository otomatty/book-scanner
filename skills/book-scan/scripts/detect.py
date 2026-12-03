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
from dataclasses import dataclass, fields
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
        if type(field.default) is int:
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


@dataclass
class PageFeatures:
    points: np.ndarray
    descriptors: np.ndarray | None


class Detector:
    def __init__(self, config: Config):
        if config.dedupe_window < 1:
            raise ValueError("dedupe_window は 1 以上で指定してください")
        self.config = config
        self.moved_since_capture = False
        self._previous_blur: np.ndarray | None = None
        self._previous_mean = 0.0
        self._still_since: float | None = None
        self._page_match: int | None = None
        self._captures: list[tuple[float, PageFeatures]] = []
        self._orb = cv2.ORB_create(nfeatures=config.orb_features, fastThreshold=10)
        self._orb_mask_kernel = np.ones((15, 15), dtype=np.uint8)
        self._matcher = cv2.BFMatcher(cv2.NORM_HAMMING)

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

    def _paper_features(
        self, hsv: np.ndarray, gray: np.ndarray, paper: np.ndarray
    ) -> tuple[float, float]:
        config = self.config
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

    def _describe_page(self, gray: np.ndarray, paper: np.ndarray) -> PageFeatures:
        mask = cv2.dilate(paper, self._orb_mask_kernel)
        keypoints, descriptors = self._orb.detectAndCompute(gray, mask)
        points = np.array([keypoint.pt for keypoint in keypoints], dtype=np.float32).reshape(-1, 2)
        return PageFeatures(points, descriptors)

    def _match_pages(self, current: PageFeatures, previous: PageFeatures) -> int:
        if (
            len(current.points) < 8 or len(previous.points) < 8
            or current.descriptors is None or previous.descriptors is None
        ):
            return 0

        pairs = self._matcher.knnMatch(current.descriptors, previous.descriptors, k=2)
        good = [near for near, far in pairs if near.distance < 0.75 * far.distance]
        if len(good) < 8:
            return 0

        source = current.points[[match.queryIdx for match in good]]
        target = previous.points[[match.trainIdx for match in good]]
        homography, inliers = cv2.findHomography(source, target, cv2.RANSAC, 4.0)
        return int(np.count_nonzero(inliers)) if homography is not None and inliers is not None else 0

    def update(self, t: float, small_bgr: np.ndarray) -> Decision:
        config = self.config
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
            "motion": self._motion(gray),
            "hand_frac": 0.0,
            "sharpness": 0.0,
            "page_match": -1,
        }
        if paper_count:
            hand_frac, sharpness = self._paper_features(hsv, gray, paper)
            features["hand_frac"] = hand_frac
            features["sharpness"] = sharpness

        if features["brightness"] < config.dark_max:
            state, warnings = "dark", ["dark"]
        elif book_area < config.book_area_min or book_fill < config.book_fill_min:
            state, warnings = "no_book", []
        elif book_sides > config.book_sides_max:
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
            if not self.moved_since_capture:
                return Decision("captured", False, [], features)
            last_t, _ = self._captures[-1]
            if self._page_match is None:
                current = self._describe_page(gray, paper)
                recent = self._captures[-self.config.dedupe_window:]
                self._page_match = max(
                    self._match_pages(current, previous) for _, previous in reversed(recent)
                )
                # 同じ静止の間は判定だけに使い、録画には照合したフレームで記録する。
                features["page_match"] = self._page_match
            if self._page_match >= self.config.same_page_min_inliers:
                return Decision("same_page", False, [], features)
            if t < last_t + self.config.min_interval_s:
                return Decision("settling", False, [], features)
        if current is None:
            current = self._describe_page(gray, paper)
        self._captures.append((t, current))
        self.moved_since_capture = False
        return Decision("captured", True, [], features)

    def undo_last(self) -> None:
        if self._captures:
            self._captures.pop()
            self._still_since = None
        self._page_match = None
        self.moved_since_capture = True


def replay(rec: Path, config_path: Path | None = None) -> dict:
    if config_path is not None and not config_path.is_file():
        raise FileNotFoundError(config_path)
    detector = Detector(load_config(rec / "config.json" if config_path is None else config_path))
    with (rec / "frames.jsonl").open(encoding="utf-8") as log:
        records = [json.loads(line) for line in log]
    # 旧形式は時刻順。イベントを含む録画はフレームと操作の書き込み順で再生する。
    if not any("event" in row for row in records):
        records.sort(key=lambda row: row["t"])

    captures = []
    recorded_captures = []
    retakes = 0
    states: Counter[str] = Counter()
    features: dict[str, list[float]] = {"page_match": []}
    for row in records:
        if "event" in row:
            if row["event"] == "retake":
                detector.undo_last()
                retakes += 1
            continue
        index, t, filename = row["i"], row["t"], row["file"]
        if Path(filename).name != filename:
            raise ValueError("録画フレームにはファイル名を指定してください")
        # Windows の日本語パスでも JPEG を読み込めるようにする。
        buffer = np.frombuffer((rec / filename).read_bytes(), dtype=np.uint8)
        frame = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError("録画フレームを復号できませんでした")
        decision = detector.update(t, frame)
        if decision.capture:
            captures.append({"i": index, "t": t})
        if row["capture"]:
            recorded_captures.append(index)
        states[decision.state] += 1
        for name, value in decision.features.items():
            if name == "page_match" and value == -1:
                continue
            features.setdefault(name, []).append(value)

    replay_indices = {shot["i"] for shot in captures}
    recorded_indices = set(recorded_captures)
    return {
        "frames": sum(states.values()),
        "retakes": retakes,
        "captures": captures,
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
