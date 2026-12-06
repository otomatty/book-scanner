# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "cv2-enumerate-cameras",
# ]
# ///
"""書画カメラの映像を読み続け、本のページを自動で撮る。"""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
from collections import Counter, deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli  # noqa: E402
import capture  # noqa: E402
import cv2  # noqa: E402
import detect  # noqa: E402
import numpy as np  # noqa: E402
import pagenum  # noqa: E402

try:
    import winsound
except ImportError:
    winsound = None


SHOT_NAME = re.compile(r"[0-9]{4}\.jpg")
RECORD_QUEUE_SIZE = 32
PAGENUM_WAIT_S = 15


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def jpeg_bytes(frame: np.ndarray, quality: int) -> bytes:
    ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("JPEG に符号化できませんでした")
    return data.tobytes()


def beep() -> None:
    try:
        winsound.Beep(1200, 120)
    except RuntimeError:
        pass


@dataclass
class PendingShot:
    index: int
    frame: np.ndarray
    small: np.ndarray
    info: dict


class Scanner:
    def __init__(
        self, book_dir: Path, *, record: bool = True, sound: bool = True,
        pagenum_reader: pagenum.Reader | None = None, pagenum: bool = True,
    ):
        self.book_dir = book_dir
        self.raw_dir = book_dir / "raw"
        self.record = record
        self.sound = sound
        self.changed = threading.Condition()
        # 保存時の submit と撮り直しを、同じ番号の再利用も含めて直列化する。
        self.shot_lock = threading.Lock()
        self.pagenum_enabled = pagenum
        self.pagenum_reader = pagenum_reader
        self.pagenum_worker = None
        self.ledger_view = {"missing": [], "duplicates": [], "mismatches": [], "messages": []}
        self.pagenum_unread = 0
        self.stop_event = threading.Event()
        self.done = threading.Event()
        self.stopped_by = None
        self.error = None
        self.phase = "starting"
        self.started = None
        self.ended = None
        self.detector = None
        self.state = None
        self.warnings = []
        self.features = {}
        self.preview = None
        self.recent = deque()
        self.shots = []
        self.thumbs = {}
        self.retaken = []
        self.notes = []
        self.states = Counter()
        self.warning_counts = Counter()
        self.frames = 0
        self.record_dir = None
        self.record_dropped = 0
        self.next_index = 1
        self.pending = {}
        self.save_queue = deque()
        self.record_queue = deque()
        self.input_done = False

    def stop(self, reason: str) -> None:
        with self.changed:
            if self.stopped_by is None:
                self.stopped_by = reason
                self.ended = time.monotonic()
            self.phase = "stopping"
            self.stop_event.set()

    def _fail(self, exc: Exception) -> None:
        with self.changed:
            if self.error is None:
                self.error = exc
            self.phase = "stopping"
            self.stop_event.set()

    def _elapsed(self) -> float:
        if self.started is None:
            return 0.0
        end = self.ended if self.ended is not None else time.monotonic()
        return max(0.0, end - self.started)

    def _update_ledger(self, ledger: dict) -> None:
        derived = ledger["derived"]
        with self.changed:
            self.ledger_view = {key: derived[key] for key in self.ledger_view}
            self.changed.notify_all()

    def _ledger_status(self) -> dict:
        worker = self.pagenum_worker
        status = worker.status() if worker is not None else {"pending": 0, "unavailable": None}
        return {**self.ledger_view, "pending": status["pending"], "unavailable": status["unavailable"]}

    def _close_pagenum(self) -> None:
        with self.shot_lock:
            if self.pagenum_worker is not None:
                unread = self.pagenum_worker.close(timeout=PAGENUM_WAIT_S)
                with self.changed:
                    self.pagenum_unread = unread

    def status(self) -> dict:
        with self.changed:
            elapsed = self._elapsed()
            recent = [t for t in self.recent if elapsed - t <= 2.0]
            span = recent[-1] - recent[0] if recent else 0.0
            fps = (len(recent) - 1) / span if span > 0 else 0.0
            recent_shots = self.shots[-12:][::-1]
            warnings = list(self.warnings)
            if recent_shots and recent_shots[0]["blurry"] and "blur" not in warnings:
                warnings.append("blur")
            return {
                "phase": self.phase,
                "state": self.state,
                "warnings": warnings,
                "count": len(self.shots),
                "shots": [shot["file"] for shot in recent_shots],
                "blurry": [shot["file"] for shot in recent_shots if shot["blurry"]],
                "fps": round(fps, 2),
                "features": self.features,
                "elapsed_s": round(elapsed, 3),
                "ledger": self._ledger_status(),
            }

    def summary(self) -> dict:
        with self.changed:
            elapsed = self._elapsed()
            blurry = [shot["file"] for shot in self.shots if shot["blurry"]]
            blur_notes = [f"{Path(name).stem} の撮影画像にぶれがあります" for name in blurry]
            ledger = {**self._ledger_status(), "unread": self.pagenum_unread}
            warnings = [*self.notes, *blur_notes]
            if ledger["unavailable"] is not None:
                warnings.append("撮影時のページ番号の読み取りは使えませんでした。抜けは処理のあと（process.py）で確かめます")
            if ledger["unread"]:
                warnings.append(f"{ledger['unread']} 枚のページ番号を撮影中に読み終えませんでした。処理のあとで確かめます")
            return {
                "book": self.book_dir.name,
                "shots": list(self.shots),
                "blurry": blurry,
                "count": len(self.shots),
                "retaken": list(self.retaken),
                "warnings": [*warnings, *ledger["messages"]],
                "ledger": ledger,
                "states": dict(self.states),
                "warning_counts": dict(self.warning_counts),
                "frames": self.frames,
                "fps": round(self.frames / elapsed, 2) if elapsed else 0.0,
                "duration_s": round(elapsed, 3),
                "record": self.record_dir.relative_to(self.book_dir).as_posix() if self.record_dir else None,
                "record_dropped": self.record_dropped,
                "stopped_by": self.stopped_by,
            }

    def retake(self) -> dict:
        with self.shot_lock:
            result, saved = self._retake_shot()
            if saved is not None and self.pagenum_worker is not None:
                self.pagenum_worker.retake(Path(saved).stem)
            return result

    def _retake_shot(self) -> tuple[dict, str | None]:
        saved = None
        with self.changed:
            if self.phase != "running" or not (self.pending or self.shots):
                return {"retaken": False, "count": len(self.shots)}, saved
            # Detector.undo_last() refers to the latest decision, including a pending save.
            if self.pending:
                index = next(reversed(self.pending))
                shot = self.pending.pop(index)
                filename = shot.info["file"]
            else:
                filename = self.shots[-1]["file"]
                index = int(Path(filename).stem)
                archive = self.raw_dir / "_retake"
                archive.mkdir(exist_ok=True)
                destination = archive / filename
                if destination.exists():
                    destination = Path(tempfile.mkdtemp(prefix="retake-", dir=archive)) / filename
                (self.raw_dir / filename).rename(destination)
                self.shots.pop()
                del self.thumbs[filename]
                saved = filename
            self.detector.undo_last()
            self.next_index = index
            self.retaken.append(filename)
            if self.record:
                self.record_queue.append((None, {
                    "event": "retake", "before_i": self.frames + 1, "t": self._elapsed(),
                }))
                self.changed.notify_all()
            return {"retaken": True, "count": len(self.shots)}, saved

    def run(self, source, detector, downscale, config) -> None:
        """Read from a context manager yielding an iterable of BGR frames."""
        workers = []
        try:
            self.detector = detector
            self.next_index = capture.next_index(self.raw_dir)
            if self.pagenum_enabled:
                worker = pagenum.PagenumWorker(
                    self.book_dir, reader=self.pagenum_reader, on_update=self._update_ledger,
                )
                with self.changed:
                    self.pagenum_worker = worker
            jobs = [(self.save_queue, lambda items: self._save_shots(items, config))]
            if self.record:
                jobs.append((self.record_queue, lambda items: self._save_recording(items, config)))
            for queue, write in jobs:
                worker = threading.Thread(target=self._write, args=(queue, write))
                worker.start()
                workers.append(worker)
            if not self.stop_event.is_set():
                with source as frames:
                    with self.changed:
                        if not self.stop_event.is_set():
                            self.started = time.monotonic()
                            self.phase = "running"
                    frames = iter(frames)
                    while not self.stop_event.is_set():
                        try:
                            frame = next(frames)
                        except StopIteration:
                            break
                        small = downscale(frame)
                        self._process(frame, small)
        except Exception as exc:
            self._fail(exc)
        finally:
            with self.changed:
                if self.ended is None:
                    self.ended = time.monotonic()
                self.phase = "stopping"
                self.input_done = True
                self.changed.notify_all()
            for worker in workers:
                worker.join()
            self.done.set()

    def _process(self, frame: np.ndarray, small: np.ndarray) -> None:
        with self.changed:
            if self.stop_event.is_set():
                return
            t = self._elapsed()
            decision = self.detector.update(t, small)
            self.preview = small
            self.state = decision.state
            self.warnings = list(decision.warnings)
            self.features = {key: float(value) for key, value in decision.features.items()}
            self.frames += 1
            self.states[self.state] += 1
            self.warning_counts.update(set(self.warnings))
            self.recent.append(t)
            while self.recent[0] < t - 2.0:
                self.recent.popleft()

            if decision.capture:
                index = self.next_index
                if index > 9999:
                    raise RuntimeError("撮影番号が 9999 を超えました")
                self.next_index += 1
                info = {"file": f"{index:04d}.jpg", "t": t, "features": self.features}
                shot = PendingShot(index, frame, small, info)
                self.pending[index] = shot
                self.save_queue.append(shot)
            if self.record:
                self._queue_record_frame(small, {
                    "i": self.frames,
                    "t": t,
                    "file": f"{self.frames:06d}.jpg",
                    "state": self.state,
                    "capture": bool(decision.capture),
                    "warnings": self.warnings,
                    "features": self.features,
                })
            self.changed.notify_all()

    def _queue_record_frame(self, small: np.ndarray, entry: dict) -> None:
        if len(self.record_queue) >= RECORD_QUEUE_SIZE:
            # 撮影フレームと操作イベントは再生に必要なのでキューに残す。
            for index, (_, queued) in enumerate(self.record_queue):
                if queued.get("capture") is False:
                    del self.record_queue[index]
                    self.record_dropped += 1
                    break
            else:
                if not entry["capture"]:
                    self.record_dropped += 1
                    return
        self.record_queue.append((small, entry))

    def _write(self, queue: deque, write) -> None:
        def items():
            while True:
                with self.changed:
                    self.changed.wait_for(lambda: queue or self.input_done)
                    if not queue:
                        return
                    item = queue.popleft()
                yield item

        try:
            write(items())
        except Exception as exc:
            self._fail(exc)

    def _save_shots(self, items, config) -> None:
        for shot in items:
            with self.changed:
                if self.pending.get(shot.index) is not shot:
                    continue
            blur = round(detect.blur_score(shot.frame), 3)
            shot.info["blur"] = blur
            shot.info["blurry"] = blur > config.blur_max
            self.raw_dir.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(suffix=".tmp", dir=self.raw_dir)
            os.close(fd)
            temporary = Path(name)
            try:
                capture.save_jpeg(shot.frame, temporary)
                height, width = shot.small.shape[:2]
                thumb = cv2.resize(shot.small, (240, max(1, round(240 * height / width))),
                                   interpolation=cv2.INTER_AREA)
                thumbnail = jpeg_bytes(thumb, 80)
                with self.shot_lock:
                    with self.changed:
                        if self.pending.get(shot.index) is not shot:
                            continue
                        index = shot.index
                        if self.shots:
                            index = max(index, int(Path(self.shots[-1]["file"]).stem) + 1)
                        while True:
                            if index > 9999:
                                raise RuntimeError("撮影番号が 9999 を超えました")
                            filename = f"{index:04d}.jpg"
                            destination = self.raw_dir / filename
                            try:
                                capture.publish_no_overwrite(temporary, destination)
                            except FileExistsError:
                                index += 1
                            else:
                                break
                        if filename != shot.info["file"]:
                            self.notes.append(
                                f"撮影番号が重複したため {shot.info['file']} を {filename} に変更しました"
                            )
                            shot.info["file"] = filename
                        self.next_index = max(self.next_index, index + 1)
                        del self.pending[shot.index]
                        self.shots.append(shot.info)
                        self.thumbs[filename] = thumbnail
                        self.changed.notify_all()
                    if self.pagenum_worker is not None:
                        self.pagenum_worker.submit(Path(filename).stem)
                if self.sound and winsound is not None:
                    threading.Thread(target=beep, daemon=True).start()
            finally:
                temporary.unlink(missing_ok=True)

    def _save_recording(self, items, config) -> None:
        stamp = datetime.now()
        while True:
            directory = self.book_dir / "rec" / stamp.strftime("%Y%m%d-%H%M%S")
            try:
                directory.mkdir(parents=True)
                break
            except FileExistsError:
                stamp += timedelta(seconds=1)
        (directory / "config.json").write_text(json_text(asdict(config)) + "\n", encoding="utf-8")
        with self.changed:
            self.record_dir = directory
        with (directory / "frames.jsonl").open("w", encoding="utf-8", newline="\n") as log:
            for small, entry in items:
                if small is not None:
                    capture.save_jpeg(small, directory / entry["file"], quality=80)
                log.write(json_text(entry) + "\n")


