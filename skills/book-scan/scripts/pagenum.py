# /// script
# requires-python = ">=3.11"
# dependencies = ["opencv-python", "numpy"]
# ///
"""撮影した紙面の上下からページ番号を読み、台帳に保存する。"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np

import cli
import correct
import ledger

BAND_FRACTION = 0.09
BAND_WIDTH = 720
SYSTEM = "あなたは本のページ番号（ノンブル）を読み取る担当です。画像に写っている文字だけを読み取ってください。"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["pages"],
    "properties": {
        "pages": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["side", "text", "position", "sure"],
                "properties": {
                    "side": {"type": "string", "enum": ["L", "R", ""]},
                    "text": {"type": "string"},
                    "position": {"type": "string", "enum": ["top", "bottom", "none"]},
                    "sure": {"type": "boolean"},
                },
            },
        },
    },
}
UNAVAILABLE_WARNING = "撮影時のページ番号の読み取りは使えません。処理のあと（process.py）で確かめます"


@dataclass
class Band:
    side: str
    position: str
    image: np.ndarray


def edge_bands(image: np.ndarray, guide: float | None = None) -> list[Band]:
    bands = []
    for page in correct.find_page_regions(image, guide)["pages"]:
        x0, y0, x1, y1 = page["box"]
        height = max(1, round((y1 - y0) * BAND_FRACTION))
        size = (BAND_WIDTH, max(1, round(height * BAND_WIDTH / (x1 - x0))))
        for position, start in (("top", y0), ("bottom", y1 - height)):
            crop = image[start:start + height, x0:x1]
            small = cv2.resize(crop, size, interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
            bands.append(Band(page["id_suffix"], position, gray))
    return bands


def encode_band(band: Band) -> bytes:
    ok, encoded = cv2.imencode(".jpg", band.image, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not ok:
        raise ValueError("ページの端を JPEG に変換できませんでした")
    return encoded.tobytes()


class Reader(Protocol):
    def read(self, bands: list[Band]) -> dict[str, dict]: ...


class ReaderUnavailable(Exception):
    """この撮影セッションでは読み取り役を使えない。"""


def _failed(reason: str) -> dict:
    return ledger.make_reading("failed", reason=reason)


class LlmReader:
    def __init__(
        self, *, usage_path: Path | None = None, effort: str | None = "low", max_output_tokens: int = 2048,
    ):
        self.usage_path = usage_path
        self.effort = effort
        self.max_output_tokens = max_output_tokens

    def read(self, bands: list[Band]) -> dict[str, dict]:
        try:
            import llm
        except ImportError as exc:
            raise ReaderUnavailable("撮影時のページ番号の読み取りは使えません（llm.py がありません）") from exc

        sides = list(dict.fromkeys(band.side for band in bands))
        images_order = "、".join(
            f"{band.side or '単ページ'} の{'上' if band.position == 'top' else '下'}" for band in bands
        )
        prompt = (
            f"画像は本のページの上端・下端の帯です。順番は「{images_order}」です。"
            "各ページのノンブル（ページ番号）の文字だけを書き写してください。"
            "柱（章名）、図番号、本文中の数字は書かないでください。ローマ数字はそのまま書いてください。"
            "ノンブルがなければ text は空文字、position は none にしてください。推測しないでください。"
            "単ページの場合の side は空文字です。"
        )
        try:
            result = llm.call_json(
                prompt=prompt, images=[encode_band(band) for band in bands], schema=SCHEMA,
                system=SYSTEM, purpose="pagenum", usage_path=self.usage_path, effort=self.effort,
                max_output_tokens=self.max_output_tokens, timeout_s=60.0,
            )
        except getattr(llm, "LlmUnavailable", ()) as exc:
            raise ReaderUnavailable(cli.safe_message(exc)) from exc
        except getattr(llm, "LlmRefused", ()):
            return {side: _failed("ページ番号の読み取りが拒否されました") for side in sides}
        except getattr(llm, "LlmError", ()):
            return {side: _failed("ページ番号の読み取りに失敗しました") for side in sides}

        readings = {}
        for page in result.data["pages"]:
            side = page["side"]
            if side not in sides:
                continue
            text, position, sure = page["text"], page["position"], page["sure"]
            if text:
                readings[side] = ledger.make_reading(
                    "ok", text=text, confidence=0.8 if sure else 0.4,
                    position=None if position == "none" else position,
                )
            else:
                readings[side] = ledger.make_reading("none", confidence=0.6 if sure else 0.3)
        return {side: readings.get(side) or _failed("対応するページの読み取り結果がありません") for side in sides}


def _read_capture(
    book_dir: Path, shot: str, reader: Reader | None,
) -> tuple[list[str], dict[str, dict], ReaderUnavailable | None]:
    if not correct.SHOT_ID_RE.fullmatch(shot):
        raise ValueError("撮影番号は 4 桁の数字で指定してください")
    raw = book_dir / "raw"
    try:
        data = np.fromfile(raw / f"{shot}.jpg", dtype=np.uint8)
        image = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
        if image is None:
            raise ValueError("画像を読めませんでした")
    except (OSError, ValueError, cv2.error):
        reason = "撮影画像を読めませんでした"
    else:
        try:
            guide = correct.guide_for(raw, shot)
            if reader is None:
                pages = correct.find_page_regions(image, guide)["pages"]
                return [page["id_suffix"] for page in pages], {}, None
            bands = edge_bands(image, guide)
            sides = list(dict.fromkeys(band.side for band in bands))
        except Exception:
            reason = "撮影画像からページの端を切り出せませんでした"
        else:
            try:
                readings = reader.read(bands)
                return sides, {
                    side: readings.get(side) or _failed("対応するページの読み取り結果がありません")
                    for side in sides
                }, None
            except ReaderUnavailable as exc:
                return sides, {}, exc
            except Exception:
                # 外部サービスの例外文には認証情報やパスが含まれることがある。
                return sides, {side: _failed("ページ番号の読み取りに失敗しました") for side in sides}, None
    entry = ledger.load(book_dir)["shots"].get(shot, {})
    sides = list(entry.get("sides", {})) or [""]
    return sides, {side: _failed(reason) for side in sides} if reader is not None else {}, None


def _record_capture(
    book_dir: Path, shot: str, sides: list[str], readings: dict[str, dict], *, session: str | None = None,
) -> dict:
    data = ledger.ensure_shot(book_dir, shot, sides, session=session)
    if readings:
        data = ledger.record_readings(book_dir, [
            (shot, side, "capture", reading) for side, reading in readings.items()
        ])
    return data


def read_shot(book_dir: Path, shot: str, reader: Reader) -> dict:
    started = time.perf_counter()
    sides, readings, unavailable = _read_capture(book_dir, shot, reader)
    _record_capture(book_dir, shot, sides, readings)
    if unavailable is not None:
        raise unavailable
    return {"shot": shot, "readings": readings, "elapsed_s": round(time.perf_counter() - started, 3)}


class PagenumWorker:
    def __init__(
        self, book_dir: Path, reader: Reader | None = None, *,
        on_update: Callable[[dict], None] | None = None,
        session: str | None = None,
    ):
        self.book_dir = book_dir
        self.reader = LlmReader(usage_path=book_dir / "usage.jsonl") if reader is None else reader
        self.on_update = on_update
        self.session = session
        self.unavailable: str | None = None
        self._changed = threading.Condition()
        # 撮り直しと読み取り結果の保存を直列化する。画像処理や通信中は保持しない。
        self._write_lock = threading.Lock()
        self._queue: deque[str] = deque()
        self._active: str | None = None
        self._discard_active = False
        self._failed: set[str] = set()
        self._closed = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def submit(self, shot: str) -> None:
        with self._changed:
            if not self._closed:
                self._queue.append(shot)
                self._changed.notify()

    def retake(self, shot: str) -> None:
        try:
            with self._write_lock:
                with self._changed:
                    self._queue = deque(queued for queued in self._queue if queued != shot)
                    if self._active == shot:
                        self._discard_active = True
                    self._failed.discard(shot)
                data = ledger.record_retake(self.book_dir, shot)
            if self.on_update is not None:
                self.on_update(data)
        except Exception:
            with self._changed:
                self._failed.add(shot)

    def status(self) -> dict:
        with self._changed:
            return {
                "pending": len(self._queue) + (self._active is not None),
                "unavailable": self.unavailable,
                "failed": sorted(self._failed),
            }

    def close(self, timeout: float) -> int:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        self._thread.join(timeout)
        return self.status()["pending"]

    def _run(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._queue or self._closed)
                if not self._queue:
                    return
                shot = self._active = self._queue.popleft()
                self._discard_active = False
                reader = self.reader if self.unavailable is None else None
            failed = False
            try:
                sides, readings, unavailable = _read_capture(self.book_dir, shot, reader)
                with self._write_lock:
                    with self._changed:
                        if unavailable is not None:
                            self.unavailable = cli.safe_message(unavailable)
                        if self._discard_active:
                            continue
                    data = _record_capture(self.book_dir, shot, sides, readings, session=self.session)
                failed = any(reading["status"] == "failed" for reading in readings.values())
                if self.on_update is not None:
                    self.on_update(data)
            except Exception:
                failed = True
            finally:
                with self._changed:
                    if not self._discard_active:
                        if failed:
                            self._failed.add(shot)
                        else:
                            self._failed.discard(shot)
                    self._active = None


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("pagenum", description="撮影画像のページ番号を読み、台帳に保存する")
    parser.add_argument("--book", required=True, help="本の ID")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR またはリポジトリ直下の books）")
    parser.add_argument("--shots", required=True, type=cli.page_numbers, help="撮影番号（例: 12,13）")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book_dir = cli.resolve_books_dir(args.books_dir) / args.book
    reader = LlmReader(usage_path=book_dir / "usage.jsonl")
    unavailable = None
    readings = {}
    failed = []
    for number in args.shots:
        shot = f"{number:04d}"
        sides, readings[shot], error = _read_capture(book_dir, shot, reader if unavailable is None else None)
        _record_capture(book_dir, shot, sides, readings[shot])
        if error is not None:
            unavailable = cli.safe_message(error)
        for side, reading in readings[shot].items():
            if reading["status"] == "failed":
                failed.append(cli.failure(shot + side, reading["reason"]))
    derived = ledger.load(book_dir)["derived"]
    warnings = derived["messages"]
    if unavailable is not None:
        warnings = [*warnings, UNAVAILABLE_WARNING]
    return cli.emit_summary(
        "pagenum", args.book, started, failed=failed, warnings=warnings, readings=readings, unavailable=unavailable,
        missing=derived["missing"], duplicates=derived["duplicates"], mismatches=derived["mismatches"],
    )


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli(
        "pagenum", argv, parse_args, run,
        failure_details={"readings": {}, "unavailable": None, "missing": [], "duplicates": [], "mismatches": []},
    )


if __name__ == "__main__":
    sys.exit(main())
