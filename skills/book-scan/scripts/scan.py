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
import shutil
import sys
import tempfile
import threading
import time
import webbrowser
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli  # noqa: E402
import capture  # noqa: E402
import correct  # noqa: E402
import cv2  # noqa: E402
import detect  # noqa: E402
import ledger as page_ledger  # noqa: E402
import numpy as np  # noqa: E402
import pagenum  # noqa: E402

try:
    import winsound
except ImportError:
    winsound = None


SHOT_NAME = re.compile(r"[0-9]{4}\.jpg")
RECORD_QUEUE_SIZE = 32
PAGENUM_WAIT_S = 15
INITIAL_FEATURE_RETRY_S = 0.2
SMALL_CACHE_SIZE = 32


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def jpeg_bytes(frame: np.ndarray, quality: int) -> bytes:
    ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("JPEG に符号化できませんでした")
    return data.tobytes()


def beep(frequency: int = 1200, duration: int = 120) -> None:
    try:
        winsound.Beep(frequency, duration)
    except RuntimeError:
        pass


@dataclass
class PendingShot:
    index: int
    frame: np.ndarray
    small: np.ndarray
    info: dict
    frame_index: int
    replace: str | None = None


@dataclass
class PendingVisit:
    name: str
    latest: str | None


@dataclass
class ClearVisit:
    """保存キューで栞を最新の撮影に戻す。"""
    shot: str | None = None
    at: str | None = None


