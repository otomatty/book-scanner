# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""切り出したページを NDLOCR-Lite で認識して行の情報を保存する。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BOOK_ID_RE = re.compile(r"[0-9A-Za-z_-]+")
PAGE_ID_RE = re.compile(r"[0-9]{4}[LR]?")


def convert_ndlocr(raw: dict, page_id: str, width: int, height: int) -> dict:
    contents = raw["contents"]
    if not isinstance(contents, list) or width <= 0 or height <= 0:
        raise ValueError("NDLOCR-Lite の出力形式が不正です")
    lines = []
    for block, entries in enumerate(contents):
        if not isinstance(entries, list):
            raise ValueError("NDLOCR-Lite の行の配列が不正です")
        for entry in entries:
            points = entry["boundingBox"]
            if not isinstance(points, list) or not points or any(
                not isinstance(point, list) or len(point) != 2 for point in points
            ):
                raise ValueError("NDLOCR-Lite の矩形座標が不正です")
            xs, ys = zip(*points)
            order = len(lines)
            lines.append({
                "id": f"l{order}",
                "block": block,
                "order": order,
                "text": entry["text"],
                "box": [int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))],
                "confidence": entry["confidence"],
                "vertical": entry["isVertical"] == "true",
                "class_index": entry["class_index"],
            })
    return {
        "page": page_id,
        "image": f"pages/{page_id}.png",
        "width": width,
        "height": height,
        "engine": "ndlocr-lite",
        "lines": lines,
        "text": "\n".join(line["text"] for line in lines),
    }


def resolve_books_dir(arg: str | None) -> Path:
    return Path(arg or os.environ.get("BOOK_SCAN_DIR") or "books")


def emit_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False, indent=2), flush=True)
    return 1


def safe_message(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    if re.search(r"[A-Za-z]:[\\/]|\\\\|/[^\s]", text):
        return type(exc).__name__
    return text


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ページ画像を NDLOCR-Lite で認識する")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR または ./books）")
    parser.add_argument("--force", action="store_true", help="既にある認識結果も作り直す")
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


def layout_matches(path: Path, source: dict[str, int | str]) -> bool:
    try:
        layout = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(layout, dict) or not isinstance(layout.get("lines"), list):
        return False
    recorded = layout.get("source")
    if (not isinstance(recorded, dict)
            or type(recorded.get("bytes")) is not int
            or not isinstance(recorded.get("sha256"), str)
            or recorded != source):
        return False
    for line in layout["lines"]:
        if (not isinstance(line, dict)
                or not isinstance(line.get("id"), str)
                or not isinstance(line.get("text"), str)
                or not isinstance(line.get("box"), list)
                or len(line["box"]) != 4
                or any(type(coord) is not int for coord in line["box"])
                or type(line.get("confidence")) not in (int, float)):
            return False
    return True