@contextmanager
def camera_frames():
    with capture.Camera() as camera:
        camera.wait_until_settled()
        yield (frame for _, frame in camera.frames())


def make_server(scanner: Scanner, port: int) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe()
    page = PAGE_HTML.replace("__SCAN_TOKEN__", token).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def parse_request(self):
            if not super().parse_request():
                return False
            hosts = self.headers.get_all("Host", [])
            port = self.server.server_port
            if len(hosts) != 1 or hosts[0] not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                self.send_error(403)
                return False
            return True

        def _send(self, code, content_type, body):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, value):
            self._send(code, "application/json; charset=utf-8", json_text(value).encode("utf-8"))

        def do_GET(self):
            path, _, _ = self.path.partition("?")
            if path == "/":
                self._send(200, "text/html; charset=utf-8", page)
            elif path == "/api/status":
                self._json(200, scanner.status())
            elif path == "/preview.jpg":
                with scanner.changed:
                    frame = scanner.preview
                if frame is None:
                    self.send_error(503)
                else:
                    self._send(200, "image/jpeg", jpeg_bytes(frame, 70))
            elif path.startswith("/thumb/"):
                filename = path.removeprefix("/thumb/")
                if SHOT_NAME.fullmatch(filename) is None:
                    self.send_error(404)
                    return
                with scanner.changed:
                    thumbnail = scanner.thumbs.get(filename)
                if thumbnail is None:
                    self.send_error(404)
                else:
                    self._send(200, "image/jpeg", thumbnail)
            else:
                self.send_error(404)

        def do_POST(self):
            supplied = self.headers.get_all("X-Scan-Token", [])
            if len(supplied) != 1 or not secrets.compare_digest(
                supplied[0].encode("latin-1"), token.encode("ascii")
            ):
                self.send_error(403)
                return
            path, _, _ = self.path.partition("?")
            if path == "/api/stop":
                scanner.stop("button")
                self._json(200, {"phase": "stopping"})
            elif path == "/api/retake":
                try:
                    result = scanner.retake()
                except Exception as exc:
                    self._json(500, {"error": cli.safe_message(exc)})
                else:
                    self._json(200, result)
            else:
                self.send_error(404)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