class Scanner:
    def __init__(
        self, book_dir: Path, *, record: bool = True, sound: bool = True,
        pagenum_reader: pagenum.Reader | None = None, pagenum: bool = True, mode: str = "reading",
    ):
        self.book_dir = book_dir
        self.raw_dir = book_dir / "raw"
        self.record = record
        self.sound = sound
        self.mode = mode
        self.guide: float | None = None
        self.changed = threading.Condition()
        self.ledger_lock = threading.Lock()
        # 保存時の submit と撮り直しを、同じ番号の再利用も含めて直列化する。
        self.shot_lock = threading.Lock()
        self.pagenum_enabled = pagenum
        self.pagenum_reader = pagenum_reader
        self.pagenum_worker = None
        self.session = datetime.now().astimezone().isoformat(timespec="seconds")
        self.ledger_view = {key: [] for key in (
            "missing", "duplicates", "mismatches", "messages",
            "skipped", "skipped_messages", "read_ranges", "sessions",
        )}
        self.ledger_view["bookmark"] = None
        self.ledger = None
        self.config = None
        self.ledger_candidates = []
        self.feature_queue = deque()
        self.feature_requested = set()
        # 再開時に最初に読み込む前の回の撮影。空になるか終了したら initial_features を立てる。
        self.initial_feature_names = set()
        self.initial_features = threading.Event()
        self.initial_failed = set()
        self.initial_retried = set()
        self.initial_noted = False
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
        self.attention = []
        self.attention_since = {}
        self.attention_counts = Counter()
        self.has_captured = False
        self.features = {}
        self.preview = None
        self.recent = deque()
        self.shots = []
        self.thumbs = {}
        # 置き換え候補が同じ見開きかを確かめるための、現在の画像の縮小画像。
        self.smalls = OrderedDict()
        self.quality = {}
        self.improved = []
        self.candidates = 0
        self.candidates_rejected = 0
        self.visits = []
        self.last_visit = None
        self.visit_pending = None
        self.clear_pending = False
        # 解除に失敗した訪問の (撮影, 記録時刻)。記録時刻が違う新しい訪問は消さない。
        self.clear_targets = set()
        self.last_clear_request = -math.inf
        self.last_shot_name = None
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
        self.saves_done = False
        # 最後の保存キューの取り出しのあとに戻ったページは、保存先がないので栞に残せない。
        self.saves_closed = False
        self.unsaved_visits = []
        self.previous_latest = None
        self._update_ledger(None)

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

    def _update_ledger(self, ledger: dict | None) -> None:
        with self.ledger_lock:
            try:
                ledger = page_ledger.load(self.book_dir)
            except (OSError, ValueError):
                time.sleep(0.05)
                try:
                    ledger = page_ledger.load(self.book_dir)
                except (OSError, ValueError):
                    if self.ledger is not None or ledger is None:
                        return
            derived = ledger["derived"]
            config = self.config
            # batch は台帳の候補を使わない。reading は直近の窓で照合済みの撮影を
            # Detector が除いたあとも ledger_candidates 件が残るよう、多めに渡す。
            if config is None or self.mode == "batch":
                names = []
            else:
                names = page_ledger.match_candidates(
                    ledger, span=config.ledger_span_pages,
                    limit=config.ledger_candidates + config.dedupe_window,
                )
            with self.changed:
                self.ledger = ledger
                self.ledger_view = {key: derived[key] for key in self.ledger_view}
                self.ledger_candidates = names
                self._prune_clear_targets()
                if self.detector is not None:
                    self.detector.set_candidates(names)
                if names and not self.input_done:
                    current = {Path(shot["file"]).stem for shot in self.shots}
                    for name in names:
                        if name not in current and name not in self.feature_requested:
                            self.feature_requested.add(name)
                            self.feature_queue.append(name)
                self._retry_visit(ledger)
                self.changed.notify_all()

    def _newest_saved_shot(self) -> str | None:
        """台帳と raw/ にある、最新の撮影番号を返す。"""
        names = {f"{path.stem}" for path in self.raw_dir.glob("[0-9][0-9][0-9][0-9].jpg")} if self.raw_dir.is_dir() else set()
        with self.changed:
            if self.ledger is not None:
                names.update(self.ledger["shots"])
        return max(names) if names else None

    def _retry_visit(self, ledger: dict) -> None:
        visit = self.visit_pending
        if visit is not None and visit is self.last_visit and visit.name in ledger["shots"]:
            self.visit_pending = None
            if self.saves_closed:
                if visit.name not in self.unsaved_visits:
                    self.unsaved_visits.append(visit.name)
                self.changed.notify_all()
                return
            self.save_queue.append(visit)
            self.changed.notify_all()

    def _read_shot(self, name: str) -> np.ndarray | None:
        # Windows でも日本語を含むパスから JPEG を読めるようにする。
        try:
            data = np.fromfile(self.raw_dir / f"{name}.jpg", dtype=np.uint8)
            return cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
        except (OSError, cv2.error):
            return None

    def _load_features(self, names) -> None:
        try:
            for name in names:
                done, ok = True, False
                try:
                    ok = self._load_feature(name)
                    if not ok and self._requeue_initial(name):
                        done = False
                finally:
                    if done:
                        self._finish_initial(name, ok)
        finally:
            # 停止などで抜けても、撮影開始を待つ側が待ちっぱなしにならないようにする。
            self.initial_features.set()

    def _requeue_initial(self, name: str) -> bool:
        """最初の読み込みに失敗した名前を、一度だけ少し待ってから入れ直す。他の名前は待たせない。"""
        with self.changed:
            if (
                name not in self.initial_feature_names or name in self.initial_retried
                or self.initial_features.is_set() or self.input_done or self.stop_event.is_set()
            ):
                return False
            self.initial_retried.add(name)
        timer = threading.Timer(INITIAL_FEATURE_RETRY_S, self._enqueue_retry, args=(name,))
        timer.daemon = True
        timer.start()
        return True

    def _enqueue_retry(self, name: str) -> None:
        with self.changed:
            if not self.input_done:
                self.feature_requested.add(name)
                self.feature_queue.append(name)
                self.changed.notify_all()
                return
        self._finish_initial(name, False)

    def _finish_initial(self, name: str, ok: bool = True) -> None:
        with self.changed:
            if not ok:
                self.initial_failed.add(name)
            self.initial_feature_names.discard(name)
            if not self.initial_feature_names:
                self.initial_features.set()

    def _load_feature(self, name: str) -> bool:
        """前の回の撮影の特徴を読み込む。add_known まで進めたら True、画像を読めなければ False。"""
        image = self._read_shot(name)
        if image is None:
            with self.changed:
                self.feature_requested.discard(name)
            return False
        small = detect.downscale(image)
        features = detect.describe_page(small, self.config)
        metrics, _, _ = detect.frame_features(small, self.config)
        quality = detect.shot_quality(detect.blur_score(image), metrics, self.config)
        with self.changed:
            discarded = self.detector.add_known(name, features)
            if discarded is not None:
                self.feature_requested.discard(discarded)
            if name not in self.quality:
                self.quality[name] = quality
                self.detector.set_needs_better(name, not quality["good"])
        return True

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
        # 保存スレッドの終了後に登録された撮影への訪問も、要約を出す前に書く。
        with self.changed:
            if self.error is not None:
                return
            visits = list(self.save_queue)
            self.save_queue.clear()
            # ここから先に戻ったページは保存できないので、_retry_visit は未保存として数える。
            self.saves_closed = True
            self._give_up_pending_visit()
        self._save_shots(visits, self.config)
        with self.changed:
            self._give_up_pending_visit()
        self._retry_clears_on_stop()

    def _give_up_pending_visit(self) -> None:
        """台帳への登録待ちのままの訪問は、このあとの要約に間に合わないので、いま未保存として数える。"""
        pending = self.visit_pending
        if pending is not None:
            self.visit_pending = None
            if pending.name not in self.unsaved_visits:
                self.unsaved_visits.append(pending.name)
            self.changed.notify_all()

    def _retry_clears_on_stop(self) -> None:
        """終了時に、解除できていない栞を一度だけ戻し直す。それでも失敗したら注意を残す。"""
        with self.changed:
            if self.error is not None:
                return
            items = []
            if self.clear_pending and self.last_visit is None:
                items.append(ClearVisit())
            self._prune_clear_targets()
            items.extend(
                ClearVisit(name, at)
                for name, at in sorted(self.clear_targets, key=lambda target: (target[0], target[1] or ""))
            )
            if not items:
                return
        self._save_shots(items, self.config)
        with self.changed:
            if (self.clear_pending and self.last_visit is None) or self.clear_targets:
                self.notes.append("栞を最新の撮影に戻せませんでした。次の撮影で直ります")

    def status(self) -> dict:
        with self.changed:
            elapsed = self._elapsed()
            recent = [t for t in self.recent if elapsed - t <= 2.0]
            span = recent[-1] - recent[0] if recent else 0.0
            fps = (len(recent) - 1) / span if span > 0 else 0.0
            recent_shots = self.shots[-12:][::-1]
            warnings = list(self.warnings)
            if self.mode == "batch" and recent_shots and recent_shots[0]["blurry"] and "blur" not in warnings:
                warnings.append("blur")
            return {
                "mode": self.mode,
                "phase": self.phase,
                "state": self.state,
                "warnings": warnings,
                "attention": list(self.attention),
                "attention_counts": dict(self.attention_counts),
                "count": len(self.shots),
                "shots": [shot["file"] for shot in recent_shots],
                "blurry": [shot["file"] for shot in recent_shots if shot["blurry"]],
                "improvements": len(self.improved),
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
            if self.unsaved_visits:
                names = "、".join(self.unsaved_visits)
                warnings.append(f"撮影を止めたあとに戻ったページを栞に残せませんでした（{names}）")
            if ledger["unavailable"] is not None:
                warnings.append("撮影時のページ番号の読み取りは使えませんでした。抜けは処理のあと（process.py）で確かめます")
            if ledger["unread"]:
                warnings.append(f"{ledger['unread']} 枚のページ番号を撮影中に読み終えませんでした。処理のあとで確かめます")
            return {
                "book": self.book_dir.name,
                "mode": self.mode,
                "session": self.session,
                "shots": list(self.shots),
                "blurry": blurry,
                "count": len(self.shots),
                "retaken": list(self.retaken),
                "improved": list(self.improved),
                "candidates": self.candidates,
                "candidates_rejected": self.candidates_rejected,
                "visits": list(self.visits),
                "warnings": [*warnings, *ledger["messages"]],
                "ledger": ledger,
                "states": dict(self.states),
                "warning_counts": dict(self.warning_counts),
                "attention": list(self.attention),
                "attention_counts": dict(self.attention_counts),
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
            # Detector.undo_last() は保存待ちも含め、最後に撮ったページを取り消す。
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
                self.smalls.pop(Path(filename).stem, None)
                saved = filename
            name = Path(filename).stem
            remaining = [
                item for item in self.save_queue
                if not (isinstance(item, PendingShot) and item.replace == name)
                and not (isinstance(item, PendingVisit) and item.name == name)
            ]
            self.save_queue.clear()
            self.save_queue.extend(remaining)
            if self.ledger is not None and self.ledger.get("visit", {}).get("shot") == name:
                self.save_queue.append(ClearVisit(name, self.ledger["visit"].get("at")))
                self.last_clear_request = self._elapsed()
                self.changed.notify_all()
            if self.last_visit is not None and self.last_visit.name == name:
                self.last_visit = None
            if self.visit_pending is not None and self.visit_pending.name == name:
                self.visit_pending = None
            self.quality.pop(name, None)
            self.detector.undo_last()
            if self.pending:
                self.last_shot_name = f"{next(reversed(self.pending)):04d}"
            elif self.shots:
                self.last_shot_name = Path(self.shots[-1]["file"]).stem
            else:
                self.last_shot_name = None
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
        recorder = None
        try:
            with self.changed:
                self.config = config
            if self.ledger is not None:
                self._update_ledger(self.ledger)
            with self.changed:
                self.detector = detector
                self.detector.set_candidates(self.ledger_candidates)
                # この時点で積まれている名前が、撮影前に待つ最初の読み込み。
                self.initial_feature_names = set(self.feature_queue)
                if not self.initial_feature_names:
                    self.initial_features.set()
            self.next_index = capture.next_index(self.raw_dir)
            self.previous_latest = self._newest_saved_shot()
            if self.pagenum_enabled:
                worker = pagenum.PagenumWorker(
                    self.book_dir, reader=self.pagenum_reader, on_update=self._update_ledger, session=self.session,
                )
                with self.changed:
                    self.pagenum_worker = worker
            jobs = [
                (self.save_queue, lambda items: self._save_shots(items, config)),
                (self.feature_queue, self._load_features),
            ]
            for queue, write in jobs:
                worker = threading.Thread(target=self._write, args=(queue, write))
                worker.start()
                workers.append(worker)
            if self.record:
                recorder = threading.Thread(
                    target=self._write, args=(self.record_queue, lambda items: self._save_recording(items, config)),
                )
                recorder.start()
            if not self.stop_event.is_set():
                with source as frames:
                    with self.changed:
                        if not self.stop_event.is_set():
                            self.started = time.monotonic()
                            self.phase = "running"
                    self._wait_initial_features()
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
            # 保存が終わるまで、録画に画質イベントを書き足せるようにする。
            with self.changed:
                self.saves_done = True
                self.changed.notify_all()
            if recorder is not None and recorder.ident is not None:
                recorder.join()
            self.done.set()

    def _wait_initial_features(self) -> None:
        # カメラを開く間に読み込みが進むので、最初の判定の前に残りだけ待つ。
        deadline = time.monotonic() + self.config.initial_feature_wait_s
        while not self.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._note_initial_features(timed_out=True)
                return
            if self.initial_features.wait(min(0.1, remaining)):
                self._note_initial_features(timed_out=False)
                return

    def _note_initial_features(self, *, timed_out: bool) -> None:
        with self.changed:
            if (timed_out or self.initial_failed) and not self.initial_noted:
                self.initial_noted = True
                self.notes.append(
                    "前の回の撮影の照合の準備が間に合わないまま撮影を始めました。"
                    "同じ見開きをもう一度撮った場合は撮り直しで取り消してください"
                )

    def _update_attention(self, t: float) -> None:
        active = set(self.warnings) & {"edge", "dark"}
        if self.has_captured and self.state == "no_book" and not self.warnings:
            active.add("lost")
        self.attention_since = {name: self.attention_since.get(name, t) for name in sorted(active)}
        attention = [
            name for name, since in self.attention_since.items()
            if t >= since + (self.config.attention_lost_s if name == "lost" else self.config.attention_s)
        ]
        new = set(attention) - set(self.attention)
        self.attention = attention
        self.attention_counts.update(new)
        if new and self.sound and winsound is not None:
            threading.Thread(target=beep, args=(600, 250), daemon=True).start()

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
                self.last_shot_name = f"{index:04d}"
                info = {"file": f"{self.last_shot_name}.jpg", "t": t, "features": self.features}
                info["guide"] = self.guide
                self.detector.bind_last(self.last_shot_name)
                shot = PendingShot(index, frame, small, info, self.frames)
                self.pending[index] = shot
                self.save_queue.append(shot)
                self.has_captured = True
                self.last_visit = None
                self.visit_pending = None
            # 栞の記録と解除は reading だけで行う（batch は新規撮影の保存時の解除だけ）。
            if decision.state == "same_page" and decision.match is not None and self.mode != "batch":
                # 再開直後でこの回の撮影がまだないときは、保存済みの最新の撮影を最後の撮影とみなす。
                latest = self.last_shot_name or self.previous_latest
                if decision.match == latest:
                    saved_visit = (
                        self.last_visit is None and self.ledger is not None and "visit" in self.ledger
                        and t >= self.last_clear_request + 5
                    )
                    if self.last_visit is not None or saved_visit:
                        self.save_queue.append(ClearVisit())
                        self.last_visit = None
                        self.visit_pending = None
                        self.clear_pending = False
                        self.last_clear_request = t
                elif self.last_visit is None or self.last_visit.name != decision.match:
                    self.last_visit = PendingVisit(decision.match, self.last_shot_name)
                    self.visit_pending = None
                    self.save_queue.append(self.last_visit)
            self._retry_clears(t)
            if decision.candidate is not None and self.mode != "batch":
                name = decision.candidate
                info = {"file": f"{name}.jpg", "t": t, "features": self.features}
                info["guide"] = self.guide
                self.save_queue.append(PendingShot(int(name), frame, small, info, self.frames, replace=name))
                self.candidates += 1
            self._update_attention(t)
            if self.record:
                entry = {
                    "i": self.frames,
                    "t": t,
                    "file": f"{self.frames:06d}.jpg",
                    "state": self.state,
                    "capture": bool(decision.capture),
                    "warnings": self.warnings,
                    "features": self.features,
                }
                if decision.candidate is not None:
                    entry["candidate"] = decision.candidate
                self._queue_record_frame(small, entry)
            self.changed.notify_all()

    def _queue_record_frame(self, small: np.ndarray, entry: dict) -> None:
        if len(self.record_queue) >= RECORD_QUEUE_SIZE:
            # 撮影・候補のフレームとイベントは再生に必要なのでキューに残す。
            for index, (_, queued) in enumerate(self.record_queue):
                if queued.get("capture") is False and "candidate" not in queued:
                    del self.record_queue[index]
                    self.record_dropped += 1
                    break
            else:
                if not entry["capture"] and "candidate" not in entry:
                    self.record_dropped += 1
                    return
        self.record_queue.append((small, entry))

    def _write(self, queue: deque, write) -> None:
        def items():
            while True:
                with self.changed:
                    self.changed.wait_for(
                        lambda: queue or (self.saves_done if queue is self.record_queue else self.input_done)
                    )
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
            if isinstance(shot, PendingVisit):
                self._save_visit(shot)
                continue
            if isinstance(shot, ClearVisit):
                self._clear_visit(shot)
                continue
            if shot.replace is not None:
                self._save_candidate(shot, config)
                continue
            with self.changed:
                if self.pending.get(shot.index) is not shot:
                    continue
            blur = round(detect.blur_score(shot.frame), 3)
            shot.info["blur"] = blur
            shot.info["blurry"] = blur > config.blur_max
            shot.info["quality"] = quality = detect.shot_quality(blur, shot.info["features"], config)
            self.raw_dir.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(suffix=".tmp", dir=self.raw_dir)
            os.close(fd)
            temporary = Path(name)
            try:
                capture.save_jpeg(shot.frame, temporary)
                thumbnail = self._thumbnail(shot.small)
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
                        del self.pending[shot.index]
                        if filename != shot.info["file"]:
                            self.notes.append(
                                f"撮影番号が重複したため {shot.info['file']} を {filename} に変更しました"
                            )
                            self._renumber_shots(shot, index)
                        self.next_index = max(self.next_index, index + 1)
                        name = f"{index:04d}"
                        self._save_guide(name, shot.info.get("guide"))
                        self.shots.append(shot.info)
                        self.thumbs[filename] = thumbnail
                        self._remember_small(name, shot.small)
                        self.quality[name] = quality
                        self.detector.set_needs_better(name, not quality["good"])
                        self._record_quality(shot, name, blur, quality, replaced=False)
                        clear_visit = self.ledger is not None and "visit" in self.ledger
                        if clear_visit:
                            self.last_clear_request = self._elapsed()
                        self.changed.notify_all()
                    if clear_visit:
                        self._clear_visit(ClearVisit())
                    if self.pagenum_worker is not None:
                        self.pagenum_worker.submit(name)
                if self.mode == "batch" and self.sound and winsound is not None:
                    threading.Thread(target=beep, daemon=True).start()
            finally:
                temporary.unlink(missing_ok=True)

    def _save_guide(self, name: str, guide: float | None) -> None:
        try:
            correct.write_guide(self.raw_dir, name, guide)
        except (OSError, ValueError, RecursionError):
            with self.changed:
                self.notes.append("撮影の中央線を記録できませんでした")

    def _renumber_shots(self, shot: PendingShot, index: int) -> None:
        # 後続の保存待ちと名前が重なるときは、後ろから付け替える。
        renumbered = [(shot, index)]
        for pending in self.pending.values():
            if pending.index > index:
                break
            index += 1
            renumbered.append((pending, index))
        names = {}
        for pending, new_index in reversed(renumbered):
            old, new = f"{pending.index:04d}", f"{new_index:04d}"
            self.detector.rebind(old, new)
            names[old] = new
            pending.index = new_index
            pending.info["file"] = f"{new}.jpg"
        self.last_shot_name = names.get(self.last_shot_name, self.last_shot_name)
        self.pending = {pending.index: pending for pending in self.pending.values()}
        self.next_index = max(self.next_index, index + 1)
        for item in self.save_queue:
            if isinstance(item, PendingVisit):
                item.name = names.get(item.name, item.name)
                item.latest = names.get(item.latest, item.latest)
            elif isinstance(item, PendingShot) and item.replace in names:
                item.replace = names[item.replace]
                item.index = int(item.replace)
                item.info["file"] = f"{item.replace}.jpg"

    def _save_visit(self, visit: PendingVisit) -> None:
        with self.shot_lock:
            if not (self.raw_dir / f"{visit.name}.jpg").is_file():
                return
            with self.changed:
                previous_ledger = self.ledger
            try:
                data = page_ledger.record_visit(self.book_dir, visit.name, session=self.session, latest=visit.latest)
            except ValueError:
                with self.changed:
                    if self.last_visit is visit:
                        self.visit_pending = visit
                        if self.ledger is not None and self.ledger is not previous_ledger:
                            self._retry_visit(self.ledger)
                    self.changed.notify_all()
                return
            except OSError:
                with self.changed:
                    if self.last_visit is visit:
                        self.last_visit = None
                return
            self._update_ledger(data)
            with self.changed:
                self.clear_pending = False
                if not self.visits or self.visits[-1] != visit.name:
                    self.visits.append(visit.name)
                self.changed.notify_all()

    def _prune_clear_targets(self) -> None:
        if self.ledger is None:
            return
        visit = self.ledger.get("visit", {})
        current = visit.get("shot"), visit.get("at")
        # 現在の訪問と別の訪問（同じ番号の新しい訪問を含む）への解除は不要。
        self.clear_targets = {
            (shot, at) for shot, at in self.clear_targets
            if (shot, at) == current or (at is None and shot == current[0])
        }

    def _retry_clears(self, t: float) -> None:
        """解除の失敗を、状態にかかわらず 5 秒ごとに入れ直す。"""
        self._prune_clear_targets()
        if t < self.last_clear_request + 5:
            return
        requested = False
        if self.clear_pending:
            if self.last_visit is not None:
                self.clear_pending = False
            else:
                self.save_queue.append(ClearVisit())
                self.visit_pending = None
                self.clear_pending = False
                requested = True
        for name, at in sorted(self.clear_targets, key=lambda target: (target[0], target[1] or "")):
            self.save_queue.append(ClearVisit(name, at))
            requested = True
        if requested:
            self.last_clear_request = t

    def _clear_visit(self, item: ClearVisit) -> None:
        try:
            data = page_ledger.clear_visit(self.book_dir, shot=item.shot, at=item.at)
        except OSError:
            with self.changed:
                if item.shot is None:
                    self.clear_pending = True
                else:
                    self.clear_targets.add((item.shot, item.at))
                self.changed.notify_all()
            return
        except ValueError:
            pass
        else:
            self._update_ledger(data)
        with self.changed:
            if item.shot is None:
                self.clear_pending = False
            else:
                self.clear_targets.discard((item.shot, item.at))

    @staticmethod
    def _thumbnail(small: np.ndarray) -> bytes:
        height, width = small.shape[:2]
        thumb = cv2.resize(small, (240, max(1, round(240 * height / width))), interpolation=cv2.INTER_AREA)
        return jpeg_bytes(thumb, 80)

    def _record_quality(self, shot, name, blur, quality, *, replaced: bool) -> None:
        if self.record:
            self.record_queue.append((None, {
                "event": "quality", "i": shot.frame_index, "shot": name,
                "blur": blur, "score": quality["score"], "replaced": replaced,
            }))
            self.changed.notify_all()

    def _save_candidate(self, shot: PendingShot, config) -> None:
        name = shot.replace
        filename = f"{name}.jpg"
        destination = self.raw_dir / filename
        if not destination.is_file():
            return
        blur = round(detect.blur_score(shot.frame), 3)
        quality = detect.shot_quality(blur, shot.info["features"], config)
        with self.changed:
            old = self.quality.get(name)
        if old is None:
            image = self._read_shot(name)
            if image is None:
                with self.changed:
                    self._record_quality(shot, name, blur, quality, replaced=False)
                return
            features, _, _ = detect.frame_features(detect.downscale(image), config)
            old = detect.shot_quality(detect.blur_score(image), features, config)
            with self.changed:
                if destination.is_file():
                    self.quality[name] = old
                    self.detector.set_needs_better(name, not old["good"])

        replaced = False
        if detect.better(quality, old, config):
            if self._same_spread(name, shot.small, config):
                replaced = self._replace_candidate(shot, destination, blur, quality, old, config)
            else:
                with self.changed:
                    self.candidates_rejected += 1
        with self.changed:
            self._record_quality(shot, name, blur, quality, replaced=replaced)

    def _remember_small(self, name: str, small: np.ndarray) -> None:
        """置き換え候補の照合に使う縮小画像を、上限つきで覚える（batch は候補がないので覚えない）。"""
        if self.mode == "batch":
            return
        self.smalls[name] = small
        self.smalls.move_to_end(name)
        while len(self.smalls) > SMALL_CACHE_SIZE:
            self.smalls.popitem(last=False)

    def _same_spread(self, name: str, small: np.ndarray, config) -> bool:
        """候補のフレームが、いまの画像と見開きの全体で同じかを確かめる。"""
        with self.changed:
            current = self.smalls.get(name)
            if current is not None:
                self.smalls.move_to_end(name)
        if current is None:
            image = self._read_shot(name)
            if image is None:
                return False
            current = detect.downscale(image)
        return detect.same_spread(small, current, config)

    @staticmethod
    def _replace_with_retry(source: Path, destination: Path) -> None:
        # Windows でページ番号の読み取り中にファイルが開かれていることがある。
        for attempt in range(5):
            try:
                os.replace(source, destination)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1)

    def _replace_candidate(self, shot, destination, blur, quality, old, config) -> bool:
        temporary = None
        try:
            fd, temporary_name = tempfile.mkstemp(suffix=".tmp", dir=self.raw_dir)
            temporary = Path(temporary_name)
            os.close(fd)
            capture.save_jpeg(shot.frame, temporary)
            thumbnail = self._thumbnail(shot.small)
            with self.shot_lock:
                if not destination.is_file():
                    return False
                archive = None
                try:
                    if config.keep_replaced:
                        directory = self.raw_dir / "_replaced"
                        directory.mkdir(exist_ok=True)
                        number = 1
                        backup = directory / f"{shot.replace}-{number}.jpg"
                        while backup.exists():
                            number += 1
                            backup = directory / f"{shot.replace}-{number}.jpg"
                        archive = backup
                        shutil.copy2(destination, archive)
                    self._replace_with_retry(temporary, destination)
                except OSError:
                    if archive is not None:
                        with suppress(OSError):
                            archive.unlink(missing_ok=True)
                    return False
                # ページ番号は引き継ぎ、補正と OCR は次の process.py で画像の sha256 の違いからやり直す。
                guide = shot.info.get("guide")
                self._save_guide(shot.replace, guide)
                filename = destination.name
                features = detect.describe_page(shot.small, config)
                with self.changed:
                    for info in self.shots:
                        if info["file"] == filename:
                            info.update(blur=blur, blurry=blur > config.blur_max, quality=quality, guide=guide,
                                        improved=info.get("improved", 0) + 1)
                            break
                    self.thumbs[filename] = thumbnail
                    self._remember_small(shot.replace, shot.small)
                    self.improved.append({
                        "file": filename, "from": old["score"], "to": quality["score"],
                        "blur_from": old["blur"], "blur_to": quality["blur"],
                        "replaced": archive.relative_to(self.book_dir).as_posix() if archive is not None else None,
                    })
                    self.quality[shot.replace] = quality
                    self.detector.set_needs_better(shot.replace, not quality["good"])
                    self.detector.replace_features(shot.replace, features)
                    self.changed.notify_all()
                return True
        except OSError:
            return False
        finally:
            if temporary is not None:
                with suppress(OSError):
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
    page = PAGE_HTML.replace("__SCAN_TOKEN__", token).replace("__SCAN_MODE__", scanner.mode).encode("utf-8")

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
  body[data-mode="reading"] .view::after { border-width: .15rem; border-color: #97f0bb66; }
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
  #warnings, #error, figcaption.blurry { color: #ffcb91; }
  #thumbs { display: flex; gap: .75rem; overflow-x: auto; padding-bottom: .5rem; }
  figure { margin: 0; flex: 0 0 8rem; }
  figure img { display: block; width: 100%; aspect-ratio: 4 / 3; object-fit: contain;
               border: 1px solid #3a414a; border-radius: .35rem; background: #0c0e10; }
  figcaption { margin-top: .25rem; color: #b7c0ca; font-size: .8rem; }
</style>
</head>
<body data-mode="__SCAN_MODE__">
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
const attentionLabels = {
  edge: "本が画面の端にかかっています。本を内側に動かしてください",
  dark: "照明が暗すぎます",
  lost: "本が見えません。続けるときは本をカメラの下に置いてください"
};
const reading = document.body.dataset.mode === "reading";
const el = id => document.getElementById(id);
const view = el("view"), placeholder = el("placeholder");
let preview = el("preview"), previewPending = false;
const state = el("state"), count = el("count"), fps = el("fps"), warnings = el("warnings");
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
  if (!reading) playTone(1200, .12);
}

function playTone(frequency, duration) {
  if (sound?.state !== "running") return;
  const tone = sound.createOscillator();
  const gain = sound.createGain();
  tone.frequency.value = frequency;
  gain.gain.value = 0.1;
  tone.connect(gain).connect(sound.destination);
  tone.start();
  tone.stop(sound.currentTime + duration);
}

function finish() {
  stopped = true;
  stop.disabled = retake.disabled = audio.disabled = true;
  state.textContent = "停止しました。このタブを閉じてください";
  state.dataset.state = "";
  warnings.textContent = fps.textContent = "";
  if (preview.hidden) placeholder.textContent = "停止しました";
}

function updateThumbnails(names, blurryNames, improvements) {
  const key = JSON.stringify([names, blurryNames, improvements]);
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
    updateThumbnails(status.shots, reading ? [] : status.blurry, status.improvements);
    if (status.phase === "stopping") {
      finish();
      return;
    }
    const displayState = reading && status.state === "hand" ? "settling" : status.state;
    state.textContent = states[displayState] ?? "準備中";
    state.dataset.state = displayState ?? "";
    fps.textContent = status.phase === "running" ? status.fps.toFixed(1) + " fps" : "";
    const labels = reading
      ? status.attention.map(warning => attentionLabels[warning])
      : [...status.warnings.filter(warning => !status.attention.includes(warning))
          .map(warning => warningLabels[warning] ?? warning),
         ...status.attention.map(warning => attentionLabels[warning])];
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
    parser.add_argument(
        "--mode", choices=("reading", "batch"), default="reading",
        help="reading は読みながら撮る（撮れた音と、ぼけ・手の警告を出さない）、batch はまとめて撮る（今までの動作）",
    )
    parser.add_argument("--no-record", action="store_true", help="縮小映像と判定を録画しない")
    parser.add_argument("--max-seconds", type=float, help="起動から指定した秒数で停止する")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.invalid("--port は 1 から 65535 にしてください")
    if args.max_seconds is not None and (not math.isfinite(args.max_seconds) or args.max_seconds < 0):
        parser.invalid("--max-seconds は 0 以上の有限の秒数にしてください")
    return args


def run(args: argparse.Namespace) -> int:
    scanner = Scanner(cli.resolve_books_dir(args.books_dir) / args.book, record=not args.no_record, mode=args.mode)
    with capture.book_lock(scanner.book_dir):
        return _run_locked(scanner, args)


def make_detector(config: detect.Config, mode: str) -> tuple[detect.Detector, detect.Config]:
    """モードに合う Detector と、それが使う設定を返す。

    batch は直近 dedupe_window 枚との照合と新規撮影だけを行う。追加の照合
    （台帳の候補、この回の古い撮影）をしないよう ledger_candidates を 0 にし、
    候補の撮影と置き換えも行わない（improve_max を 0 にする）。記録する設定も実際の値にして replay で再現できるようにする。
    """
    if mode == "batch":
        config = replace(config, ledger_candidates=0, improve_max=0)
    return detect.Detector(config, improve=mode != "batch"), config


def _run_locked(scanner: Scanner, args: argparse.Namespace) -> int:
    started = time.perf_counter()

    def read():
        try:
            config = detect.load_config(args.config)
            detector, config = make_detector(config, args.mode)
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
