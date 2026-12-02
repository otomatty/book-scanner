# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "cv2-enumerate-cameras",
# ]
# ///
"""ページを 1 枚ずつ撮って books/<id>/raw/ に保存する。"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# MSMF で開くのに数十秒かかるのを避ける（cv2 の import より前に必要）
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")

import cv2  # noqa: E402
import numpy as np  # noqa: E402

WIDTH, HEIGHT = 4912, 3680
CAMERA_NAME = "Document"
_BOOK_ID = re.compile(r"[0-9A-Za-z_-]+")


def find_camera_index(name: str = CAMERA_NAME) -> int:
    from cv2_enumerate_cameras import enumerate_cameras

    cams = list(enumerate_cameras(cv2.CAP_MSMF))
    for cam in cams:
        if name.lower() in (cam.name or "").lower():
            return cam.index
    found = [cam.name or str(cam.index) for cam in cams]
    raise RuntimeError(f"名前に {name!r} を含むカメラがありません。見つかったカメラ: {found}")


class Camera:
    def __init__(self, name: str = CAMERA_NAME, width: int = WIDTH, height: int = HEIGHT):
        self.name = name
        self.width = width
        self.height = height
        self.settled = False
        self._cap: cv2.VideoCapture | None = None

    def __enter__(self) -> Camera:
        index = find_camera_index(self.name)
        cap = cv2.VideoCapture(index, cv2.CAP_MSMF)
        try:
            if not cap.isOpened():
                raise RuntimeError(f"カメラを開けませんでした（番号 {index}）")
            fourcc = cv2.VideoWriter_fourcc(*"MJPG")
            cap.set(cv2.CAP_PROP_FOURCC, fourcc)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            cap.set(cv2.CAP_PROP_FOURCC, fourcc)
            self._cap = cap
            frame = self.read()
            h, w = frame.shape[:2]
            if (w, h) != (self.width, self.height):
                raise RuntimeError(
                    f"フレームの寸法が要求と違います（要求 {self.width}x{self.height}、実際 {w}x{h}）"
                )
        except Exception:
            cap.release()
            self._cap = None
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    def release(self) -> None:
        cap = self._cap
        self._cap = None
        if cap is not None:
            cap.release()

    def read(self) -> np.ndarray:
        if self._cap is None:
            raise RuntimeError("カメラが開いていません")
        try:
            ok, frame = self._cap.read()
        except cv2.error:
            raise RuntimeError("フレームを読めませんでした") from None
        if not ok or frame is None or frame.size == 0:
            raise RuntimeError("フレームを読めませんでした")
        return frame

    def frames(self):
        while True:
            yield time.monotonic(), self.read()

    def wait_until_settled(self, timeout: float = 15.0) -> float:
        self.settled = False
        started = time.perf_counter()
        values: list[float] = []
        while True:
            frame = self.read()
            values.append(float(frame[::8, ::8].mean()))
            elapsed = time.perf_counter() - started
            if is_settled(values):
                self.settled = True
                return elapsed
            if elapsed >= timeout:
                return elapsed


def is_settled(
    values: list[float], window: int = 8, tol: float = 1.0, min_level: float = 20.0
) -> bool:
    if len(values) < window:
        return False
    recent = values[-window:]
    low = min(recent)
    return low >= min_level and max(recent) - low < tol


@contextmanager
def book_lock(book_dir: Path):
    book_dir.mkdir(parents=True, exist_ok=True)
    path = book_dir / "scan.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise RuntimeError(
            "この本は別の撮影（scan.py または capture.py）で使用中です（scan.lock）。"
            "撮影がすべて終了してもロックが残っている場合は、本のフォルダ内の scan.lock を削除してください。"
        ) from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as lock:
            lock.write(json.dumps({
                "pid": os.getpid(), "started_at": datetime.now().astimezone().isoformat(),
            }) + "\n")
        yield
    finally:
        path.unlink(missing_ok=True)


def publish_no_overwrite(temporary: Path, destination: Path) -> None:
    try:
        os.link(temporary, destination)
    except FileExistsError:
        raise
    except OSError:
        output = open(destination, "xb")
        try:
            with output, temporary.open("rb") as source:
                shutil.copyfileobj(source, output)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
    temporary.unlink()


def next_index(raw_dir: Path) -> int:
    highest = 0
    if raw_dir.exists():
        for path in raw_dir.iterdir():
            if path.is_file() and path.suffix == ".jpg" and len(path.stem) == 4 and path.stem.isdigit():
                highest = max(highest, int(path.stem))
    return highest + 1


def save_jpeg(frame, path: Path, quality: int = 95) -> int:
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("JPEG に符号化できませんでした")
    data = buf.tobytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return len(data)


def capture_one(cam: Camera, raw_dir: Path) -> dict:
    started = time.perf_counter()
    frame = cam.read()
    read_ms = (time.perf_counter() - started) * 1000
    height, width = frame.shape[:2]
    path = raw_dir / f"{next_index(raw_dir):04d}.jpg"
    started = time.perf_counter()
    raw_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(suffix=".tmp", dir=raw_dir)
    os.close(fd)
    temporary = Path(name)
    try:
        nbytes = save_jpeg(frame, temporary)
        try:
            publish_no_overwrite(temporary, path)
        except FileExistsError:
            raise RuntimeError(f"撮影画像 {path.name} は既に存在します") from None
    finally:
        temporary.unlink(missing_ok=True)
    save_ms = (time.perf_counter() - started) * 1000
    return {
        "file": path.name,
        "width": width,
        "height": height,
        "bytes": nbytes,
        "read_ms": round(read_ms, 1),
        "save_ms": round(save_ms, 1),
    }


def resolve_books_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    env = os.environ.get("BOOK_SCAN_DIR")
    if env:
        return Path(env)
    return Path("books")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="本のページを 1 枚ずつ撮影して保存する")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument(
        "--books-dir",
        help="保存先の親フォルダ（既定: 環境変数 BOOK_SCAN_DIR、なければ ./books）",
    )
    parser.add_argument("--count", type=int, default=1, help="撮る枚数（既定 1）")
    parser.add_argument("--interval", type=float, default=0, help="2 枚目以降の間隔（秒、既定 0）")
    return parser.parse_args(argv)


def emit_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False, indent=2), flush=True)
    return 1


def safe_message(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    if re.search(r"[A-Za-z]:\\|\\\\|^/", text):
        return type(exc).__name__
    return text


def run(args: argparse.Namespace) -> int:
    book_dir = resolve_books_dir(args.books_dir) / args.book
    with book_lock(book_dir):
        return _run_locked(args, book_dir)


def _run_locked(args: argparse.Namespace, book_dir: Path) -> int:
    raw_dir = book_dir / "raw"
    total_started = time.perf_counter()
    open_started = time.perf_counter()
    with Camera() as cam:
        open_s = time.perf_counter() - open_started
        settle_s = cam.wait_until_settled()
        settled = cam.settled
        shots = []
        for i in range(args.count):
            if i and args.interval > 0:
                time.sleep(args.interval)
            shots.append(capture_one(cam, raw_dir))
    record = {
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "open_s": round(open_s, 3),
        "settle_s": round(settle_s, 3),
        "settled": settled,
        "shots": shots,
        "total_s": round(time.perf_counter() - total_started, 3),
    }
    log_path = book_dir / "capture_log.jsonl"
    with log_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(json.dumps(record, ensure_ascii=False, indent=2), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = parse_args(argv)
    if _BOOK_ID.fullmatch(args.book) is None:
        return emit_error("book は英数字、ハイフン、アンダースコアだけ使えます")
    try:
        return run(args)
    except Exception as exc:
        return emit_error(safe_message(exc))


if __name__ == "__main__":
    sys.exit(main())
