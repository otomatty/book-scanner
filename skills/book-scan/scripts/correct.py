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
import time
from pathlib import Path

import cv2
import numpy as np

BOOK_ID_RE = re.compile(r"[0-9A-Za-z_-]+")
SHOT_ID_RE = re.compile(r"[0-9]{4}")
# find_page_regions やマスクなど、切り出し処理を変更したら上げる。
CROP_VERSION = 5
# 手は紙より小さいため、明部に肌色が多ければ紙の色とみなす。
MAX_BRIGHT_SKIN_FRACTION = 0.4
# 紙の高さや幅の大半にわたる肌色は、端から入る手より黄ばみと考えられる。
MIN_YELLOWED_SPAN_FRACTION = 0.6


def find_page_regions(img: np.ndarray) -> dict:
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
        return {"paper": paper, "gutter": None, "pages": [{"id_suffix": "", "box": [x0, y0, x1, y1]}]}
    gutter = _gutter_x(_to_gray(img), x0, y0, x1, y1)
    return {
        "paper": paper,
        "gutter": gutter,
        "pages": [
            {"id_suffix": "L", "box": [x0, y0, gutter, y1]},
            {"id_suffix": "R", "box": [gutter, y0, x1, y1]},
        ],
    }


def _paper_bounds(small: np.ndarray) -> tuple[int, int, int, int]:
    if small.ndim == 2:
        value = small
        skin = None
    else:
        hsv = cv2.cvtColor(small[:, :, :3], cv2.COLOR_BGR2HSV)
        hue, saturation, value = cv2.split(hsv)
        skin = ((hue <= 20) | (hue >= 165)) & (saturation >= 40) & (saturation <= 180)
    _, bright = cv2.threshold(value, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    mask = bright
    if skin is not None and (
        np.count_nonzero(skin & (bright != 0)) <= MAX_BRIGHT_SKIN_FRACTION * np.count_nonzero(bright)
    ):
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
        mask = np.where(remove_skin[labels], 0, bright).astype(np.uint8)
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


def parse_pages(spec: str) -> list[int]:
    found: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty")
        if "-" in part:
            left, right = part.split("-", 1)
            if not left.strip() or not right.strip():
                raise ValueError("range")
            start, end = int(left), int(right)
            if not (1 <= start <= 9999 and 1 <= end <= 9999):
                raise ValueError("range")
            if start > end:
                raise ValueError("order")
            found.extend(range(start, end + 1))
        else:
            found.append(int(part))
    pages: list[int] = []
    seen: set[int] = set()
    for number in found:
        if number < 1 or number > 9999:
            raise ValueError("range")
        if number in seen:
            continue
        seen.add(number)
        pages.append(number)
    if not pages:
        raise ValueError("empty")
    return pages


def resolve_books_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    env = os.environ.get("BOOK_SCAN_DIR")
    if env:
        return Path(env)
    return Path("books")


def emit_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False, indent=2), flush=True)
    return 1


def safe_message(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    if re.search(r"[A-Za-z]:[\\/]|\\\\|/[^\s]", text):
        return type(exc).__name__
    return text


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="撮影画像から紙面を切り出す")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR または ./books）")
    parser.add_argument("--force", action="store_true", help="既にあるページも作り直す")
    parser.add_argument("--pages", help="対象の撮影番号（例 1-3,5）")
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


def prepare_crops(raw_path: Path) -> tuple[dict, dict[str, list[int]], dict[str, bytes]]:
    data = np.fromfile(raw_path, dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    if image is None:
        raise ValueError("画像を読めませんでした")
    regions = find_page_regions(image)
    entries = []
    sizes = {}
    pending = {}
    for region in regions["pages"]:
        page_id = raw_path.stem + region["id_suffix"]
        x0, y0, x1, y1 = region["box"]
        entries.append({"id": page_id, "box": region["box"]})
        crop = image[y0:y1, x0:x1]
        ok, encoded = cv2.imencode(".png", crop, [cv2.IMWRITE_PNG_COMPRESSION, 3])
        if not ok:
            raise ValueError(f"{page_id} を PNG に符号化できませんでした")
        pending[f"{page_id}.png"] = encoded.tobytes()
        sizes[page_id] = [x1 - x0, y1 - y0]

    meta = {"paper": regions["paper"], "gutter": regions["gutter"], "pages": entries}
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
    stem: str, pages_dir: Path, metadata: object, source: dict[str, int | str],
) -> list[str]:
    if (
        not isinstance(metadata, dict)
        or metadata.get("complete") is not True
        or metadata.get("source") != source
        or metadata.get("crop_version") != CROP_VERSION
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


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = resolve_books_dir(args.books_dir) / args.book
    raw_dir = book / "raw"
    if not raw_dir.is_dir():
        return emit_error(f"{args.book}/raw がありません")
    try:
        numbers = parse_pages(args.pages) if args.pages is not None else None
    except ValueError:
        return emit_error("pages の指定を解釈できません")

    if numbers is None:
        shots = sorted(
            path for path in raw_dir.glob("*.jpg")
            if SHOT_ID_RE.fullmatch(path.stem) and path.is_file()
        )
    else:
        shots = [raw_dir / f"{number:04d}.jpg" for number in sorted(numbers)]
    if not shots:
        return emit_error(f"{args.book}/raw に撮影画像がありません")

    pages_dir = book / "pages"
    meta_path = pages_dir / "pages.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    if not isinstance(metadata, dict):
        return emit_error(f"{args.book}/pages/pages.json の形式が不正です")
    pages_dir.mkdir(exist_ok=True)
    sizes: dict[str, list[int]] = {}
    skipped: list[str] = []
    failed: list[str] = []
    notes: list[str] = []
    for raw_path in shots:
        try:
            stem = raw_path.stem
            initial_stat = source_stat(raw_path)
            source = source_fingerprint(raw_path)
            if not args.force:
                page_ids = existing_page_ids(stem, pages_dir, metadata.get(stem), source)
                if page_ids:
                    skipped.extend(page_ids)
                    continue
            meta, shot_sizes, pending = prepare_crops(raw_path)
            metadata[stem] = {**meta, "source": source, "crop_version": CROP_VERSION, "complete": False}
            write_metadata(meta_path, metadata)
            write_crops(stem, pages_dir, pending)
            if source_stat(raw_path) != initial_stat:
                raise ValueError("切り出し中に撮影画像が変更されました")
            completed = {**metadata, stem: {**metadata[stem], "complete": True}}
            write_metadata(meta_path, completed)
            metadata = completed
        except (OSError, ValueError, cv2.error) as exc:
            failed.append(raw_path.stem)
            notes.append(f"{args.book}/raw/{raw_path.name} の切り出しに失敗しました（{safe_message(exc)}）")
            continue
        sizes.update(shot_sizes)
    summary = {
        "pages": list(sizes),
        "skipped": skipped,
        "failed": failed,
        "notes": notes,
        "elapsed_s": round(time.perf_counter() - started, 3),
        "sizes": sizes,
    }
    if failed:
        summary["error"] = "切り出しに失敗した撮影画像があります"
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return int(bool(failed))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = parse_args(argv)
    if BOOK_ID_RE.fullmatch(args.book) is None:
        return emit_error("book は英数字、ハイフン、アンダースコアだけ使えます")
    try:
        return run(args)
    except Exception as exc:
        return emit_error(safe_message(exc))


if __name__ == "__main__":
    sys.exit(main())