PAGE_HTML = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>書籍スキャン</title>
<style>
  :root { color-scheme: dark; font: 16px system-ui, sans-serif; background: #15171a; color: #f2f3f4; }
  * { box-sizing: border-box; }
  body { max-width: 78rem; margin: auto; padding: clamp(1rem, 3vw, 2rem); }
  header, .readout, .controls { display: flex; flex-wrap: wrap; align-items: center; gap: .65rem; }
  header { justify-content: space-between; margin-bottom: 1rem; }
  h1 { font-size: 1.35rem; margin: 0; }
  h2 { font-size: 1rem; margin: 1.25rem 0 .65rem; }
  button { font: inherit; color: inherit; background: #2a2f36; border: 1px solid #4d5762;
           border-radius: .4rem; padding: .5rem .85rem; cursor: pointer; }
  button:disabled { opacity: .5; cursor: default; }
  button:focus-visible { outline: 2px solid #85c7ff; outline-offset: 3px; }
  #stop { background: #742b35; border-color: #a65b65; }
  .view { display: grid; place-items: center; position: relative; overflow: hidden;
          height: clamp(14rem, 62vh, 48rem); background: #0c0e10;
          border: 1px solid #3a414a; border-radius: .65rem; }
  .view img { width: 100%; height: 100%; object-fit: contain; }
  .view::after { content: ""; position: absolute; inset: 0; pointer-events: none;
                 border: .45rem solid #97f0bb; opacity: 0; }
  .view.flash::after { animation: flash .35s ease-out; }
  @keyframes flash { from { opacity: 1; } to { opacity: 0; } }
  .readout { margin-top: .85rem; font-variant-numeric: tabular-nums; }
  #state { border: 1px solid currentColor; border-radius: .4rem; padding: .25rem .55rem; color: #c4cdd7; }
  #state[data-state="no_book"] { color: #bac5db; }
  #state[data-state="dark"] { color: #d3aeff; }
  #state[data-state="moving"] { color: #ffba78; }
  #state[data-state="hand"] { color: #ff9a9a; }
  #state[data-state="settling"] { color: #f6dd8c; }
  #state[data-state="captured"] { color: #97f0bb; }
  #state[data-state="same_page"] { color: #96d5ff; }
  #fps { color: #b7c0ca; }
  #warnings, #ledger, #error, figcaption.blurry { color: #ffcb91; }
  #ledger { flex-basis: 100%; white-space: pre-line; }
  #ledger-unavailable { font-size: .8rem; }
  #thumbs { display: flex; gap: .75rem; overflow-x: auto; padding-bottom: .5rem; }
  figure { margin: 0; flex: 0 0 8rem; }
  figure img { display: block; width: 100%; aspect-ratio: 4 / 3; object-fit: contain;
               border: 1px solid #3a414a; border-radius: .35rem; background: #0c0e10; }
  figcaption { margin-top: .25rem; color: #b7c0ca; font-size: .8rem; }
</style>
</head>
<body>
<header>
  <h1>書籍スキャン</h1>
  <div class="controls">
    <button id="audio" type="button">音を有効にする</button>
    <button id="retake" type="button" disabled>直前を撮り直す</button>
    <button id="stop" type="button">停止</button>
  </div>
</header>
<main>
  <div class="view" id="view">
    <span id="placeholder">準備中</span>
    <img id="preview" alt="カメラの映像" hidden>
  </div>
  <div class="readout">
    <span id="state" role="status">準備中</span>
    <span id="count">0 枚</span>
    <span id="fps"></span>
    <span id="warnings" role="status"></span>
    <span id="ledger" role="status" hidden></span>
    <small id="ledger-unavailable" hidden>ページ番号は処理のあとで確かめます</small>
  </div>
  <p id="error" role="alert" hidden></p>
  <h2>撮影したページ</h2>
  <div id="thumbs"></div>
</main>
<script>
const token = "__SCAN_TOKEN__";
const states = {
  no_book: "本なし", dark: "暗い", moving: "めくり中", hand: "手が写っている",
  settling: "静止待ち", captured: "撮影済み", same_page: "同じページ"
};
const warningLabels = {
  dark: "照明が暗い", hand: "手が写っています", blur: "直前のページがぼけています。撮り直してください",
  edge: "本が画面の端にかかっています"
};
const el = id => document.getElementById(id);
const view = el("view"), placeholder = el("placeholder");
let preview = el("preview"), previewPending = false;
const state = el("state"), count = el("count"), fps = el("fps"), warnings = el("warnings");
const ledger = el("ledger"), ledgerUnavailable = el("ledger-unavailable");
const thumbs = el("thumbs"), stop = el("stop"), retake = el("retake"), audio = el("audio");
const error = el("error");
let sound, previousCount = 0, previousShots = "", stopped = false;
let actionPending = false, actionVersion = 0, flashTimer;
let pollFailures = 0;

function showError(message) {
  error.textContent = message;
  error.hidden = !message;
}

audio.onclick = async () => {
  try {
    sound ??= new AudioContext();
    await sound.resume();
    audio.hidden = true;
    showError("");
  } catch {
    showError("ブラウザの音を有効にできませんでした");
  }
};

function signalShot() {
  view.classList.remove("flash");
  clearTimeout(flashTimer);
  requestAnimationFrame(() => {
    view.classList.add("flash");
    flashTimer = setTimeout(() => view.classList.remove("flash"), 350);
  });
  if (sound?.state !== "running") return;
  const tone = sound.createOscillator();
  const gain = sound.createGain();
  tone.frequency.value = 1200;
  gain.gain.value = 0.1;
  tone.connect(gain).connect(sound.destination);
  tone.start();
  tone.stop(sound.currentTime + .12);
}

function finish() {
  stopped = true;
  stop.disabled = retake.disabled = audio.disabled = true;
  state.textContent = "停止しました。このタブを閉じてください";
  state.dataset.state = "";
  warnings.textContent = fps.textContent = "";
  if (preview.hidden) placeholder.textContent = "停止しました";
}

function updateThumbnails(names, blurryNames) {
  const key = JSON.stringify([names, blurryNames]);
  if (key === previousShots) return;
  previousShots = key;
  thumbs.replaceChildren(...names.map(name => {
    const figure = document.createElement("figure");
    const image = document.createElement("img");
    const caption = document.createElement("figcaption");
    image.src = "/thumb/" + name + "?v=" + Date.now();
    image.alt = name;
    caption.textContent = name;
    if (blurryNames.includes(name)) {
      caption.classList.add("blurry");
      caption.textContent += " ぼけ";
    }
    figure.append(image, caption);
    return figure;
  }));
}

async function poll() {
  if (stopped) return;
  const version = actionVersion;
  let delay = 300;
  try {
    const response = await fetch("/api/status", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const status = await response.json();
    pollFailures = 0;
    if (stopped || version !== actionVersion) return;
    count.textContent = status.count + " 枚";
    updateThumbnails(status.shots, status.blurry);
    const messages = status.ledger.messages;
    const ledgerText = messages.length ? "⚠ 抜け・重複: " + messages.join("\\n") : "";
    if (ledger.textContent !== ledgerText) ledger.textContent = ledgerText;
    ledger.hidden = !ledgerText;
    ledgerUnavailable.hidden = status.ledger.unavailable === null;
    if (status.phase === "stopping") {
      finish();
      return;
    }
    state.textContent = states[status.state] ?? "準備中";
    state.dataset.state = status.state ?? "";
    fps.textContent = status.phase === "running" ? status.fps.toFixed(1) + " fps" : "";
    const labels = status.warnings.map(warning => warningLabels[warning] ?? warning);
    warnings.textContent = labels.length ? "警告 " + labels.join("、") : "";
    retake.disabled = actionPending || status.phase !== "running";
    if (status.count > previousCount) signalShot();
    previousCount = status.count;
    if (status.state && !previewPending) {
      previewPending = true;
      const image = new Image();
      image.onload = () => {
        previewPending = false;
        if (stopped) return;
        image.id = preview.id;
        image.alt = preview.alt;
        preview.replaceWith(image);
        preview = image;
        placeholder.hidden = true;
      };
      image.onerror = () => { previewPending = false; };
      image.src = "/preview.jpg?v=" + Date.now();
    }
  } catch {
    delay = 1000;
    pollFailures += 1;
    if (!stopped && version === actionVersion) {
      state.textContent = pollFailures >= 5
        ? "撮影状態を確認できません。撮影が終了した可能性があります。ターミナルを確認してください（再試行中）"
        : "撮影状態を確認できません（再試行中）";
      state.dataset.state = "";
      fps.textContent = warnings.textContent = "";
    }
  } finally {
    if (!stopped) setTimeout(poll, delay);
  }
}

async function action(name) {
  actionPending = true;
  ++actionVersion;
  stop.disabled = retake.disabled = true;
  showError("");
  try {
    const response = await fetch("/api/" + name, {method: "POST", headers: {"X-Scan-Token": token}});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    if (name === "stop") finish();
    if (result.retaken) {
      previousCount = result.count;
      previousShots = null;
    }
  } catch (exc) {
    showError(exc.message || "操作に失敗しました");
  } finally {
    ++actionVersion;
    actionPending = false;
    stop.disabled = stopped;
  }
}

stop.onclick = () => action("stop");
retake.onclick = () => action("retake");
poll();
</script>
</body>
</html>
"""


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("scan", description="本のページを自動で撮影する画面を開く")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument(
        "--books-dir",
        help="保存先の親フォルダ（既定: 環境変数 BOOK_SCAN_DIR、なければリポジトリ直下の books）",
    )
    parser.add_argument("--port", type=int, default=8766, help="待ち受けるポート（既定: 8766）")
    parser.add_argument("--no-browser", action="store_true", help="ブラウザを開かない")
    parser.add_argument("--config", type=Path, help="めくり検知の設定ファイル")
    parser.add_argument("--no-record", action="store_true", help="縮小映像と判定を録画しない")
    parser.add_argument("--max-seconds", type=float, help="起動から指定した秒数で停止する")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.invalid("--port は 1 から 65535 にしてください")
    if args.max_seconds is not None and (not math.isfinite(args.max_seconds) or args.max_seconds < 0):
        parser.invalid("--max-seconds は 0 以上の有限の秒数にしてください")
    return args


def run(args: argparse.Namespace) -> int:
    scanner = Scanner(cli.resolve_books_dir(args.books_dir) / args.book, record=not args.no_record)
    with capture.book_lock(scanner.book_dir):
        return _run_locked(scanner, args)


def _run_locked(scanner: Scanner, args: argparse.Namespace) -> int:
    started = time.perf_counter()

    def read():
        try:
            config = detect.load_config(args.config)
            detector = detect.Detector(config)
        except Exception as exc:
            scanner._fail(exc)
            scanner.done.set()
            return
        scanner.run(camera_frames(), detector, detect.downscale, config)

    reader = threading.Thread(target=read)
    with make_server(scanner, args.port) as server:
        http_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
        http_thread.start()
        try:
            deadline = None if args.max_seconds is None else time.monotonic() + args.max_seconds
            url = f"http://127.0.0.1:{server.server_port}/"
            print(url, file=sys.stderr, flush=True)
            if not args.no_browser:
                webbrowser.open(url)
            if deadline is not None and time.monotonic() >= deadline:
                scanner.stop("timeout")
            reader.start()
            while not scanner.done.wait(0.1):
                if deadline is not None and time.monotonic() >= deadline:
                    scanner.stop("timeout")
        except KeyboardInterrupt:
            scanner.stop("interrupt")
        finally:
            if reader.ident is not None:
                if not scanner.done.is_set() and not scanner.stop_event.is_set():
                    scanner.stop("error")
                scanner.done.wait()
                reader.join()
                scanner._close_pagenum()
            server.shutdown()
            http_thread.join()
    summary = scanner.summary()
    book = summary.pop("book")
    log_path = scanner.book_dir / "scan_log.jsonl"
    if scanner.error is not None:
        reason = f"撮影を完了できませんでした（{cli.safe_message(scanner.error)}）"
        failed = [cli.failure(f"{number:04d}", reason) for number in sorted(scanner.pending)]
        return cli.emit_summary("scan", book, started, error=reason, failed=failed, log_path=log_path, **summary)
    return cli.emit_summary("scan", book, started, log_path=log_path, **summary)


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli("scan", argv, parse_args, run, failure_log="scan_log.jsonl", failure_details={"shots": []})


def _terminate(exit_code: int) -> NoReturn:
    sys.stdout.flush()
    sys.stderr.flush()
    if sys.platform == "win32":
        # Windows の os._exit は DLL の終了処理を通り、MSMF のカメラで止まることがある。
        # TerminateProcess で DLL の終了処理を通さずに終える。
        kernel32 = ctypes.windll.kernel32
        get_current_process = kernel32.GetCurrentProcess
        get_current_process.restype = ctypes.c_void_p
        terminate_process = kernel32.TerminateProcess
        terminate_process.argtypes = (ctypes.c_void_p, ctypes.c_uint)
        terminate_process.restype = ctypes.c_int
        terminate_process(get_current_process(), exit_code)
    os._exit(exit_code)


if __name__ == "__main__":
    _terminate(main())