def save_page(page_id: str, output: Path, layout_dir: Path, source: dict[str, int | str]) -> dict:
    raw = json.loads((output / f"{page_id}.json").read_text(encoding="utf-8"))
    imginfo = raw["imginfo"]
    layout = convert_ndlocr(raw, page_id, int(imginfo["img_width"]), int(imginfo["img_height"]))
    layout["source"] = source
    lines = layout["lines"]
    mean_confidence = sum(line["confidence"] for line in lines) / len(lines) if lines else None
    archive_dir = layout_dir / "ndlocr"
    archive_dir.mkdir(parents=True, exist_ok=True)
    names = [f"{page_id}{suffix}" for suffix in (".json", ".txt", ".xml")]
    with tempfile.TemporaryDirectory(dir=layout_dir) as tmp:
        stage_dir = Path(tmp)
        staged = stage_dir / "layout.json"
        staged.write_text(json.dumps(layout, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for name in names:
            shutil.copyfile(output / name, stage_dir / name)
        for name in names:
            (stage_dir / name).replace(archive_dir / name)
        staged.replace(layout_dir / f"{page_id}.json")
    return {"lines": len(lines), "mean_confidence": mean_confidence}


def recognize(
    inputs: dict[Path, tuple[dict[str, int | str], tuple[int, int]]], layout_dir: Path, book_id: str,
    stats: dict, failed: list[str], notes: list[str],
) -> float:
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "in"
        output = Path(tmp) / "out"
        source.mkdir()
        output.mkdir()
        ready = {}
        for path, (fingerprint, initial_stat) in inputs.items():
            copied = source / path.name
            try:
                shutil.copyfile(path, copied)
                if source_stat(path) != initial_stat:
                    raise ValueError("コピー中にページ画像が変更されました")
                if source_fingerprint(copied) != fingerprint:
                    raise ValueError("コピーしたページ画像の内容が一致しません")
            except (OSError, ValueError) as exc:
                failed.append(path.stem)
                notes.append(f"{book_id}/pages/{path.name} をコピーできませんでした（{safe_message(exc)}）")
                copied.unlink(missing_ok=True)
            else:
                ready[path.stem] = fingerprint
        if not ready:
            return 0.0

        started = time.perf_counter()
        try:
            result = subprocess.run(
                [
                    "uvx", "--from", "ndlocr-lite", "ndlocr-lite",
                    "--sourcedir", str(source), "--output", str(output),
                ],
                capture_output=True,
                check=False,
            )
        except FileNotFoundError:
            failed.extend(ready)
            notes.append("uvx が見つからないため NDLOCR-Lite を起動できませんでした")
            return time.perf_counter() - started
        except OSError as exc:
            failed.extend(ready)
            notes.append(f"NDLOCR-Lite を起動できませんでした（{safe_message(exc)}）")
            return time.perf_counter() - started
        ndlocr_s = time.perf_counter() - started
        if result.returncode != 0:
            notes.append(f"NDLOCR-Lite が終了コード {result.returncode} で失敗しました")

        for page_id, fingerprint in ready.items():
            try:
                stats[page_id] = save_page(page_id, output, layout_dir, fingerprint)
            except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                failed.append(page_id)
                notes.append(f"{book_id}/layout/{page_id}.json を作れませんでした（{safe_message(exc)}）")
        return ndlocr_s


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = resolve_books_dir(args.books_dir) / args.book
    images = sorted(
        path for path in (book / "pages").glob("*.png")
        if PAGE_ID_RE.fullmatch(path.stem) and path.is_file()
    )
    if not images:
        return emit_error(f"{args.book}/pages にページ画像がありません")
    layout_dir = book / "layout"
    inputs = {}
    skipped = []
    failed: list[str] = []
    notes: list[str] = []
    for path in images:
        try:
            initial_stat = source_stat(path)
            fingerprint = source_fingerprint(path)
            if not args.force and layout_matches(layout_dir / f"{path.stem}.json", fingerprint):
                current_stat = source_stat(path)
                current_fingerprint = source_fingerprint(path)
                if current_stat == initial_stat and current_fingerprint == fingerprint:
                    skipped.append(path.stem)
                    continue
                initial_stat = current_stat
                fingerprint = current_fingerprint
        except OSError as exc:
            failed.append(path.stem)
            notes.append(f"{args.book}/pages/{path.name} の情報を読めませんでした（{safe_message(exc)}）")
            continue
        inputs[path] = fingerprint, initial_stat
    stats: dict = {}
    ndlocr_s = recognize(inputs, layout_dir, args.book, stats, failed, notes) if inputs else 0.0
    summary = {
        "pages": list(stats),
        "skipped": skipped,
        "failed": sorted(failed),
        "notes": notes,
        "elapsed_s": round(time.perf_counter() - started, 3),
        "ndlocr_s": round(ndlocr_s, 3),
        "stats": stats,
    }
    if failed:
        summary["error"] = "OCR の結果を保存できなかったページがあります"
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
