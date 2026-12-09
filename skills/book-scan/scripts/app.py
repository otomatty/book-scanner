# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "cv2-enumerate-cameras",
#   "send2trash",
#   "anthropic",
# ]
# ///
"""本棚から読書を始め、撮影とページの台帳をローカル画面で見る。"""
from __future__ import annotations

import argparse
import copy
import dataclasses
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections import defaultdict
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import groupby
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import bookinfo  # cv2 を読むモジュールより先に環境変数を設定するもの（bookinfo、capture）を import する
import capture
import cli
import correct
import cv2
import detect
import katex_assets
import ledger
import numpy as np
import ocr
import page_input
import pagenum
import scan

UI_DIR = Path(__file__).with_name("app_ui")
MAX_JSON_BYTES = 64 * 1024
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
# 再現の HTML（rebuild.py）は同じ本の katex/ と figures/ のファイルを相対パスで読む。
BOOK_HTML_CSP = (
    "default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; script-src 'self' 'unsafe-inline'; "
    "frame-ancestors 'self'"
)
SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
REVIEW_PAGE_RE = re.compile(r"[0-9]{4}[LR]?")
DECISIONS = ("ok", "later", "retake")
PAPER_NAMES = ("A4", "A5", "B5", "Letter")
DEFAULT_PAPER = "A4"
BOOK_FILE_ROUTE = re.compile(r"/book/([^/]+)/(pages|html|figures|raw|pdf|md|katex/fonts|katex)/([^/]+)")
SHOT_ID_RE = re.compile(r"[0-9]{4}")
CAPTURE_KINDS = ("retake", "fill")
RAW_THUMB_WIDTH = 480
RAW_THUMB_CACHE_SIZE = 64
BOOK_FILE_NAMES = {
    "raw": re.compile(r"[0-9]{4}\.jpg"),
    "pages": re.compile(r"[0-9]{4}[LR]?\.png"),
    "html": re.compile(r"[0-9]{4}[LR]?(\.html|\.fallback\.jpg)"),
    "figures": re.compile(r"[0-9]{4}[LR]?-[A-Za-z0-9_.-]+\.(png|jpg|jpeg|svg)"),
    "pdf": re.compile(r"book\.pdf"),
    "md": re.compile(r"book\.md"),
    "katex": re.compile(r"katex\.min\.(js|css)"),
    "katex/fonts": re.compile(katex_assets.FONT_NAME),
}
BOOK_FILE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml",
    ".html": "text/html; charset=utf-8", ".pdf": "application/pdf", ".md": "text/plain; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".woff2": "font/woff2",
}
ATTENTION = {
    "lost": ("カメラが本を見失いました", "本をマットの中央に戻してください"),
    "edge": ("本が画面の端にかかっています", "本をマットの中央に寄せてください"),
    "dark": ("照明が暗い", "本に照明を当ててください"),
}
COVER_SIDES = ("front", "back")
COVER_MIN_AREA = 0.10
COVER_MIN_ASPECT, COVER_MAX_ASPECT = 0.4, 1.3
COVER_TRIM = 0.005
COVER_JPEG_QUALITY = 92
REGISTER_CAMERA_STAGES = ("mat", "front", "back")  # カメラで撮っている段
COVER_THUMB_WIDTH = 240
COVER_MAX_WIDTH = 1600
REGISTER_PREFIX = ".register-"
REGISTERING_PREFIX = ".registering-"  # 公開前の作業フォルダの一時名（起動時の掃除の対象にならない）
REGISTERING_STALE_S = 60
TRASH_DIR = ".trash"
META_FIELD_MAX = 200
MAX_TOTAL_PAGES = bookinfo.MAX_TOTAL_PAGES
REGISTER_MESSAGES = {
    "mat": "カメラの下に何も置かずに、少し待ってください",
    "front": "表紙をカメラに見せてください",
    "back": "本を裏返して、裏表紙をカメラに見せてください",
    "lookup": "書誌を調べています",
    "needs_input": "書名を確かめてください",
    "done": "登録しました",
}
SHUTDOWN_STOP_TIMEOUT = 30
PAGENUM_JOIN_TIMEOUT = 20
PENDING_FILE = "app_pending.json"
ISSUED_FILE = "app_issues.json"
NDL_UNREACHABLE_MESSAGE = "国立国会図書館サーチにつながらなかったので、書誌を入れてください"
PROCESSING_LOCK = "processing.lock"  # 古い名前（読むだけ）。今は持ち主ごとの processing-<pid>.lock
PROCESSING_MARKS = "processing-*.lock"
_SAVE_UNFINISHED = "撮影の保存が終わらないまま終了しました。本のフォルダの scan.lock が残っていれば削除してください"


def _effective_paper(value):
    return value if value in PAPER_NAMES else DEFAULT_PAPER


def attention_notice(status: dict):
    """Scanner の知らせ（配列）を、画面に出す 1 件に変える。"""
    codes = status.get("attention") or []
    for code, (title, instruction) in ATTENTION.items():
        if code in codes:
            return {"code": code, "title": title, "instruction": instruction}
    return None


class ArmedDetector:
    """めくる動き（moving か hand）を一度見るまで、撮影の判定を取り下げる（8-57）。

    場面に入ったときに開いているページを撮らないための包み。中の検知器は撮ったつもりで
    同じページの記録を持つので、開いていたページを後で二重に撮らない。
    forget_suppressed を付けると（表紙の登録）、取り下げた撮影を armed になった時点で内側の記録から消す。
    置き直した同じ表紙を、記録との照合で撮れなくならないようにするため。
    """

    def __init__(self, inner, forget_suppressed=False):
        self.inner = inner
        self.armed = False
        self._forget = forget_suppressed
        self._suppressed = 0

    def update(self, t, small):
        decision = self.inner.update(t, small)
        if decision.state in ("moving", "hand") and not self.armed:
            self.armed = True
            while self._suppressed > 0:
                self._suppressed -= 1
                self.inner.undo_last()
        if not self.armed and decision.capture:
            if self._forget:
                self._suppressed += 1
            return dataclasses.replace(decision, capture=False)
        return decision

    def __getattr__(self, name):
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)


COVER_CHANGE_PIXEL_DIFF = 20  # 基準の画面と比べて「変わった画素」とみなす灰色の差
COVER_CHANGE_MIN = 0.08  # 変わった画素が画面のこの割合以上なら、何かが置かれたとみなす
COVER_LIFT_MIN = 0.3  # 動いている間の差の最大がこの割合以上なら、本を持ち上げた・裏返したとみなす
COVER_EMPTY_UNIFORM = 0.9  # 最初の画面のこの割合以上が一様なら、空のマットらしいとみなす
COVER_STATES = ("dark", "no_book", "hand")  # 白いページの判定が本を見つけられなかった状態（紙の中の肌色の印刷も hand になる）


class CoverDetector:
    """表紙用の検知器。白いページの判定で撮れなければ、色に頼らず「置かれて止まった」ことで撮る。

    色の濃い表紙は白い紙の面積に数えられず、detect.Detector は no_book のままになる。
    内側の判定が撮るならそのまま返す。dark、no_book、hand のときだけ、内側が求めた動き（motion）が
    config.motion_max を超えれば moving、超えない状態が config.still_s 続き、かつ場面に入ったときの
    最初のフレーム（基準）と灰色で十分に違うか、直前の動きの間に基準との差が COVER_LIFT_MIN 以上に
    なった（持ち上げ・裏返しで似た色の本に替わった）なら、1 回だけ撮る。動きを見るまで次は撮らない。
    撮らずに静止が続いた画面（空のマットなど）と、撮った画面は、新しい基準にする。
    hand は動きが無いとき settling として返す（ArmedDetector が動きとみなさないため）。
    mat（何も置かれていないマットの灰色の縮小画面）を渡すと、それに近い静止画面は何も置かれていない
    とみなして撮らない。mat_found には、撮れた時点でマットだと分かった画面が入る。
    mat を渡されていないときは、動きの間に差が COVER_LIFT_MIN 以上になった（持ち上げた）あとの最初の静止を
    撮らず、空のマットの候補（_mat_candidate）にして基準にする（最初の画面がほぼ一様なら、それを最初から
    候補にする）。持ち上げの大きさが足りなくても、静止した画面がほぼ一様（_looks_empty）なら同じく撮らず候補にする。
    次に動いて止まったとき、候補と
    COVER_CHANGE_MIN 以上違えば撮り（候補を mat_found にする）、近ければ撮らない。
    """

    def __init__(self, config, inner=None, mat=None):
        self.config = config
        self.inner = inner if inner is not None else detect.Detector(config)
        self._mat = mat
        self.mat_found = None
        self._mat_candidate = None  # mat が分からないとき、持ち上げのあとの最初の静止画面（空のマットかもしれない）
        self._first = None
        self._base = None
        self._still_since = None
        self._fired = False
        self._peak = 0.0  # 直前の動きの間の、基準との差の最大
        self._own_last = False  # 直前の撮影がこの検知器の判定か（内側は撮ったことを知らない）
        self._mat_before = self._NO_NOTE  # 直前の撮影の直前の mat_found（取り消しで戻す）

    _NO_NOTE = object()

    @staticmethod
    def _diff(a, b):
        if a.shape != b.shape:
            return 1.0
        return float(np.count_nonzero(cv2.absdiff(a, b) > COVER_CHANGE_PIXEL_DIFF)) / a.size

    @staticmethod
    def _looks_empty(gray):
        """画面のほとんどが一様（ほぼ同じ灰色）なら、何も置かれていないマットらしい。"""
        gray = gray.astype(np.int16)
        return float(np.count_nonzero(np.abs(gray - int(np.median(gray))) <= COVER_CHANGE_PIXEL_DIFF)) / gray.size >= COVER_EMPTY_UNIFORM

    def _note_capture(self, gray):
        if self._mat is not None:
            return
        if self._mat_candidate is not None:
            if self._diff(gray, self._mat_candidate) >= COVER_CHANGE_MIN:
                self.mat_found = self._mat_candidate
        elif (self._first is not None and self._looks_empty(self._first)
              and self._diff(gray, self._first) >= COVER_CHANGE_MIN):
            self.mat_found = self._first

    def update(self, t, small):
        decision = self.inner.update(t, small)
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        if self._first is None:
            self._first = gray
            if self._mat is None and self._looks_empty(gray):
                self._mat_candidate = gray
        if decision.capture:
            self._own_last = False
            self._mat_before = self.mat_found
            self._note_capture(gray)
            return decision
        if self._base is None or self._base.shape != gray.shape:
            self._base = gray
        if decision.state not in COVER_STATES:
            self._still_since = None
            return decision
        features = dict(decision.features)
        change = self._diff(gray, self._base)
        if features.get("motion", 0.0) > self.config.motion_max:
            self._still_since = None
            self._fired = False
            self._peak = max(self._peak, change)
            return dataclasses.replace(decision, state="moving", features=features)
        state = "settling" if decision.state == "hand" else decision.state
        if self._still_since is None:
            self._still_since = t
        features["cover_change"] = change
        if t < self._still_since + self.config.still_s or self._fired:
            return dataclasses.replace(decision, state=state, features=features)
        reference = self._mat if self._mat is not None else self._mat_candidate
        empty = reference is not None and self._diff(gray, reference) < COVER_CHANGE_MIN
        if empty or (change < COVER_CHANGE_MIN and self._peak < COVER_LIFT_MIN):
            self._base = gray
            self._peak = 0.0
            return dataclasses.replace(decision, state=state, features=features)
        if reference is None and (self._peak >= COVER_LIFT_MIN or self._looks_empty(gray)):
            # マットが分からないまま持ち上げた、または静止した画面がほぼ一様。空のマットかもしれないので撮らず、候補にして基準にする。
            self._mat_candidate = gray
            self._base = gray
            self._peak = 0.0
            return dataclasses.replace(decision, state=state, features=features)
        self._base = gray
        self._peak = 0.0
        self._fired = True
        self._own_last = True
        self._mat_before = self.mat_found
        self._note_capture(gray)
        return dataclasses.replace(decision, state="captured", capture=True, features=features)

    def bind_last(self, name):
        if not self._own_last:
            self.inner.bind_last(name)

    def undo_last(self):
        if self._mat_before is not self._NO_NOTE:
            self.mat_found = self._mat_before
            self._mat_before = self._NO_NOTE
        if self._own_last:
            # 内側には取り消す撮影がない。次に動きを見るまで撮らない。
            self._own_last = False
            self._still_since = None
        else:
            self.inner.undo_last()

    def __getattr__(self, name):
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)


class MatDetector:
    """空のマットを覚える段の検知器。何も置かれていない静止画面を 1 回だけ「撮る」。

    detect.Detector を内側に持ち、その motion だけを使う（内側の撮影の判定は使わない）。
    内側の状態が dark でなく、motion が config.motion_max 以下の状態が config.still_s 続いたら、
    その画面を CoverDetector と同じ前処理（縮小画面の灰色とぼかし）で mat_found に入れて撮る。
    動いている間は moving。撮ったあとは次の動きまで撮らない。
    最初のフレーム（dark でないもの）が CoverDetector._looks_empty を満たさない（模様がある、本が置かれたまま）ときは、
    最初から静止していても撮らず、一度動き（motion が config.motion_max を超える）を見るまで待つ。本を覚えないため。
    模様のあるマットで何も置いていなければ動きが来ないので、利用者が ManualTrigger（手で覚える）で撮る。
    内側は撮ったことを知らないので、bind_last と undo_last は何もしない。
    """

    def __init__(self, config, inner=None):
        self.config = config
        self.inner = inner if inner is not None else detect.Detector(config)
        self.mat_found = None
        self._armed = None  # None: 最初のフレームをまだ見ていない
        self._still_since = None
        self._fired = False

    @staticmethod
    def _gray(small):
        return cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)

    def update(self, t, small):
        decision = self.inner.update(t, small)
        features = dict(decision.features)
        if decision.state == "dark":
            self._still_since = None
            return dataclasses.replace(decision, capture=False, features=features)
        if self._armed is None:
            self._armed = CoverDetector._looks_empty(self._gray(small))
        if features.get("motion", 0.0) > self.config.motion_max:
            self._still_since = None
            self._fired = False
            self._armed = True
            return dataclasses.replace(decision, state="moving", capture=False, features=features)
        if self._still_since is None:
            self._still_since = t
        if t < self._still_since + self.config.still_s or self._fired or not self._armed:
            return dataclasses.replace(decision, state="settling", capture=False, features=features)
        self._fired = True
        self.mat_found = self._gray(small)
        return dataclasses.replace(decision, state="captured", capture=True, features=features)

    def note_manual(self, small):
        """手で撮った画面を、空のマットとして覚える。"""
        self.mat_found = self._gray(small)

    def bind_last(self, name):
        pass

    def undo_last(self):
        pass

    def __getattr__(self, name):
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)


class ManualTrigger:
    """「撮る」ボタンの頼みを受ける包み。request() のあとの次の update で、内側が撮らなくても 1 回撮る。

    内側（ArmedDetector など）の判定は先に受ける。内側が note_manual(small) を持てば、手で撮った画面を知らせる
    （MatDetector は、その画面を mat_found にする）。手で撮った撮影は内側が知らないので、bind_last と
    undo_last は内側に渡さない。
    頼みの印は、画面のスレッド（request）と撮影のスレッド（update）が読み書きするので、Lock で守る。
    """

    def __init__(self, inner):
        self.inner = inner
        self._lock = threading.Lock()
        self._requested = False
        self._manual_last = False

    def request(self):
        with self._lock:
            self._requested = True

    def update(self, t, small):
        decision = self.inner.update(t, small)
        with self._lock:
            requested, self._requested = self._requested, False
        if decision.capture:
            self._manual_last = False
            return decision
        if not requested:
            return decision
        self._manual_last = True
        note = getattr(self.inner, "note_manual", None)
        if note is not None:
            note(small)
        return dataclasses.replace(decision, state="captured", capture=True)

    def bind_last(self, name):
        if not self._manual_last:
            self.inner.bind_last(name)

    def undo_last(self):
        if self._manual_last:
            self._manual_last = False
        else:
            self.inner.undo_last()

    def __getattr__(self, name):
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)


class CameraHub:
    """カメラを一つのスレッドで開き、撮影中だけフレームを引き渡す。"""

    def __init__(self, factory=None):
        self.factory = factory or capture.Camera
        self.changed = threading.Condition()
        self.latest = None
        self.sequence = 0
        self.consumed = None
        self.state = "opening"
        self.error = None
        self.thread = None
        self.closing = False

    def open(self, quitting):
        with self.changed:
            if self.thread is None or self.state == "error":
                self.state, self.error, self.latest = "opening", None, None
                self.thread = threading.Thread(target=self._read, daemon=True)
                self.thread.start()
            while self.state == "opening" and not quitting.is_set():
                self.changed.wait(0.1)
            if quitting.is_set():
                raise RuntimeError("画面を終了しています")
            if self.error is not None:
                raise self.error

    def _read(self):
        try:
            with self.factory() as camera:
                camera.wait_until_settled()
                with self.changed:
                    self.state = "ready"
                    self.changed.notify_all()
                while True:
                    with self.changed:
                        self.changed.wait_for(lambda: self.closing or self.consumed is None
                                              or self.consumed == self.sequence)
                        if self.closing:
                            return
                    frame = camera.read()
                    with self.changed:
                        self.latest = frame
                        self.sequence += 1
                        self.changed.notify_all()
        except Exception as exc:
            with self.changed:
                self.error = exc
                self.state = "error"
                self.changed.notify_all()

    def _frames(self, stop, sequence):
        while not stop.is_set():
            with self.changed:
                self.changed.wait_for(
                    lambda: stop.is_set() or self.closing or self.error is not None
                    or sequence != self.sequence,
                    timeout=0.1,
                )
                if stop.is_set() or self.closing:
                    return
                if self.error is not None:
                    raise self.error
                if sequence == self.sequence:
                    continue
                sequence, frame = self.sequence, self.latest
                self.consumed = sequence
                self.changed.notify_all()
            yield frame

    @contextmanager
    def source(self, stop):
        with self.changed:
            sequence = self.consumed = self.sequence
        try:
            yield self._frames(stop, sequence)
        finally:
            with self.changed:
                self.consumed = None
                self.changed.notify_all()

    def close(self):
        with self.changed:
            self.closing = True
            self.changed.notify_all()
        if self.thread is not None:
            # カメラのドライバー内で読み取りが止まっても画面は終了できる。
            self.thread.join(timeout=1)

STEPS = ("correct", "ocr", "rebuild", "refine", "ledger", "export", "issues", "markdown")
STEP_LINE = re.compile(r"\[process\] (\w+): ")
SCRIPTS_DIR = Path(__file__).resolve().parent


def build_command(book, books_dir, pages=None):
    """裏の処理の子プロセスのコマンド。pages が None なら全体（PDF と Markdown まで）。"""
    script = str(SCRIPTS_DIR / "process.py")
    uv = shutil.which("uv")
    # app.py の環境には anthropic や playwright がないため、uv で process.py の依存を使う。
    command = [uv, "run", script] if uv else [sys.executable, script]
    # 先頭が - の値も受け付けられるよう、値はすべて = で結ぶ（process.option_args と同じ）。
    command += [f"--book={book}", f"--books-dir={books_dir}"]
    if pages is not None:
        command += [f"--pages={','.join(pages)}", "--no-export"]
    nice = shutil.which("nice") if os.name == "posix" else None
    return [nice, "-n", "10", *command] if nice else command


def _last_json(text):
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith("{"):
            try:
                data = json.loads("\n".join(lines[index:]))
            except ValueError:
                continue
            return data if isinstance(data, dict) else None
    return None


PURGE_DIRS = ("pages", "layout", "layout/ndlocr", "html", "figures", "refine")
PAGE_ID = re.compile(r"[0-9]{4}[LR]?")
EXCLUDED_DIR = "_excluded"


def shot_pages(shot, labels, page_ids):
    pages = [page for page in (shot, f"{shot}L", f"{shot}R") if page in labels or page in page_ids]
    return [{"page": page, "label": labels.get(page)} for page in (pages or [shot])]


def has_book_pages(path, *, other_than=None):
    return any(file.stem[:4] != other_than and pattern.fullmatch(file.stem) and file.is_file()
               for folder, extension, pattern in (("raw", "jpg", SHOT_ID_RE), ("pages", "png", PAGE_ID))
               for file in (path / folder).glob(f"*.{extension}"))


def purge_orphans(book_dir, decisions_lock=None):
    """raw/<番号>.jpg がなくなった撮影の派生物を消し、消したページ ID の一覧を返す。

    decisions_lock は review/decisions.json の読み書き全体を守る鍵（App と同じもの）。"""
    book_dir = Path(book_dir)
    try:
        shots = {path.name[:4] for path in (book_dir / "raw").iterdir()
                 if scan.SHOT_NAME.fullmatch(path.name)}
    except OSError:
        return []
    # raw が空（移動中や読み取りの失敗かもしれない）のときは、何も消さない。
    if not shots:
        return []
    removed = set()
    for name in PURGE_DIRS:
        directory = book_dir / name
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            found = PAGE_ID.match(path.name)
            if found is None or path.name[:4] in shots or not path.is_file():
                continue
            try:
                path.unlink()
            except OSError:
                continue
            removed.add(found[0])
    if removed:
        with decisions_lock if decisions_lock is not None else nullcontext():
            _forget_removed_decisions(book_dir, removed)
    return sorted(removed)


def _forget_removed_decisions(book_dir, removed):
    decisions = book_dir / "review" / "decisions.json"
    data = read_json(decisions, {})
    if not isinstance(data, dict):
        return
    changed = False
    for holder in (data, data.get("pages")):
        if isinstance(holder, dict):
            for page in [key for key in holder if key in removed]:
                del holder[page]
                changed = True
        elif isinstance(holder, list):
            kept = [row for row in holder
                    if not (isinstance(row, dict) and row.get("page") in removed)]
            if len(kept) != len(holder):
                data["pages"] = kept
                changed = True
    if changed:
        write_json(decisions, data)


def _iso_local(seconds):
    """UNIX 秒を現地時刻の ISO 文字列にする。負の値や変換できない値でも例外にせず、UTC のまま返す。"""
    utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    try:
        return utc.astimezone().isoformat()
    except (OSError, OverflowError, ValueError):
        return utc.isoformat()


def _win_flag(name, default):
    return getattr(subprocess, name, default)


_JOBS = {}  # Windows のみ: 親の pid -> Job Object のハンドル
_JOBS_LOCK = threading.Lock()


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _attach_job(proc):
    """Windows で、起動した親を Job Object に入れる。子孫はジョブを引き継ぐ。失敗しても起動は続ける。"""
    if os.name != "nt":
        return
    handle = getattr(proc, "_handle", None)
    if handle is None:
        return
    job = None
    k32 = None
    try:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = _kernel32()
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError
        if not k32.AssignProcessToJobObject(job, int(handle)):
            raise OSError
    except Exception:
        # ctypes の引数の不一致なども含め、何があってもジョブなしで続ける（起動は失敗させない）。
        if job and k32 is not None:
            with suppress(Exception):
                k32.CloseHandle(job)
        return
    with _JOBS_LOCK:
        _JOBS[proc.pid] = job


def _terminate_job(pid):
    """pid のジョブが登録されていれば、鍵の中で止める。止められたら True。

    ハンドルの取得から止めるまでを、_release_job の CloseHandle と同じ鍵の中で行う
    （閉じたあとのハンドルに操作が及ばないように）。TerminateJobObject は待たない。
    """
    with _JOBS_LOCK:
        job = _JOBS.get(pid)
        if job is None:
            return False
        try:
            return bool(_kernel32().TerminateJobObject(job, 1))
        except Exception:
            return False


def _release_job(pid, *, terminate=False):
    """ジョブのハンドルを閉じる。terminate なら、残った子孫も止める。止められたら True。"""
    with _JOBS_LOCK:
        job = _JOBS.pop(pid, None)
        if job is None:
            return False
        done = False
        with suppress(Exception):
            k32 = _kernel32()
            if terminate:
                done = bool(k32.TerminateJobObject(job, 1))
            k32.CloseHandle(job)
        return done


def _stop_tree(proc, *, force):
    """裏の処理を、その子孫ごと止める（穏やかに、force なら強制で）。"""
    if os.name == "nt":
        # 窓のない処理は穏やかに止められないので、force に関わらず木ごと強制で止める。
        # (a) 親が生きているうちに taskkill で木をたどる。ジョブに入る前に生まれた孫もここで止まる。
        killed = False
        try:
            done = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                  capture_output=True, timeout=10,
                                  creationflags=_win_flag("CREATE_NO_WINDOW", 0x08000000))
            killed = done.returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
        # (b) 成否にかかわらずジョブも止める。親が先に死んでたどれなかった子孫もジョブにいれば止まる。
        stopped = _terminate_job(proc.pid)
        # (c) どちらも失敗したら親だけでも止める。
        if not killed and not stopped:
            with suppress(OSError):
                proc.kill()
        return
    try:
        group = os.getpgid(proc.pid)
    except OSError:
        group = None
    if group is not None:
        try:
            os.killpg(group, signal.SIGKILL if force else signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        return
    with suppress(OSError):
        proc.kill() if force else proc.terminate()


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _reap_tree(pid, grace=5.0):
    """穏やかに止めたあと、親が終わっていても子孫が残っていれば強制で止める。"""
    if pid is None:
        return
    if os.name == "nt":
        # ジョブがあれば、残った子孫ごと止める。
        if _release_job(pid, terminate=True):
            return
        # ジョブがないときは、親の終了だけで省かず /F を送る。
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10,
                           creationflags=_win_flag("CREATE_NO_WINDOW", 0x08000000))
        return
    # start_new_session=True で起動したので、プロセスグループ番号は親の pid。
    deadline = time.monotonic() + grace
    while _group_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if _group_alive(pid):
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)


SHOT_STEM = re.compile(r"\d{4}")


def _pending_on_disk(book_dir, exclude=()):
    """保留のうち raw/<番号>.jpg があり、exclude にないものの番号。"""
    book_dir = Path(book_dir)
    return [name for name in read_pending(book_dir)["shots"]
            if name not in exclude and (book_dir / "raw" / f"{name}.jpg").is_file()]


def _read_issued_rows(book_dir):
    """logs/app_issues.json を {撮影番号: (開始秒, 終わり秒 または None)} に読む。

    値は古い形式の開始時刻だけの文字列か、{"start": 開始, "end": 終わり} のどちらでもよい。"""
    data = read_json(Path(book_dir) / "logs" / ISSUED_FILE, {})
    rows = data.get("shots") if isinstance(data, dict) else None
    found = {}
    for shot, value in (rows.items() if isinstance(rows, dict) else ()):
        if isinstance(value, dict):
            start, end = session_time(value.get("start")), session_time(value.get("end"))
        else:
            start, end = session_time(value), None
        if start is not None:
            found[shot] = (start, end)
    return found


def read_issued(book_dir):
    """logs/app_issues.json を {撮影番号: 確認一覧まで処理が成功したバッチの開始時刻（秒）} に読む。"""
    return {shot: start for shot, (start, _end) in _read_issued_rows(book_dir).items()}


def read_pending(book_dir):
    """logs/app_pending.json を {"finalize": bool, "shots": [撮影番号]} に読む（古い形も受け付ける）。"""
    path = Path(book_dir) / "logs" / PENDING_FILE
    if not path.is_file():
        return {"finalize": False, "shots": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        # 読めない記録は、仕上げが残っているものとして扱う（以前の動き）。
        return {"finalize": True, "shots": []}
    if not isinstance(data, dict):
        return {"finalize": True, "shots": []}
    shots = data.get("shots")
    shots = sorted({name for name in shots if isinstance(name, str) and SHOT_STEM.fullmatch(name)}
                   if isinstance(shots, list) else ())
    return {"finalize": data.get("finalize") is True, "shots": shots}


# ---- 処理の進み具合（GET /api/book/progress）----

PROGRESS_STAGES = (("correct", "補正"), ("ocr", "OCR"), ("rebuild", "再現"), ("refine", "見た目の補正"),
                   ("issues", "確認一覧"))
PROGRESS_HISTORY_MAX = 10
PROGRESS_LOG_WINDOW = (256 * 1024, 16 * 1024 * 1024)  # 末尾から読む幅の最初と上限（バイト）
PROGRESS_ISSUES_LOG_BYTES = 4 * 1024 * 1024
PROGRESS_LOG_NOTE = "詳細は logs/process.jsonl を見てください"
# refine は html を書き換えたあと（記録は書き換えの直前）に終わるので、記録が html より少し古くても済みとみなす。
REFINE_SLACK_NS = 5_000_000_000
ISO_FIELDS_NS = 1_000_000_000


class NotFound(ValueError):
    """本棚にない本（HTTP 404）。"""


def _iso_ns(ns):
    if ns is None:
        return None
    try:
        return datetime.fromtimestamp(ns / ISO_FIELDS_NS).astimezone().isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return None


def _page_stage_files(book_dir, page, issued, raw, checked_pages):
    """1 ページの工程ごとの出力の更新時刻（ns）。無ければ None。

    correct は pages/<P>.png、ocr は layout/<P>.json、rebuild は html/<P>.html、
    refine は html/<P>.refine.json。--no-haiku、Haiku で再現していないページ、
    補正に必要な Haiku を呼べなかった場合などは記録を残さないことがある。
    記録がないときだけ、後続の確認一覧が raw 以降なら html の時刻で済んだとみなす。
    issues はアプリの撮影ごとの記録か、処理ログのページごとの記録。"""
    shot = page[:4]
    png = mtime(book_dir / "pages" / f"{page}.png")
    layout = mtime(book_dir / "layout" / f"{page}.json")
    html = mtime(book_dir / "html" / f"{page}.html")
    sidecar = mtime(book_dir / "html" / f"{page}.refine.json")
    at = issued.get(shot)
    # issued の値は開始秒、または (開始秒, 終わり秒 または None)。
    at, at_end = at if isinstance(at, tuple) else (at, None)
    checked = None if at is None else int(at * ISO_FIELDS_NS)
    if checked is not None and html is not None:
        if at_end is not None:
            if int(at_end * ISO_FIELDS_NS) < html:
                # 記録のあとに html が作り直された（確認一覧の前で失敗した直接実行など）。この記録は html を覆わない。
                checked = None
        elif html > checked:
            # 古い形式は終わりの時刻を持たず、同じバッチで作った html と区別できない。
            # html が開始より後なら記録を使わず、処理ログの成功の記録で確かめられる場合だけ済みにする。
            checked = None
    # アプリの記録は成功したバッチの開始時刻。処理ログの記録（直接実行も含む）は、
    # 開始時刻が raw 以降で、終わりの時刻が html 以降なら有効とし、2 つのうち新しい方を使う。
    logged = checked_pages.get(page)
    if logged is not None and html is not None:
        started, finished, html_sha256 = logged
        if html_sha256 is not None:
            # 新しい記録は確認した html の識別を持つ。アプリの処理も process.py を通るので、
            # このページの記録がハッシュを持つなら、それだけで決める。
            # 一致すれば有効（時刻は比べない）。不一致なら、確認一覧のあとで html が変わったので、
            # アプリの記録（終わりの時刻が html より前に見える）も使わず、済みにしない。
            # ハッシュのない古いログは時刻でしか判断できず、直接実行の作り直しを見分けられない制約がある。
            if _page_html_sha256(book_dir, page) == html_sha256:
                if (raw is None or started >= raw) and (checked is None or started > checked):
                    checked = started
            else:
                checked = None
        else:
            valid = finished >= html
            if valid and (raw is None or started >= raw) and (checked is None or started > checked):
                checked = started
    refine = sidecar
    if (sidecar is not None and html is not None and sidecar < html - REFINE_SLACK_NS
            and not _page_is_haiku_html(book_dir / "html" / f"{page}.html")):
        # Haiku で作った再現でなければ見た目の補正は当てはまらず、古い sidecar は残るだけ。
        refine = None
    if refine is None and checked is not None and (raw is None or checked >= raw):
        refine = html
    return {"correct": png, "ocr": layout, "rebuild": html, "refine": refine, "issues": checked}


@lru_cache(maxsize=512)
def _html_sha256(path, size, mtime_ns):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _page_html_sha256(book_dir, page):
    """html 全体の sha256（確認一覧の成功の記録と比べる）。(パス, サイズ, mtime_ns) で使い回す。"""
    path = book_dir / "html" / f"{page}.html"
    try:
        stat = path.stat()
    except OSError:
        return None
    return _html_sha256(str(path), stat.st_size, stat.st_mtime_ns)


@lru_cache(maxsize=512)
def _html_is_haiku(path, size, mtime_ns):
    # 再現用の依存は、読むときだけ読み込む。読めないときは Haiku の再現として扱う（今までどおり）。
    try:
        from rebuild import _read_rebuild_meta

        return bool(_read_rebuild_meta(Path(path)).haiku)
    except (OSError, ValueError, ImportError, RecursionError, AssertionError, KeyError, TypeError):
        return True


def _page_is_haiku_html(path):
    try:
        stat = path.stat()
    except OSError:
        return True
    return _html_is_haiku(path, stat.st_size, stat.st_mtime_ns)


@lru_cache(maxsize=512)
def _progress_png_source(path, size, mtime_ns):
    source = ocr.source_fingerprint(path)
    if source["bytes"] != size or ocr.source_stat(path) != (size, mtime_ns):
        raise OSError("確認中に補正画像が変わりました")
    return source


@lru_cache(maxsize=512)
def _progress_rebuild_input(path, size, mtime_ns, png_size, png_sha256):
    source = {"bytes": png_size, "sha256": png_sha256}
    if not ocr.layout_matches(path, source):
        return None
    layout = read_json(path, {})
    if layout.get("source") != source or ocr.source_stat(path) != (size, mtime_ns):
        raise OSError("確認中に OCR の記録が変わりました")
    return page_input.html_input(png_sha256, layout["lines"])


def _page_stage_matches(book_dir, page, stage, png_mtime):
    png_path = book_dir / "pages" / f"{page}.png"
    layout_path = book_dir / "layout" / f"{page}.json"
    try:
        size, mtime_ns = ocr.source_stat(png_path)
        if mtime_ns != png_mtime:
            return False
        source = _progress_png_source(png_path, size, mtime_ns)
        if stage == "ocr":
            return ocr.layout_matches(layout_path, source)
        # 再現を中身で確かめるときだけ、再現用の依存を読み込む。
        from rebuild import _read_rebuild_meta

        recorded = _read_rebuild_meta(book_dir / "html" / f"{page}.html").rebuild_input
        if not recorded:
            return False
        layout_size, layout_mtime = ocr.source_stat(layout_path)
        return recorded == _progress_rebuild_input(layout_path, layout_size, layout_mtime,
                                                   source["bytes"], source["sha256"])
    except (OSError, ValueError, ImportError, RecursionError, AssertionError, KeyError, TypeError):
        return False


@lru_cache(maxsize=512)
def _refine_base_matches(html_path, html_size, html_mtime_ns, sidecar_path, sidecar_size, sidecar_mtime_ns):
    # 補正の依存は、読むときだけ読み込む。読めない・壊れているときは一致しない。
    try:
        import hashlib

        import refine

        saved = json.loads(Path(sidecar_path).read_text(encoding="utf-8"))
        recorded = saved.get("base_sha256") if isinstance(saved, dict) else None
        if not isinstance(recorded, str):
            return False
        base = refine.strip_refine(Path(html_path).read_bytes().decode("utf-8"))
        return hashlib.sha256(base.encode("utf-8")).hexdigest() == recorded
    except (OSError, ValueError, ImportError, RecursionError, AssertionError, KeyError, TypeError, AttributeError):
        return False


def _page_refine_matches(book_dir, page):
    """sidecar が html より古くても、sidecar の base_sha256 が今の html（補正を除いた中身）と同じなら True。

    refine は中身が同じなら sidecar を書き直さずに使い回すので、時刻だけでは「古い」ままになる。"""
    html_path = book_dir / "html" / f"{page}.html"
    sidecar_path = book_dir / "html" / f"{page}.refine.json"
    try:
        html_stat, sidecar_stat = html_path.stat(), sidecar_path.stat()
    except OSError:
        return False
    return _refine_base_matches(str(html_path), html_stat.st_size, html_stat.st_mtime_ns,
                                str(sidecar_path), sidecar_stat.st_size, sidecar_stat.st_mtime_ns)


def _stat_key(path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


@lru_cache(maxsize=512)
def _correct_reusable(book_dir, page, raw_key, pages_key, guides_key):
    # 補正の依存は app.py が読み込み済みの correct。raw の中身とガイドが記録と一致すれば補正は再利用される。
    try:
        book = Path(book_dir)
        stem = page[:4]
        source = ocr.source_fingerprint(book / "raw" / f"{stem}.jpg")
        if source["bytes"] != raw_key[0]:
            return False
        guide = correct.read_guides(book / "raw", []).get(stem)
        metadata = read_json(book / "pages" / "pages.json", {})
        return page in correct.existing_page_ids(stem, book / "pages", metadata.get(stem), source, guide)
    except (OSError, ValueError, RecursionError, AssertionError, KeyError, TypeError, AttributeError):
        return False


def _page_correct_matches(book_dir, page):
    """png が raw より古くても、raw の中身とガイドが補正の記録と一致するなら True。

    correct は一致すれば png を書き換えずに成功するので、同じ中身で raw を保存し直しても時刻は古いまま。"""
    raw_key = _stat_key(book_dir / "raw" / f"{page[:4]}.jpg")
    if raw_key is None:
        return False
    return _correct_reusable(str(book_dir), page, raw_key, _stat_key(book_dir / "pages" / "pages.json"),
                             _stat_key(book_dir / "raw" / "guides.json"))


def _page_stage_states(book_dir, page, files, raw):
    """工程ごとの状態（done / waiting / stale）。

    撮り直しで raw が新しければ stale。補正・OCR・再現は時刻が古くても、入力が一致すれば done。"""
    states = {}
    previous = None
    for key, _label in PROGRESS_STAGES:
        at = files[key]
        if key == "correct":
            state = "waiting" if at is None else "stale" if raw is not None and at < raw else "done"
            if state == "stale" and _page_correct_matches(book_dir, page):
                state = "done"
        elif key == "issues":
            state = "waiting" if at is None else "stale" if raw is not None and at < raw else "done"
            if state == "done" and states[previous] != "done":
                state = states[previous]
        elif at is None or states[previous] == "waiting":
            state = "waiting"
        elif states[previous] == "stale":
            state = "stale"
        elif at < files[previous] - (REFINE_SLACK_NS if key == "refine" else 0):
            # refine の記録は html を書き換える直前に書くので、少し古くても済みとみなす。
            state = "stale"
            if ((key in ("ocr", "rebuild") and _page_stage_matches(book_dir, page, key, files["correct"]))
                    or (key == "refine" and _page_refine_matches(book_dir, page))):
                # 中身が同じでも出力時刻は変えない。次の工程は、再利用された出力自身の時刻と比べる。
                state = "done"
        else:
            state = "done"
        states[key] = state
        previous = key
    return states


def _progress_pages(path, ledger_pages):
    """台帳にあるページと、台帳にまだ載っていない撮影の工程を出す。"""
    issued = _read_issued_rows(path)
    checked_pages = _read_process_issue_times(path)

    def page_row(page, side, label, inferred):
        raw = mtime(path / "raw" / f"{page[:4]}.jpg")
        files = _page_stage_files(path, page, issued, raw, checked_pages)
        return {"page": page, "side": side, "label": label, "inferred": inferred,
                "stages": _page_stage_states(path, page, files, raw),
                "updated": {key: _iso_ns(at) for key, at in files.items()}}

    grouped = {}
    for row in ledger_pages:
        grouped.setdefault(row["shot"], []).append(page_row(row["page"], row["side"], row["label"],
                                                            bool(row["inferred"])))
    try:
        on_disk = sorted(file.stem for file in (path / "raw").glob("*.jpg") if scan.SHOT_NAME.fullmatch(file.name))
    except OSError:
        on_disk = []
    for shot in on_disk:
        if shot in grouped:
            continue
        found = sorted(file.stem for file in (path / "pages").glob(f"{shot}*.png")
                       if PAGE_ID.fullmatch(file.stem))
        grouped[shot] = [page_row(name, name[4:], None, False) for name in (found or [shot])]
    return grouped


def _spread_label(labels):
    labels = [label for label in labels if isinstance(label, str)]
    if not labels:
        return None
    first, last = labels[0], labels[-1]
    if first == last:
        return f"p.{first}"
    parsed_first, parsed_last = ledger.parse_page_number(first), ledger.parse_page_number(last)
    if parsed_first and parsed_last and parsed_first[1] != parsed_last[1]:
        return f"p.{first}〜p.{last}"
    return f"p.{first}〜{last}"


def _process_log_tail(stream, size, window):
    start = max(0, size - window)
    stream.seek(start)
    lines = stream.read(size - start).split(b"\n")
    if start > 0:
        lines = lines[1:]  # 先頭は途中から切れている
    return reversed(lines)


def _process_log_record(line):
    try:
        record = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return {}
    return record if isinstance(record, dict) else {}


def _read_process_issue_times(book_dir):
    path = book_dir / "logs" / "process.jsonl"
    try:
        stat = path.stat()
        return _process_issue_times(path, stat.st_size, stat.st_mtime_ns)
    except OSError:
        return {}


@lru_cache(maxsize=8)
def _process_issue_times(path, size, mtime_ns):
    checked = {}
    with path.open("rb") as stream:
        # 末尾 4 MiB で打ち切る。それより前の成功はこのログからは判定しない。
        lines = _process_log_tail(stream, size, PROGRESS_ISSUES_LOG_BYTES)
        stat = os.fstat(stream.fileno())
        if (stat.st_size, stat.st_mtime_ns) != (size, mtime_ns):
            raise OSError("確認中に処理ログが変わりました")
    for line in lines:
        record = _process_log_record(line)
        steps = record.get("steps")
        issues = steps.get("issues") if isinstance(steps, dict) else None
        if not isinstance(issues, dict) or issues.get("ok") is not True or not isinstance(issues.get("pages"), list):
            continue
        try:
            # process.py は実行開始時に、UTC オフセット付きで記録する（古い記録は秒まで）。
            at = datetime.fromisoformat(record.get("time", ""))
            if at.tzinfo is None:
                continue
            stamp = int(at.timestamp() * ISO_FIELDS_NS)
            # 記録の時刻は開始時刻。同じ実行で作り直した html は後に書かれるので、終わりの時刻も持つ。
            summary = record.get("summary")
            elapsed = summary.get("elapsed_s") if isinstance(summary, dict) else None
            if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or not 0 <= elapsed < 86400 * 7:
                elapsed = 0
            end = stamp + int(elapsed * ISO_FIELDS_NS)
            # 新しい記録は、行を書く直前の時刻（finished）を持つ。あればそれを終わりの時刻にする。
            # 古い秒単位の記録は time が切り捨てなので、開始は raw と比べて同じ秒を済みにせず（そのまま比べる）、
            # 終わりは time + elapsed_s にする（未確認の入力を誤って済みにしない側）。
            finished = record.get("finished")
            if isinstance(finished, str):
                done_at = datetime.fromisoformat(finished)
                if done_at.tzinfo is not None:
                    end = int(done_at.timestamp() * ISO_FIELDS_NS)
        except (TypeError, ValueError, OSError, OverflowError, AttributeError):
            continue
        hashes = issues.get("html_sha256")
        for page in issues["pages"]:
            if isinstance(page, str) and PAGE_ID.fullmatch(page):
                # 並行した実行では行が書かれた順と開始時刻の順が異なる。
                # (開始, 終わり) のうち、終わりが新しい実行を残す。
                if page not in checked or (end, stamp) > (checked[page][1], checked[page][0]):
                    digest = hashes.get(page) if isinstance(hashes, dict) else None
                    checked[page] = (stamp, end, digest if isinstance(digest, str) and digest else None)
    return checked


def read_process_history(book_dir, limit=PROGRESS_HISTORY_MAX):
    """logs/process.jsonl の末尾から最大 limit 件（新しい順）。全体は読まず、壊れた行・形の合わない行は飛ばす。"""
    path = Path(book_dir) / "logs" / "process.jsonl"
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            window = PROGRESS_LOG_WINDOW[0]
            while True:
                found = []
                for line in _process_log_tail(stream, size, window):
                    entry = _history_entry(line)
                    if entry is not None:
                        found.append(entry)
                        if len(found) >= limit:
                            return found
                if size <= window or window >= PROGRESS_LOG_WINDOW[1]:
                    return found
                window *= 4
    except OSError:
        return []


def _number(value):
    if type(value) in (int, float) and value >= 0:
        with suppress(OverflowError):
            if math.isfinite(value):
                return value
    return None


def _history_entry(line):
    record = _process_log_record(line)
    summary = record.get("summary")
    if not isinstance(summary, dict) or type(summary.get("ok")) is not bool or not isinstance(record.get("time"), str):
        return None
    steps = []
    for row in summary.get("steps") if isinstance(summary.get("steps"), list) else ():
        if isinstance(row, dict) and isinstance(row.get("step"), str) and type(row.get("ok")) is bool:
            steps.append({"step": row["step"], "ok": row["ok"], "elapsed_s": _number(row.get("elapsed_s")) or 0})
    argv = record.get("argv")
    # 仕上げは export の工程を含む（--no-export を付けないで動かしたもの）。
    kind = "finalize" if any(row["step"] == "export" for row in steps) else "batch"
    if isinstance(argv, list):
        kind = "batch" if "--no-export" in argv else "finalize"
    pages = summary.get("pages")
    shots = {name[:4] for name in pages if isinstance(name, str)} if isinstance(pages, list) else set()
    error = None
    if not summary["ok"]:
        raw = summary.get("error")
        error = " ".join(raw.splitlines()) if isinstance(raw, str) and raw.strip() else "止まりました"
        if cli.safe_message(ValueError(error)) != error:
            error = PROGRESS_LOG_NOTE
    elapsed = _number(summary.get("elapsed_s"))
    stopped = summary.get("stopped_at")
    if elapsed is None:
        elapsed = round(_number(sum(row["elapsed_s"] for row in steps)) or 0, 3)
    return {"time": record["time"], "kind": kind, "spreads": len(shots), "ok": summary["ok"],
            "stopped_at": stopped if isinstance(stopped, str) else None,
            "elapsed_s": elapsed,
            "cost_usd": _number(summary.get("cost_usd")) or 0, "steps": steps, "error": error}


def progress_eta(history, now, queued):
    """残りの目安（秒）。成功したバッチの工程ごとの「撮影 1 件あたりの秒数」の平均から。記録が無ければ None。"""
    if now is None:
        return None
    if now["kind"] == "finalize":
        totals = defaultdict(list)
        for entry in history:
            if entry["ok"] and entry["kind"] == "finalize":
                for row in entry["steps"]:
                    totals[row["step"]].append(row["elapsed_s"])
        average = {step: sum(values) / len(values) for step, values in totals.items()}
        count = 1
    else:
        per_shot = defaultdict(list)
        for entry in history:
            if entry["ok"] and entry["kind"] == "batch" and entry["spreads"] > 0:
                for row in entry["steps"]:
                    per_shot[row["step"]].append(row["elapsed_s"] / entry["spreads"])
        average = {step: sum(values) / len(values) for step, values in per_shot.items()}
        count = len(now["shots"])
    steps = now["steps"]
    if now["step"] not in steps or any(step not in average for step in steps):
        return None
    index = steps.index(now["step"])
    seconds = average[steps[index]] * count / 2 + sum(average[step] for step in steps[index + 1:]) * count
    if now["kind"] != "finalize":
        seconds += sum(average[step] for step in steps) * len(queued)
    return round(seconds) if _number(seconds) is not None else None


class NullProcessor:
    """--no-process のとき、裏の処理の代わりに置く何もしない窓口（Processor は作らない）。"""

    changed = nullcontext()

    def ensure_mark(self):
        pass

    def _sync_mark(self):
        pass

    def enqueue(self, shots):
        pass

    def discard(self, shots):
        pass

    def finalize(self):
        pass

    def update_pending(self, add=(), remove=(), finalize=None):
        return True

    def in_flight(self):
        return set()


class Conflict(ValueError):
    """画面が見ている状態と今の状態が食い違った（HTTP 409）。"""


class Processor:
    """撮れた見開きを、撮影を待たせずに別のプロセスで処理する（1 冊につき 1 つ）。"""

    def __init__(self, book, books_dir, *, command=None, warn=None, decisions_lock=None):
        self.book = book
        self.decisions_lock = decisions_lock
        self.books_dir = books_dir
        self.command = command
        self.warn = warn or (lambda message: None)
        self.changed = threading.Condition()
        self.queue = []
        self.full = False
        self.running = False
        self.closing = False
        self.step = None
        self.batch = []
        self.done_batches = 0
        self.failed_batches = 0
        self.last_error = None
        self.proc = None
        self.terminated = False
        self.running_full = False
        self.purge_after = False
        self.discarded = set()
        self.thread = None
        self.left_shots = []
        self.tree_pid = None
        # 仕上げの世代: 要求のたびに +1、成功した実行が持っていた番号を done に。
        self.finalize_requested = 0
        self.finalize_done = 0
        self.running_generation = 0
        self.marked = False
        # 処理の進み具合の画面用: 実行の種類と開始時刻（time.monotonic）、直前の失敗の記録。
        self.kind = None
        self.steps = []
        self.started_at = None
        self.step_started = None
        # 失敗したバッチの撮影と止まった工程。その撮影が後のバッチ（または仕上げ）で成功したら外す。
        self.batch_failures = {}
        # 失敗した仕上げの止まった工程（export / markdown など）。仕上げが成功したら消す。
        self.finalize_failure = None

    def ensure_mark(self):
        """処理中の印を同期的に書く（self.changed の中で呼ぶ）。書けなければ OSError を上げる。

        仕事が無いと分かったときは、あとの _sync_mark が印を消す。"""
        path = self.books_dir / self.book / f"processing-{os.getpid()}.lock"
        if not path.parent.is_dir():
            raise OSError("本のフォルダがありません")
        path.write_text(json.dumps({"pid": os.getpid(), "started_at": timestamp()}), encoding="utf-8")
        self.marked = True

    def _sync_mark(self):
        """仕事がある間だけ、本のフォルダに processing-<pid>.lock（別のアプリのインスタンスが見る印。持ち主ごと）を置く。

        self.changed の中で呼ぶ。仕事は、実行中、または（閉じていなければ）待ち行列・仕上げの待ち。
        本のフォルダがなければ作り直さない。書けない・消せないときは何もしない。"""
        busy = self.running or (not self.closing and bool(self.queue or self.full))
        if busy == self.marked:
            return
        path = self.books_dir / self.book / f"processing-{os.getpid()}.lock"
        with suppress(OSError):
            if busy:
                if path.parent.is_dir():
                    path.write_text(json.dumps({"pid": os.getpid(), "started_at": timestamp()}), encoding="utf-8")
                    self.marked = True
            else:
                path.unlink(missing_ok=True)
                self.marked = False

    def _start_thread(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._work, daemon=True)
            self.thread.start()

    def enqueue(self, shots):
        with self.changed:
            if self.closing:
                return
            for shot in shots:
                self.discarded.discard(shot)
                if shot not in self.queue:
                    self.queue.append(shot)
            if self.queue:
                self._sync_mark()
                self._start_thread()
                self.changed.notify_all()

    def discard(self, shots):
        """取り消した撮影を待ち行列から除き、成果物を消す（実行中のバッチにあれば、そのバッチのあとに）。"""
        shots = set(shots)
        with self.changed:
            self.queue = [shot for shot in self.queue if shot not in shots]
            self.discarded |= shots
            later = self.running and not self.running_full and bool(shots.intersection(self.batch))
            if later:
                self.purge_after = True
        # 取り消した撮影は、残りの記録から外す（実行中のバッチにあっても）。
        self.update_pending(remove=shots)
        if not later:
            self._purge()

    def _purge(self):
        try:
            purge_orphans(self.books_dir / self.book, self.decisions_lock)
        except OSError as exc:
            self.warn(f"取り消した撮影の成果物を消せませんでした（{cli.safe_message(exc)}）")

    def pending_path(self):
        return self.books_dir / self.book / "logs" / PENDING_FILE

    def update_pending(self, add=(), remove=(), finalize=None):
        """app_pending.json を更新する。add は raw/<番号>.jpg があるものだけ入れる。空になれば消す。

        書けたら True、書けなかったら（警告を出して）False を返す。"""
        book_dir = self.books_dir / self.book
        try:
            # 仕上げの要求・完了と同じ 1 つのロック（changed）で順序を保つ。
            with self.changed:
                current = read_pending(book_dir)
                shots = set(current["shots"]) - set(remove)
                shots.update(name for name in add
                             if SHOT_STEM.fullmatch(name) and (book_dir / "raw" / f"{name}.jpg").is_file())
                unfinished = current["finalize"] if finalize is None else finalize
                path = self.pending_path()
                if not shots and not unfinished:
                    path.unlink(missing_ok=True)
                    return True
                path.parent.mkdir(exist_ok=True)
                write_json(path, {"finalize": unfinished, "shots": sorted(shots), "at": timestamp()})
                return True
        except OSError as exc:
            self.warn(f"{PENDING_FILE} に書けませんでした（{cli.safe_message(exc)}）")
            return False

    def _record_issued(self, shots, started):
        """確認一覧（issues）までの処理が成功したバッチの撮影に、そのバッチの開始時刻を記録する。

        撮り直した撮影の判定は、この時刻が撮り直しより新しいときだけ許す。self.changed の中で呼ぶ。"""
        path = self.books_dir / self.book / "logs" / ISSUED_FILE
        if not path.parent.parent.is_dir():
            return
        try:
            current = read_json(path, {}).get("shots")
            rows = {shot: value for shot, value in (current.items() if isinstance(current, dict) else ())
                    if isinstance(value, str) or (isinstance(value, dict) and isinstance(value.get("start"), str))}
            # 開始時刻と終わりの時刻の両方を持つ。終わりは、あとで作り直した html との比較に使う。
            ended = timestamp()
            for shot in shots:
                before = rows.get(shot)
                before = before.get("start") if isinstance(before, dict) else before
                if before is None or before < started:
                    rows[shot] = {"start": started, "end": ended}
            path.parent.mkdir(exist_ok=True)
            write_json(path, {"shots": rows})
        except OSError as exc:
            self.warn(f"{ISSUED_FILE} に書けませんでした（{cli.safe_message(exc)}）")

    def finalize(self):
        with self.changed:
            if self.closing:
                return
            self.finalize_requested += 1
            if self.full:
                return
            self.full = True
            self._sync_mark()
            # 待ちに入れた時点で記録する（アプリが落ちても仕上げが残る）。
            # 公開と記録を同じロックの中で行い、ワーカーの解除と順序が入れ替わらないようにする。
            self.update_pending(finalize=True)
            self._start_thread()
            self.changed.notify_all()

    def in_flight(self):
        """いま実行中のバッチと待ち行列にある撮影の番号。"""
        with self.changed:
            if self.closing:
                return set()
            return set(self.queue) | (set(self.batch) if self.running and not self.running_full else set())

    def interrupted(self):
        """保留のうち、いまの処理が扱っていない撮影（中断で残った分）。

        実行中・待ち行列の取得と保留の読み取りを同じ鍵の中で行う。別々だと、間にバッチが始まって
        （始める前に保留へ書くため）その撮影を中断と数えてしまう。"""
        with self.changed:
            busy = self.in_flight()
            return _pending_on_disk(self.books_dir / self.book, exclude=busy)

    def busy(self):
        """実行中、待ち行列、仕上げの待ちのどれかがあるか。一度の観測で読む。"""
        with self.changed:
            return bool(self.running or self.queue or self.full)

    def status(self):
        with self.changed:
            running = self.running and self.started_at is not None
            now = time.monotonic() if running else None
            finalize_failure = self.finalize_failure or (None, None)
            step, message = next(reversed(self.batch_failures.values()), finalize_failure)
            failed_kind = "batch" if self.batch_failures else "finalize" if self.finalize_failure else None
            return {"running": self.running, "step": self.step, "batch": list(self.batch),
                    "queued": list(self.queue), "done_batches": self.done_batches,
                    "failed_batches": self.failed_batches, "last_error": self.last_error,
                    "kind": self.kind if self.running else None,
                    "steps": list(self.steps) if self.running else [],
                    "elapsed_s": round(now - self.started_at, 1) if running else None,
                    "step_elapsed_s": (round(now - self.step_started, 1)
                                       if running and self.step_started is not None else None),
                    "failed_shots": sorted(self.batch_failures), "failed_step": step,
                    "failed_steps": {shot: failure[0] for shot, failure in self.batch_failures.items()},
                    "failed_message": message, "failed_kind": failed_kind,
                    "finalize_failed_step": finalize_failure[0]}

    def _work(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.closing or self.queue or self.full)
                if self.closing:
                    self._sync_mark()
                    return
                if self.queue:
                    shots, self.queue = self.queue, []
                else:
                    shots, self.full = None, False
                    self.running_generation = self.finalize_requested
                self.running = True
                self._sync_mark()
                self.batch = list(shots or [])
                self.running_full = shots is None
                self.step = STEPS[0]
                self.kind = "finalize" if shots is None else "batch"
                self.steps = list(STEPS) if shots is None else [s for s in STEPS if s not in ("export", "markdown")]
                self.started_at = self.step_started = time.monotonic()
                self.terminated = False
            try:
                # 始める前に記録し、成功したときだけ外す（プロセスごと落ちても残る）。
                if shots is None:
                    self.update_pending(finalize=True)
                    self._purge()
                else:
                    self.update_pending(add=shots)
                path = self.books_dir / self.book
                if (shots is None and not has_book_pages(path)
                        and any((path / EXCLUDED_DIR).glob("*/excluded.json"))):
                    # 最後の撮影と一緒に出力も退避済み。空の本を process.py に渡すと補正で止まる。
                    with self.changed:
                        self._finalized()
                        self.done_batches += 1
                        self.last_error = None
                        self.finalize_failure = None
                        self.batch_failures = {
                            shot: failure for shot, failure in self.batch_failures.items()
                            if (path / "raw" / f"{shot}.jpg").is_file()
                        }
                else:
                    self._run(shots)
            finally:
                purge = False
                with self.changed:
                    self.running = False
                    self.step = None
                    self.kind = None
                    self.steps = []
                    self.started_at = self.step_started = None
                    if not self.terminated:
                        self.batch = []
                        self.running_full = False
                    self.proc = None
                    self._sync_mark()
                    purge, self.purge_after = self.purge_after, False
                    self.changed.notify_all()
                if purge:
                    self._purge()

    def _finalized(self):
        self.finalize_done = max(self.finalize_done, self.running_generation)
        self.update_pending(finalize=self.finalize_requested > self.finalize_done)

    def _run(self, shots):
        order = STEPS if shots is None else [step for step in STEPS if step not in ("export", "markdown")]
        build = self.command or build_command
        options = {}
        if os.name == "nt":
            options["creationflags"] = (_win_flag("BELOW_NORMAL_PRIORITY_CLASS", 0x4000)
                                        | _win_flag("CREATE_NO_WINDOW", 0x08000000)
                                        | _win_flag("CREATE_NEW_PROCESS_GROUP", 0x200))
        else:
            options["start_new_session"] = True
        reason = None
        summary = None
        started = timestamp()
        try:
            proc = subprocess.Popen(
                build(self.book, self.books_dir, shots), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
                **options)
        except OSError as exc:
            reason = f"処理を始められませんでした（{type(exc).__name__}）"
        else:
            with self.changed:
                self.proc = proc
                self.tree_pid = proc.pid
                _attach_job(proc)
                if self.terminated:
                    _stop_tree(proc, force=False)
            errors = threading.Thread(target=self._read_errors, args=(proc, order), daemon=True)
            errors.start()
            output = proc.stdout.read()
            code = proc.wait()
            errors.join(timeout=5)
            summary = _last_json(output)
            if self.terminated:
                return
            _release_job(proc.pid)
            if summary is None:
                reason = f"処理の要約を読めませんでした（終了コード {code}）"
            elif summary.get("ok") is not True:
                raw = summary.get("error")
                reason = " ".join(raw.splitlines()) if isinstance(raw, str) and raw.strip() else f"終了コード {code}"
                if cli.safe_message(ValueError(reason)) != reason:
                    reason = "詳細は logs/process.jsonl を見てください"
        with self.changed:
            step = (summary or {}).get("stopped_at") if isinstance(summary, dict) else None
            step = step if isinstance(step, str) else self.step
            if reason is None:
                self.done_batches += 1
                self.last_error = None
                succeeded = True
                # 記録も同じロックの中で書く。後続の要求があれば仕上げの保留は残す。
                if shots is None:
                    self._finalized()
                    # 全体の処理が通ったので、それまでの失敗の記録は残さない。
                    self.finalize_failure = None
                    self.batch_failures.clear()
                    # 全体のジョブ（issues も走る）の成功は、そのとき raw にあるすべての撮影の記録になる。
                    raw = self.books_dir / self.book / "raw"
                    try:
                        found = sorted(p.stem for p in raw.glob("*.jpg") if SHOT_STEM.fullmatch(p.stem))
                    except OSError:
                        found = []
                    self._record_issued(found, started)
                else:
                    self.update_pending(remove=shots)
                    self._record_issued(shots, started)
                    for shot in shots:
                        self.batch_failures.pop(shot, None)
            else:
                succeeded = False
                self.failed_batches += 1
                self.last_error = reason
                if shots is None:
                    self.finalize_failure = (step, reason)
                else:
                    for shot in self.discarded:
                        self.batch_failures.pop(shot, None)
                    for shot in shots:
                        if shot not in self.discarded:
                            # 同じ撮影でまた失敗したら、最後の失敗として末尾に入れ直す。
                            self.batch_failures.pop(shot, None)
                            self.batch_failures[shot] = (step, reason)
        if succeeded:
            return
        # 失敗しても、始める前に書いた記録（仕上げ・撮影）がそのまま残る。
        # 取り消された撮影は入れない（update_pending は raw のあるものだけ入れる）。
        if shots is not None:
            with self.changed:
                keep = [shot for shot in shots if shot not in self.discarded]
            self.update_pending(add=keep)
        prefix = f"{step} で止まりました: "
        detail = reason[len(prefix):] if reason.startswith(prefix) else reason
        self.warn(f"裏の処理が {step} で止まりました: {detail}")

    def _read_errors(self, proc, order):
        for line in proc.stderr:
            found = STEP_LINE.match(line)
            if found and found[1] in order:
                index = order.index(found[1])
                with self.changed:
                    # 行は工程が終わったときに出るので、いまの工程は次の工程。
                    following = order[min(index + 1, len(order) - 1)]
                    if following != self.step:
                        self.step_started = time.monotonic()
                    self.step = following

    def close(self, timeout=60):
        """新しいバッチを始めず、実行中の処理を待つ。残った撮影の数と、仕上げが未完了かを返す。"""
        with self.changed:
            self.closing = True
            self.changed.notify_all()
            if not self.changed.wait_for(lambda: not self.running, timeout):
                self.terminated = True
                proc = self.proc
                if proc is not None:
                    _stop_tree(proc, force=False)
                    if not self.changed.wait_for(lambda: not self.running, 5):
                        _stop_tree(proc, force=True)
                        self.changed.wait_for(lambda: not self.running, 5)
            left_shots = list(self.queue) + (list(self.batch) if self.terminated and not self.running_full else [])
            self.left_shots = sorted(set(left_shots))
            left = len(self.queue) + (len(self.batch) if self.terminated else 0)
            unfinished = self.full or (self.terminated and self.running_full)
            terminated, tree_pid = self.terminated, self.tree_pid
            self._sync_mark()
        if terminated:
            # 親が終わっても、SIGTERM を無視する子孫が残りうる。
            _reap_tree(tree_pid)
        if self.thread is not None:
            self.thread.join(timeout=5)
        with self.changed:
            self._sync_mark()
        return {"shots": left, "finalize": unfinished}


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def date_id():
    return datetime.now().strftime("book-%Y%m%d")


def read_json(path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError, RecursionError):
        return default
    return data if type(data) is type(default) else default


def _read_json_for_update(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("JSON の形式が不正")
    return data


def write_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
    try:
        temporary.write_text(scan.json_text(data) + "\n", encoding="utf-8", newline="\n")
        for attempt in range(4):
            try:
                temporary.replace(path)
            except PermissionError:
                if os.name != "nt" or attempt == 3:
                    raise
                # Windows では読み取り中のファイルを一時的に置き換えられない。
                time.sleep(.05)
            else:
                break
    finally:
        temporary.unlink(missing_ok=True)


def valid_gutter(x):
    return type(x) in (int, float) and 0.05 <= x <= 0.95


def _write_cover_file(path: Path, data: bytes):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as out:
            temporary = Path(out.name)
            out.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def _cover_size_ok(width, height, area, photo_area):
    return height > 0 and COVER_MIN_ASPECT <= width / height <= COVER_MAX_ASPECT and (
        area >= COVER_MIN_AREA * photo_area
    )


def _cover_quad(image: np.ndarray) -> np.ndarray | None:
    height, width = image.shape[:2]
    scale = min(1, 1000 / max(height, width))
    sw, sh = max(1, round(width * scale)), max(1, round(height * scale))
    small = cv2.resize(image, (sw, sh), interpolation=cv2.INTER_AREA)
    if small.ndim == 2:
        _, mask = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    else:
        hue, saturation, value = cv2.split(cv2.cvtColor(small[:, :, :3], cv2.COLOR_BGR2HSV))
        _, bright = cv2.threshold(value, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        skin = ((hue <= 20) | (hue >= 165)) & (saturation >= 40) & (saturation <= 180)
        mask = correct._exclude_edge_skin(bright, skin)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    kernel = max(5, min(sw, sh) // 40)
    if kernel % 2 == 0:
        kernel += 1
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((kernel, kernel), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    contour = max(contours, key=cv2.contourArea)
    x, y, w, h = cv2.boundingRect(contour)
    if x == 0 or y == 0 or x + w == sw or y + h == sh:
        return None

    perimeter = cv2.arcLength(contour, True)
    for epsilon in (0.02, 0.025, 0.03, 0.04):
        polygon = cv2.approxPolyDP(contour, epsilon * perimeter, True)
        if len(polygon) == 4 and cv2.isContourConvex(polygon):
            corners = polygon.reshape(4, 2).astype(np.float32)
            break
    else:
        rectangle = cv2.minAreaRect(contour)
        w, h = rectangle[1]
        if w * h <= 0 or cv2.contourArea(contour) < 0.85 * w * h:
            return None
        corners = cv2.boxPoints(rectangle)
    if np.any(corners <= 0) or np.any(corners >= (sw - 1, sh - 1)):
        return None

    corners = ((corners + 0.5) * (width / sw, height / sh) - 0.5).astype(np.float32)
    if cv2.contourArea(corners, oriented=True) < 0:
        corners = corners[::-1].copy()
    return corners


def _crop_cover_with_method(image: np.ndarray) -> tuple[np.ndarray, str]:
    """表紙の上が上方を向く（回転が ±90° 未満）と仮定して切り抜く。

    時計回りの各辺を上辺の候補とし、縦横比が範囲内なら幅が高さ以下になる向きを
    優先する。その中で右向きの水平線との角度が最も小さい辺を上辺にする。
    出力の寸法には向かい合う辺の平均を使う。横長の表紙は 90° 回ることがある。
    """
    height, width = image.shape[:2]
    photo_area = width * height
    corners = _cover_quad(image)
    if corners is not None:
        edges = np.roll(corners, -1, axis=0) - corners
        lengths = np.linalg.norm(edges, axis=1)
        dimensions = (round((lengths[0] + lengths[2]) / 2) + 1,
                      round((lengths[1] + lengths[3]) / 2) + 1)
        area = cv2.contourArea(corners)
        orientations = []
        for start, (dx, dy) in enumerate(edges):
            w, h = dimensions[start % 2], dimensions[(start + 1) % 2]
            if min(w, h) >= 2 and _cover_size_ok(w, h, area, photo_area):
                angle = abs(math.atan2(dy, dx))
                orientations.append((w > h, angle, start, w, h))
        if orientations:
            _, _, start, w, h = min(orientations)
            target = np.float32([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]])
            transform = cv2.getPerspectiveTransform(np.roll(corners, -start, axis=0), target)
            warped = cv2.warpPerspective(image, transform, (w, h))
            trim = round(COVER_TRIM * min(w, h))
            return warped[trim:h - trim, trim:w - trim], "quad"

    try:
        x0, y0, x1, y1 = correct.find_page_regions(image)["paper"]
    except cv2.error:
        return image, "full"
    w, h = x1 - x0, y1 - y0
    if w * h < photo_area and _cover_size_ok(w, h, w * h, photo_area):
        return image[y0:y1, x0:x1], "box"
    return image, "full"


def recrop_cover(book_path: Path) -> dict[str, str]:
    """保存した元の写真から表紙を切り抜き直し、面ごとに切り抜き方を返す。"""
    cover = book_path / "cover"
    results = {}
    for side in COVER_SIDES:
        cropped = cover / f"{side}.jpg"
        original = cover / "original" / cropped.name
        has_original = original.is_file()
        source = original if has_original else cropped
        if not source.is_file():
            continue
        data = source.read_bytes()
        image = bookinfo.decode_image(data)
        if image is None:
            raise ValueError(f"{side} の表紙画像を読めませんでした")
        if not has_original:
            original.parent.mkdir(exist_ok=True)
            _write_cover_file(original, data)
        cut, method = _crop_cover_with_method(image)
        _write_cover_file(cropped, scan.jpeg_bytes(cut, COVER_JPEG_QUALITY))
        results[side] = method
    return results


def mtime(path):
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def file_stamps(folder, pattern):
    """名前を一度列挙し、通常のファイルには更新時刻を付ける。"""
    files = {}
    with suppress(FileNotFoundError, NotADirectoryError), os.scandir(folder) as entries:
        for entry in entries:
            if pattern.fullmatch(entry.name):
                with suppress(FileNotFoundError):
                    files[entry.name] = entry.stat().st_mtime_ns if entry.is_file() else None
    return files


def items_signature(items):
    """判定したときの確認箇所を表す署名（kind と box の並び）。"""
    pairs = [[item.get("kind"), item.get("box")] if isinstance(item, dict) else [None, None]
             for item in items]
    text = json.dumps(pairs, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def session_time(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def reading_seconds(entry):
    seconds = entry.get("reading_s")
    if type(seconds) in (int, float):
        try:
            seconds = float(seconds)
        except OverflowError:
            pass
        else:
            if 0 <= seconds < math.inf:
                return seconds
    started, ended = (session_time(entry.get(key)) for key in ("started_at", "ended_at"))
    return max(0, ended - started) if None not in (started, ended) else None


def session_group(derived, session):
    if not session:
        return {}
    return next((row for row in derived.get("sessions", []) if row["session"] == session), {})


def label_range(first, last):
    if first is None:
        return None
    if isinstance(first, str) and isinstance(last, str) and first != last:
        parsed_first = ledger.parse_page_number(first)
        parsed_last = ledger.parse_page_number(last)
        if parsed_first and parsed_last and parsed_first[1] != parsed_last[1]:
            return f"p.{first} 〜 p.{last}"
    return f"p.{first}" if first == last else f"p.{first}–{last}"


def renamed_summary(summary, names):
    """撮り直しで番号を差し替えた撮影を、scan_log には差し替えたあとのファイル名で書く。"""
    def rename(name):
        return names.get(name, name)

    new = {**summary}
    new["shots"] = [{**shot, "file": rename(shot["file"])} for shot in summary["shots"]]
    new["blurry"] = [rename(name) for name in summary["blurry"]]
    new["retaken"] = list(names.values())
    warnings = []
    for text in summary["warnings"]:
        for before, after in names.items():
            text = text.replace(f"{Path(before).stem} の撮影画像", f"{Path(after).stem} の撮影画像")
        warnings.append(text)
    new["warnings"] = warnings
    return new


@dataclass
class Book:
    path: Path
    reading: list
    meta: dict = field(init=False)
    derived: dict = field(init=False)
    captures: dict = field(init=False)
    review: set = field(init=False)
    processing: set = field(init=False)

    def __post_init__(self):
        self.meta = read_json(self.path / "book.json", {})
        data = ledger.load(self.path)
        self.derived = data["derived"]
        self.captures = data["shots"]
        report = read_json(self.path / "review" / "issues.json", {})
        pages = report.get("pages")
        self.issue_pages = {
            row["page"]: row for row in (pages if isinstance(pages, list) else [])
            if isinstance(row, dict) and isinstance(row.get("page"), str)
        }
        decisions = read_json(self.path / "review" / "decisions.json", {}).get("pages")
        self.decisions = decisions if isinstance(decisions, dict) else {}
        # 確認が必要なページ（判定が ok で、箇所が変わっていないページは除く）。
        self.review_total = {page for page, row in self.issue_pages.items() if row.get("items")}
        self.review = {page for page in self.review_total if not self.reviewed(page)}
        self.html_files = file_stamps(self.path / "html", BOOK_FILE_NAMES["html"])
        self.page_images = file_stamps(self.path / "pages", BOOK_FILE_NAMES["pages"])
        self.processing = set()
        for page in self.derived["pages"]:
            name = page["page"]
            html = self.html_files.get(f"{name}.html")
            png = self.page_images.get(f"{name}.png")
            if html is None or (png is not None and html < png
                                and not _page_stage_matches(self.path, name, "rebuild", png)):
                self.processing.add(name)

    def decision(self, page):
        row = self.decisions.get(page)
        value = row.get("decision") if isinstance(row, dict) else None
        return value if value in DECISIONS else None

    def reviewed(self, page):
        """判定が ok で、そのときと確認箇所が同じなら True。"""
        row = self.decisions.get(page)
        items = self.issue_pages.get(page, {}).get("items")
        return (self.decision(page) == "ok" and isinstance(items, list)
                and row.get("items_sig") == items_signature(items))

    def review_data(self):
        order = ledger.book_order(self.path, self.review_total)
        labels = {row["page"]: row["label"] for row in self.derived["pages"]}
        spreads = defaultdict(list)
        for row in self.derived["pages"]:
            if row["label"] is not None:
                spreads[row["shot"]].append(row["label"])
        page_ids = self.issue_pages.keys() | {file.stem for file in (self.path / "pages").glob("*.png")
                                             if PAGE_ID.fullmatch(file.stem)}
        pages = []
        for page in order:
            if page not in self.review:
                continue
            row = self.issue_pages[page]
            reasons = row.get("reasons")
            pages.append({
                "page": page, "label": labels.get(page), "shot": page[:4], "items": row["items"],
                "items_sig": items_signature(row["items"]),
                "shot_pages": shot_pages(page[:4], labels, page_ids),
                "spread": (label_range(spreads[page[:4]][0], spreads[page[:4]][-1])
                           if spreads.get(page[:4]) else None),
                "reasons": reasons if isinstance(reasons, dict) else {},
                "decision": self.decision(page),
                "has_html": (self.path / "html" / f"{page}.html").is_file(),
                "has_image": (self.path / "pages" / f"{page}.png").is_file(),
                "processing": page in self.processing,
            })
        return {"book": self.path.name, "title": self.title, "pages": pages,
                "done": len(self.review_total) - len(self.review), "total": len(self.review_total)}

    @property
    def title(self):
        title = self.meta.get("title")
        return title if isinstance(title, str) and title else self.path.name

    @property
    def total(self):
        total = self.meta.get("total_pages")
        return total if type(total) is int and total >= 1 else None

    def text(self, key):
        value = self.meta.get(key)
        return value if isinstance(value, str) and value else None

    def cover_url(self, side):
        """表紙・裏表紙の URL（画像がなければ None）。画像が変わると URL も変わる。"""
        stamp = mtime(self.path / "cover" / f"{side}.jpg")
        return f"/api/cover?book={self.path.name}&side={side}&v={stamp}" if stamp is not None else None

    def shelf_item(self, active_session, *, has_shots=None):
        numbers = {(page["numbering"], page["number"]) for page in self.derived["pages"]
                   if page["label"] is not None}
        pages = len(numbers) + sum(page["label"] is None for page in self.derived["pages"])
        times = [session_time(row["session"]) for row in self.derived["sessions"]]
        last = max((value for value in times if value is not None), default=None)
        if last is None:
            modified = mtime(self.path / "ledger.json")
            last = modified / 1e9 if modified is not None else None
        last_read = _iso_local(last) if last is not None else None
        unclosed = next((row for row in reversed(self.reading)
                         if not row.get("closed") and row["session"] != active_session), None)
        skipped = self.derived["skipped"]
        unread = sum(gap["count"] for gap in skipped)
        if has_shots is None:
            has_shots = bool(self.derived["sessions"]) or any(
                path.is_file() and scan.SHOT_NAME.fullmatch(path.name)
                for path in (self.path / "raw").glob("*.jpg")
            )
        return {
            "id": self.path.name, "title": self.title, "total_pages": self.total,
            "author": self.text("author"), "isbn": self.text("isbn"), "created_at": self.meta.get("created_at"),
            "cover": self.cover_url("front"),
            "bookmark": self.derived["bookmark"], "last_read": last_read, "pages": pages,
            "percent": min(100, round(100 * pages / self.total)) if self.total else None,
            "has_shots": has_shots, "unread": unread,
            "missing": sum(gap["count"] for gap in self.derived["missing"]),
            "processing_left": len(self.processing), "review": len(self.review), "unclosed": unclosed,
        }

    def close_data(self, entry):
        group = session_group(self.derived, entry["session"])
        shots = set(group.get("shots", []))
        missing = [gap for gap in self.derived["missing"]
                   if shots.intersection((gap["after_shot"], gap["before_shot"]))]
        skipped = [gap["label"] for gap in self.derived["skipped"]]
        seconds = reading_seconds(entry)
        minutes = round(seconds / 60) if seconds is not None else None
        pages = group.get("pages", 0)
        review, processing = len(self.review), len(self.processing)
        missing_text = "、".join(gap["label"] for gap in missing) or "なし"
        skipped_text = "、".join(skipped) or "なし"
        return {
            **entry, "book": self.path.name, "title": self.title, "pages": pages,
            "first_label": group.get("first_label"), "last_label": group.get("last_label"),
            "range": label_range(group.get("first_label"), group.get("last_label")), "minutes": minutes,
            "missing": missing, "skipped": skipped, "review": review, "processing_left": processing,
            "summary": (f"今日 {pages} ページ · 抜けの疑い {missing_text} · 未読 {skipped_text}"
                        f" · 確認 {review} ページ · 処理の残り {processing} ページ"),
        }

    def page_map(self, session, *, has_shots=None):
        shots = set(session_group(self.derived, session).get("shots", []))
        by_number = defaultdict(list)
        for page in self.derived["pages"]:
            if page["label"] is not None:
                by_number[page["numbering"], page["number"]].append(page)
        gap_rows = {(gap["numbering"], n): gap for gap in self.derived["missing"]
                    for n in range(gap["first"], gap["last"] + 1)}
        bookmark = self.derived["bookmark"] or {}

        def cell(kind, n):
            rows = by_number.get((kind, n), [])
            today = any(row["shot"] in shots for row in rows)
            ids = {row["page"] for row in rows}
            if self.review & ids:
                state = "review"
            elif self.processing & ids:
                state = "processing"
            elif today:
                state = "today"
            elif rows:
                state = "read"
            else:
                state = "gap" if (kind, n) in gap_rows else "unread"
            gap = gap_rows.get((kind, n)) if state == "gap" else None
            return {
                "number": n, "label": rows[0]["label"] if rows else ledger._label(n, kind),
                "state": state, "today": today, "processing": bool(self.processing & ids),
                "review": bool(self.review & ids), "review_pages": sorted(self.review & ids),
                "shots": list(dict.fromkeys(row["shot"] for row in rows)),
                "inferred": any(row["inferred"] for row in rows), "duplicate": len(rows) > 1,
                "current": bookmark.get("page") in ids,
                "after_shot": gap["after_shot"] if gap else None,
                "before_shot": gap["before_shot"] if gap else None,
            }

        def band(kind, first, last, title):
            return {"numbering": kind, "title": title,
                    "cells": [cell(kind, number) for number in range(first, last + 1)]}

        arabic = max(min(self.total or 0, MAX_TOTAL_PAGES), max((n for kind, n in by_number if kind == "arabic"), default=0))
        roman = max((n for kind, n in by_number if kind == "roman"), default=0)
        bands = [band("roman", 1, roman, "前付け")] if roman else []
        for first in range(1, arabic + 1, 30):
            last = min(first + 29, arabic)
            bands.append(band("arabic", first, last, label_range(first, last)))
        return {
            "id": self.path.name, "title": self.title, "total_pages": self.total, "bands": bands,
            "has_shots": self.shelf_item(session)["has_shots"] if has_shots is None else has_shots,
            "unnumbered": sum(page["label"] is None for page in self.derived["pages"]),
        }

    def page_entries(self, session, last_read, raw_files):
        shots = set(session_group(self.derived, session).get("shots", []))
        after = defaultdict(list)
        for kind, rows, fields in (
            ("missing", self.derived["missing"], ("label", "count", "after_shot", "before_shot", "cause")),
            ("unread", self.derived["skipped"], ("label", "count")),
        ):
            for row in rows:
                after[row["after_page"]].append({"type": kind, **{key: row[key] for key in fields}})
        bookmark = self.derived["bookmark"]
        if bookmark and bookmark["page"]:
            after[bookmark["page"]].append({
                "type": "bookmark", "label": bookmark["label"], "next_label": bookmark["next_label"],
                "date": last_read,
            })

        def url(kind, name, files):
            stamp = files.get(name)
            return f"/book/{self.path.name}/{kind}/{name}?v={stamp}" if stamp is not None else None

        entries = []
        last_pages = {row["shot"]: row["page"] for row in self.derived["pages"]}
        pending = {Path(name).stem for name in raw_files} - last_pages.keys()
        # 台帳にある未確定の撮影は、ページの行がなくても台帳の撮影順に、直前のページのある撮影の後ろへ置く。
        # 台帳にない raw だけが末尾。
        order = ledger.shot_order(self.captures)
        placed = defaultdict(list)
        current = None
        for shot in order:
            if shot in last_pages:
                current = shot
            elif shot in pending:
                placed[current].append(shot)
        placed["end"] = sorted(pending - set(order))

        def add_pending(anchor):
            for shot in placed.get(anchor, ()):
                entries.append({
                    "type": "page", "page": shot, "shot": shot, "side": "", "label": None, "inferred": False,
                    "html": None, "image": None, "raw": url("raw", f"{shot}.jpg", raw_files),
                    "processing": True, "review": False, "today": shot in shots, "number_pending": True,
                })

        last = None
        add_pending(None)
        for row in self.derived["pages"]:
            page, shot = row["page"], row["shot"]
            image = url("pages", f"{page}.png", self.page_images)
            entry = {
                "type": "page", **{key: row[key] for key in ("page", "shot", "side", "label", "inferred")},
                "html": url("html", f"{page}.html", self.html_files), "image": image,
                "processing": page in self.processing, "review": page in self.review, "today": shot in shots,
            }
            if image is None:
                entry["raw"] = url("raw", f"{shot}.jpg", raw_files)
            entries.append(entry)
            entries.extend(after[page])
            if page == last_pages[shot]:
                add_pending(shot)
            if row["numbering"] == "arabic":
                last = max(last or 0, row["number"])
        add_pending("end")
        if last is not None and self.total and last < self.total:
            first = last + 1
            entries.append({"type": "rest", "label": (f"p.{first}〜{self.total}" if first < self.total else f"p.{first}"),
                            "count": self.total - last})
        return entries


@dataclass
class Reading:
    id: str
    title: str
    mode: str
    scanner: scan.Scanner
    lock: object
    started: float = field(default_factory=time.perf_counter)
    reading_started: float = field(init=False)
    status_lock: object = field(default_factory=threading.Lock)
    thread: threading.Thread | None = None
    fed: set = field(default_factory=set)
    improved_seen: int = 0
    retaken_seen: int = 0
    kind: str | None = None
    target: dict | None = None
    result: dict = field(default_factory=dict)
    result_lock: object = field(default_factory=threading.Lock)
    detector: object = None
    finishing: bool = False
    held: str | None = None
    hold_failure: str | None = None
    final: dict | None = None
    unplaced: list = field(default_factory=list)
    side: str | None = None
    gutter: float | None = None
    # 読書を始めるたびに新しくなる ID。同じ本・同じ回を読み直したときの古い要求を見分ける。
    reading_id: str = field(default_factory=lambda: secrets.token_hex(8))

    def __post_init__(self):
        if self.kind is None:
            self.kind = self.mode

    def snapshot(self):
        """撮り直し・撮り足しの結果の写し（スキャナーのスレッドが更新している途中でも壊れない）。"""
        with self.result_lock:
            return {key: list(value) if isinstance(value, list) else value
                    for key, value in self.result.items()}

    def status(self):
        with self.status_lock:
            status = self.scanner.status()
            return status, attention_notice(status)


@dataclass
class Registration:
    """表紙で本を登録している途中の状態。作業は books/.register-<乱数>/ に置く。"""
    token: str
    work: Path
    book: str | None
    guard: object
    work_guard: object = None
    stage: str = "front"
    message: str = ""
    reading: Reading | None = None
    meta: dict = field(default_factory=dict)
    confident: dict = field(default_factory=dict)
    uncertain: list = field(default_factory=list)
    source: str | None = None
    error: str | None = None
    result: dict | None = None
    generation: int = 0
    version: dict = field(default_factory=lambda: {"front": 0, "back": 0})
    mat: object = None  # 何も置かれていないマットの灰色の縮小画面（表紙の段で最初に何も無かったときだけ）
    lock: object = field(default_factory=threading.RLock)
    calling: int | None = None  # 外部呼び出し（NDL、Haiku）を最後に始めた世代
    created: str | None = None  # book.json を保存できた本の ID（後片付けの失敗のあとで、同じ登録が別の本を作らないため）
    created_meta: dict | None = None
    created_source: str | None = None
    created_uncertain: list | None = None


def _take_book_lock(path):
    """本のフォルダに scan.lock を自前で作って、そのパスを返す（作れなければ「使用中」の ValueError）。

    capture.book_lock と違い、返すときに何も消さない。本を動かしたあとに元のパスの lock を消すと、
    別のインスタンスが同じ ID で取った新しい lock を消してしまうため。初期化に失敗したら lock を消す。"""
    lock = path / "scan.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise ValueError("この本は別の撮影（scan.py または capture.py）で使用中です（scan.lock）") from None
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(json.dumps({
                "pid": os.getpid(), "started_at": datetime.now().astimezone().isoformat(),
            }) + "\n")
    except BaseException:
        with suppress(OSError):
            lock.unlink(missing_ok=True)
        raise
    return lock


def _send_to_trash(path):
    """OS のごみ箱へ送る（テストでは差し替える）。"""
    import send2trash

    send2trash.send2trash(str(path))


NO_SEND_REASON = "裏の処理をしない設定（--no-process）なので、ページ番号は読みません"
NO_SEND_WARNING = "裏の処理をしない設定（--no-process）なので、撮影時のページ番号は読んでいません。抜けは処理のあと（process.py）で確かめます"
SCANNER_UNAVAILABLE_WARNING = "撮影時のページ番号の読み取りは使えませんでした。抜けは処理のあと（process.py）で確かめます"


class NoSendReader:
    """--no-process のとき、ページの帯の画像をどこにも送らない読み取り役。"""

    def read(self, bands):
        raise pagenum.ReaderUnavailable(NO_SEND_REASON)


def _trash_owner_path(folder):
    return folder.with_name(folder.name + ".owner")


def _trash_owner(folder):
    """.trash の本のフォルダを移したインスタンスの pid。印がない・読めないときは None。"""
    try:
        pid = json.loads(_trash_owner_path(folder).read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError, AttributeError):
        return None
    return pid if type(pid) is int else None


def _pid_alive(pid):
    """その pid のプロセスが生きているか。確かめられないときは生きているとみなす。"""
    if type(pid) is not int or pid <= 0:
        return True
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.GetLastError() != 87  # 87: そのプロセスがない
        try:
            code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class _RelocatedLock:
    """移したフォルダの中の scan.lock を、返すときに消す（capture.book_lock は入った時のパスを消すため）。"""

    def __init__(self, folder):
        self.path = folder / "scan.lock"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)
        return False


def _lock_owner_alive(folder):
    """folder/scan.lock の持ち主が生きている（または読めない）なら True。lock がなければ None。"""
    lock = folder / "scan.lock"
    if not lock.exists():
        return None
    try:
        pid = json.loads(lock.read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError, AttributeError):
        return True
    return _pid_alive(pid)


def sweep_register_folders(root):
    """異常終了で残った登録の作業フォルダ（.register-*、公開前の .registering-*）を消す。
    新しい本でも表紙の撮り直しでも、登録中は作業フォルダに scan.lock を置く。
    scan.lock がない、または scan.lock の pid のプロセスが生きていないものだけ。読めない lock や生きているものは残す。
    一時名（.registering-<pid>-<乱数>）は、名前の pid が生きていれば消さず、死んでいれば lock の有無に関わらず消す。
    pid が読めない古い形式は、lock の持ち主で決め、lock がなければ mtime が古いものだけ消す。"""
    if not root.is_dir():
        return
    for work in root.glob(f"{REGISTER_PREFIX}*"):
        if not work.is_dir() or work.is_symlink():
            continue
        if _lock_owner_alive(work):
            continue
        shutil.rmtree(work, ignore_errors=True)
    for work in root.glob(f"{REGISTERING_PREFIX}*"):
        if not work.is_dir() or work.is_symlink():
            continue
        named = re.fullmatch(r"(\d+)-[^-]+", work.name[len(REGISTERING_PREFIX):])
        if named:
            if _pid_alive(int(named.group(1))):
                continue
            shutil.rmtree(work, ignore_errors=True)
            continue
        alive = _lock_owner_alive(work)
        if alive is None:
            try:
                if time.time() - work.stat().st_mtime < REGISTERING_STALE_S:
                    continue
            except OSError:
                continue
        elif alive:
            continue
        shutil.rmtree(work, ignore_errors=True)


class App:
    def __init__(self, books_dir: Path, *, book=None, config=None, record=True, camera_factory=None,
                 process_command=None, no_process=False):
        self.root = books_dir.resolve()
        self.process_command = process_command
        self.no_process = no_process
        self.null_processor = NullProcessor()
        self.processors = {}
        self.processors_lock = threading.Lock()
        self.preferred = book
        self.config = config
        self.record = record
        self.camera = CameraHub(camera_factory)
        self.mutations = threading.Lock()
        self.decisions_lock = threading.Lock()
        self.finished = threading.Event()
        self.stopped_by = None
        self.active = None
        self.stopping = False
        self.current_sessions = {}
        self.sessions = []
        self.warnings = []
        self.last_book = None
        self.last_capture = None
        self.pagenum_threads = []
        # 撮り直しの世代（本, 撮影）。古い読み取りが新しい画像の結果を上書きしないための番号。
        self.retake_generation = {}
        self.retake_lock = threading.Lock()
        # ページ番号の読み取りが残っている本（ID → 件数）。retake_lock で守る。
        self.pagenum_active = {}
        self.raw_cache = {}
        self.raw_cache_lock = threading.Lock()
        # 表紙で本を登録している途中の状態（Registration）と、ごみ箱に移した本（元に戻す札 -> 移した先）。
        self.registration = None
        self.known_mat = None  # 分かった空のマットの画面。次の登録の mat の初期値にする（カメラは動かない前提）
        self.trashed = {}
        self.trashed_sessions = {}  # 元に戻す札 -> ごみ箱に移した本の読書の要約の行
        self.error = None
        if book is not None:
            path = self.path(book, must_exist=False)
            path.mkdir(parents=True, exist_ok=True)
            if not self.is_book(path):
                write_json(path / "book.json", {"title": book, "total_pages": None, "created_at": timestamp()})
        sweep_register_folders(self.root)
        # 前の回で .trash に残ったものは、起動のときに OS のごみ箱へ送る。
        self._empty_trash()

    def path(self, book, *, must_exist=True):
        if not isinstance(book, str) or not cli.BOOK_ID_RE.fullmatch(book):
            raise ValueError("本の ID は英数字、ハイフン、アンダースコアだけ使えます")
        path = self.root / book
        if path.resolve() != path:
            raise ValueError("本棚の外を指す本の ID は使えません")
        if must_exist and not self.is_book(path):
            raise ValueError("本棚にその本がありません")
        return path

    @staticmethod
    def is_book(path):
        return path.is_dir() and ((path / "raw").is_dir() or (path / "ledger.json").is_file()
                                  or (path / "book.json").is_file())

    @staticmethod
    def history(path):
        sessions = read_json(path / "reading.json", {}).get("sessions")
        if not isinstance(sessions, list):
            return []
        return [row for row in sessions if isinstance(row, dict) and isinstance(row.get("session"), str)]

    def book(self, id):
        path = self.path(id)
        return Book(path, self.history(path))

    def processor(self, id):
        if self.no_process:
            return self.null_processor
        with self.processors_lock:
            if id not in self.processors:
                self.processors[id] = Processor(id, self.root, command=self.process_command,
                                                warn=self.warnings.append,
                                                decisions_lock=self.decisions_lock)
            return self.processors[id]

    def processing(self, id):
        """本棚などの表示用の状態。経過時間だけでは画面を描き直さない。"""
        status = self._processing_status(id)
        if status is not None:
            status.pop("elapsed_s", None)
            status.pop("step_elapsed_s", None)
        return status

    def _processing_status(self, id):
        with self.processors_lock:
            processor = self.processors.get(id)
        return processor.status() if processor is not None else None

    def finalize_pending(self, id):
        return read_pending(self.root / id)["finalize"]

    def pending_shots(self, id):
        """中断で残った撮影の番号（raw/<番号>.jpg があるものだけ）。"""
        return _pending_on_disk(self.root / id)

    def interrupted_shots(self, id):
        """保留のうち、いまの処理が扱っていないもの（中断で残った分）。"""
        with self.processors_lock:
            processor = self.processors.get(id)
        if processor is None:
            return self.pending_shots(id)
        return processor.interrupted()

    def in_flight(self, id):
        with self.processors_lock:
            processor = self.processors.get(id)
        return processor.in_flight() if processor is not None else set()

    def feed(self, reading):
        """読書で増えた撮影を裏の処理に入れる（撮り直しで番号が戻る場合も、ファイル名の集合で差を取る）。"""
        scanner = reading.scanner
        names = {row["file"] for row in list(getattr(scanner, "shots", []))}
        raw = self.root / reading.id / "raw"
        processor = self.processor(reading.id)
        gone = sorted(Path(name).stem for name in reading.fed - names if not (raw / name).exists())
        if gone:
            processor.discard(gone)
        new = names - reading.fed
        new |= self._requeue_changes(reading)
        reading.fed = names
        if new:
            shots = [Path(name).stem for name in sorted(new)]
            processor.enqueue(shots)

    def _requeue_changes(self, reading):
        """スキャナーが画像を置き換えた撮影（improved）と、取り消して撮り直した撮影（retaken）のうち、
        まだ裏の処理へ入れていないものの名前を返す（読書・撮り足し・撮り直しで共通）。

        置き換えは同じファイル名のまま画像だけ変わるので、前の回の撮影も入れ直す。取り消して同じ番号で
        撮り直した分は、名前の集合が変わらないため、取り消しの記録から拾う。
        撮り直しは、新しい画像 N が差し替えで S の番号に変わる（N の画像は差し替えの時点で最終のもの）ので、
        差し替えの手順（_finish_retake）に任せ、ここでは数えるだけで入れない。"""
        scanner = reading.scanner
        raw = self.root / reading.id / "raw"
        improved = list(getattr(scanner, "improved", []))
        fresh_improved = improved[reading.improved_seen:]
        reading.improved_seen = len(improved)
        retaken = list(getattr(scanner, "retaken", []))
        fresh_retaken = retaken[reading.retaken_seen:]
        reading.retaken_seen = len(retaken)
        if getattr(reading, "kind", None) == "retake":
            return set()
        names = {row["file"] for row in list(getattr(scanner, "shots", []))}
        found = {row["file"] for row in fresh_improved
                 if isinstance(row, dict) and isinstance(row.get("file"), str) and (raw / row["file"]).exists()}
        found.update(name for name in fresh_retaken if name in names)
        return found

    def watch(self, reading):
        """撮影が増えたときの処理。読書は裏の処理へ、撮り足しは台帳へ、撮り直しは止める。"""
        if reading.kind == "fill":
            self._fill_new(reading)
        elif reading.kind == "retake":
            self._requeue_changes(reading)
            self._retake_ready(reading)
        elif reading.kind == "register":
            self._register_ready(reading)
        else:
            self.feed(reading)

    def _fill_new(self, reading):
        """撮り足した撮影を、前の撮影の後ろに並べて裏の処理に入れる。"""
        scanner, result = reading.scanner, reading.result
        names = [row["file"] for row in list(scanner.shots)]
        for name in names:
            if name in reading.fed:
                continue
            reading.fed.add(name)
            shot = Path(name).stem
            with reading.result_lock:
                previous = result["shots"][-1] if result["shots"] else reading.target["after_shot"]
            # 登録と置き場所の両方が済むまで、止めるときの再試行の対象に残す。
            self._register_and_place(reading, shot, previous, last=True)
            with reading.result_lock:
                result["shots"].append(shot)
            self.processor(reading.id).enqueue([shot])
        # 撮り足し中に置き換えられた画像も入れ直す（台帳の順には入れ直さない）。
        again = sorted(self._requeue_changes(reading))
        if again:
            shots = [Path(name).stem for name in again]
            self.processor(reading.id).enqueue(shots)

    def _register_and_place(self, reading, shot, previous, *, last):
        """撮り足した撮影を台帳に登録し、置き場所を書く。どちらかが失敗したら、止めるときにもう一度試す。"""
        try:
            ledger.ensure_shot(reading.scanner.book_dir, shot, [], session=reading.scanner.session)
        except Exception as exc:
            reading.unplaced.append((shot, previous))
            self.warnings.append(f"撮り足した {shot} を台帳に置けませんでした（{cli.safe_message(exc)}）")
            return False
        return self._place_after(reading, shot, previous, last=last)

    def _place_after(self, reading, shot, previous, *, last=True):
        """撮り足した撮影の置き場所を台帳に書く。失敗したら、止めるときにもう一度試す。

        次の見開き（before_shot）が同じ前の撮影か撮り足しの列の後ろに付いているときは、最後に撮り足した
        撮影の後ろへ付け替える（台帳は同じ after を持つ撮影を番号順に並べるので、そのままだと後から撮った
        撮影が次の見開きの後ろに並ぶ）。両方を 1 回の更新で書くので、失敗したらどちらも書かれない。"""
        book_dir = reading.scanner.book_dir
        # 置き場所と付け替えは 1 回の台帳の更新で書く（片方だけ書けて、同じ after が並ぶ状態を作らない）。
        try:
            afters = {shot: previous}
            if last:
                anchored = self._anchor_before(reading, shot)
                if anchored is not None:
                    afters[anchored] = shot
            ledger.set_afters(book_dir, afters)
        except Exception as exc:
            reading.unplaced.append((shot, previous))
            self.warnings.append(f"撮り足した {shot} の置き場所を台帳に書けませんでした（{cli.safe_message(exc)}）")
            return False
        return True

    def _anchor_before(self, reading, shot):
        """付け替える次の見開きの番号（付け替えが要らなければ None）。書き込みはしない。"""
        before = (reading.target or {}).get("before_shot")
        if not before:
            return None
        entry = ledger.load(reading.scanner.book_dir)["shots"].get(before)
        if entry is None:
            return None
        with reading.result_lock:
            chain = {reading.target["after_shot"], *reading.result.get("shots", ())}
        if entry.get("after") in chain and entry.get("after") != shot:
            return before
        return None

    def _retry_unplaced(self, reading):
        left, reading.unplaced = reading.unplaced, []
        with reading.result_lock:
            newest = reading.result["shots"][-1] if reading.result.get("shots") else None
        for shot, previous in left:
            if not self._register_and_place(reading, shot, previous, last=shot == newest):
                # 2 回目も失敗したら、これ以上は試さず、本の順に並ばないことを知らせる。
                reading.unplaced = []
                self.warnings.append(f"撮り足した {shot} は本の順に並んでいない可能性があります（台帳を確かめてください）")
        reading.unplaced = []

    def _retake_ready(self, reading):
        scanner = reading.scanner
        if reading.finishing:
            return
        with scanner.changed:
            ready = len(scanner.shots) >= 1 and not scanner.pending
        if not ready:
            return
        reading.finishing = True
        # 差し替える前に、新しい画像を単独の撮影として台帳と保留に載せる（途中で終わっても残る）。
        self._hold_retake_shot(reading)
        threading.Thread(target=self._auto_stop, args=(reading,), daemon=True).start()

    def _auto_stop(self, reading):
        """1 枚撮れたら、別のスレッドで止める（停止はスキャナーのスレッドの終わりを待つため）。"""
        try:
            if not self.mutations.acquire(timeout=60):
                self.warnings.append("撮り直しを止められませんでした")
                return
            try:
                if self.active is reading:
                    self._stop_locked("retake", False, 60)
            finally:
                self.mutations.release()
        except Exception as exc:
            self.warnings.append(f"撮り直しを止められませんでした（{cli.safe_message(exc)}）")

    def _hold_retake_shot(self, reading):
        """撮り直しで撮れた新しい画像 N を、差し替えの前に台帳と保留に載せる。載せた N を返す。

        差し替えの前にアプリが終わっても、N は単独の撮影として台帳・保留に残り、元の撮影 S は古いままになる。"""
        scanner = reading.scanner
        shots = [Path(row["file"]).stem for row in list(scanner.shots)]
        if not shots:
            return None
        new = shots[0]
        if reading.held == new:
            return new
        reading.hold_failure = None
        try:
            ledger.ensure_shot(scanner.book_dir, new, [], session=scanner.session)
        except Exception as exc:
            reading.hold_failure = "新しい画像を台帳に載せられませんでした"
            self.warnings.append(f"撮り直しの新しい画像 {new} を台帳に載せられませんでした（{cli.safe_message(exc)}）")
            return None
        if not self.processor(reading.id).update_pending(add=[new]):
            reading.hold_failure = "新しい画像を保留の記録に載せられませんでした"
            self.warnings.append(f"撮り直しの新しい画像 {new} を保留の記録に載せられませんでした。"
                                 f"新しい画像は raw/{new}.jpg にあり、元の撮影は動かしていません")
            return None
        reading.held = new
        return new

    def _restore_ledger(self, path, before):
        def restore(data, now):
            for key, entry in before.items():
                data["shots"][key] = entry
        ledger._change(path, restore)

    def _finish_retake(self, reading):
        """新しい撮影 N を、撮り直す撮影 S の番号に差し替える。差し替えたら {N.jpg: S.jpg} を返す。

        失敗したら、画像と台帳を差し替え前に戻す（N は単独の撮影として残り、処理される）。"""
        scanner, result = reading.scanner, reading.result
        rows = list(scanner.shots)
        shots = [Path(row["file"]).stem for row in rows]
        if not shots:
            return None
        path = scanner.book_dir
        old, new = reading.target["shot"], shots[0]
        raw = path / "raw"
        processor = self.processor(reading.id)
        if self._hold_retake_shot(reading) is None:
            reason = reading.hold_failure or "新しい画像を台帳に載せられませんでした"
            with reading.result_lock:
                result.update(error=f"撮り直しを反映できませんでした（{reason}）。新しい画像は raw/{new}.jpg に残っています",
                              done=False)
            self.warnings.append(result["error"])
            processor.enqueue([new])
            return None
        archived = None
        swapped = False
        before = {}
        try:
            data = ledger.load(path)["shots"]
            before = {key: copy.deepcopy(data[key]) for key in (old, new) if key in data}
            archive = raw / "_retake"
            archive.mkdir(exist_ok=True)
            destination = archive / f"{old}.jpg"
            if destination.exists():
                destination = Path(tempfile.mkdtemp(prefix="retake-", dir=archive)) / destination.name
            (raw / f"{old}.jpg").rename(destination)
            archived = destination
            capture.publish_no_overwrite(raw / f"{new}.jpg", raw / f"{old}.jpg")
            swapped = True
            pages = [row["page"] for row in ledger.load(path)["derived"]["pages"] if row["shot"] == old]
            with self.retake_lock:
                ledger.record_retake(path, old)
                ledger.ensure_shot(path, old, [], session=scanner.session)
                ledger.remove_shot(path, new)
                key = (path.name, old)
                generation = self.retake_generation.get(key, 0) + 1
                self.retake_generation[key] = generation
        except Exception as exc:
            # 戻せるところまで戻す（撮った新しい画像は N の番号に残す）。
            try:
                if swapped:
                    capture.publish_no_overwrite(raw / f"{old}.jpg", raw / f"{new}.jpg")
                if archived is not None:
                    archived.rename(raw / f"{old}.jpg")
            except OSError:
                self.warnings.append("撮り直しの差し替えを元に戻せませんでした。raw/_retake を確認してください")
            if before:
                try:
                    self._restore_ledger(path, before)
                except Exception:
                    self.warnings.append("撮り直しの差し替えの途中で台帳を戻せませんでした。台帳を確かめてください")
            processor.enqueue([new])
            reason = cli.safe_message(exc)
            with reading.result_lock:
                result.update(error=f"撮り直しを反映できませんでした（{reason}）", done=False)
            self.warnings.append(result["error"])
            return None
        # N の保留と成果物を外し（N は S に変わった）、S を処理し直す。
        guide = rows[0]["guide"] if "guide" in rows[0] else correct.guide_for(raw, new)
        try:
            correct.write_guide(raw, old, guide)
            correct.write_guide(raw, new, None)
        except (OSError, ValueError, RecursionError) as exc:
            self.warnings.append(f"撮影の中央線を記録できませんでした（{cli.safe_message(exc)}）")
        processor.discard([new])
        processor.update_pending(add=[old])
        for extra in shots[1:]:
            try:
                ledger.ensure_shot(path, extra, [], session=scanner.session)
            except Exception:
                pass
            processor.enqueue([extra])
        try:
            # 判定の確認と保存（review_decide）と同じ retake_lock の中で消す。順序は retake_lock → decisions_lock。
            with self.retake_lock:
                self._forget_decisions(path, old)
        except OSError as exc:
            self.warnings.append(f"確認の判定を消せませんでした（{cli.safe_message(exc)}）")
        processor.enqueue([old])
        if self.no_process:
            self.warnings.append("裏の処理をしない起動のため、撮り直した見開きのページ番号は読んでいません。処理のあとで確かめます")
        else:
            thread = threading.Thread(target=self._read_page_numbers, args=(path, old, generation), daemon=True)
            with self.retake_lock:
                self.pagenum_active[path.name] = self.pagenum_active.get(path.name, 0) + 1
            try:
                self.pagenum_threads.append(thread)
                thread.start()
            except BaseException:
                self._pagenum_done(path.name)
                if thread in self.pagenum_threads:
                    self.pagenum_threads.remove(thread)
                raise
        with reading.result_lock:
            result.update(pages=pages or [old], done=True)
        return {f"{new}.jpg": f"{old}.jpg"}

    def _forget_decisions(self, path, shot):
        """撮り直した見開きのページの判定を消す（再確認の対象にする）。"""
        with self.decisions_lock:
            file = path / "review" / "decisions.json"
            pages = read_json(file, {}).get("pages")
            if not isinstance(pages, dict):
                return
            kept = {key: value for key, value in pages.items() if not key.startswith(shot)}
            if len(kept) != len(pages):
                write_json(file, {"version": 1, "pages": kept})

    def _pagenum_done(self, id):
        with self.retake_lock:
            count = self.pagenum_active.get(id, 0) - 1
            if count > 0:
                self.pagenum_active[id] = count
            else:
                self.pagenum_active.pop(id, None)

    def _read_page_numbers(self, path, shot, generation):
        try:
            self._read_page_numbers_body(path, shot, generation)
        finally:
            self._pagenum_done(path.name)

    def _read_page_numbers_body(self, path, shot, generation):
        try:
            reader = pagenum.LlmReader(usage_path=path / "usage.jsonl")
            sides, readings, unavailable = pagenum._read_capture(path, shot, reader)
            # 確認と書き込みは同じ鍵の中で行う。新しい撮り直しがあれば、この結果は捨てる。
            with self.retake_lock:
                if self.retake_generation.get((path.name, shot), 0) == generation:
                    pagenum._record_capture(path, shot, sides, readings, session=None)
            if unavailable is not None:
                raise unavailable
        except pagenum.ReaderUnavailable:
            self.warnings.append("撮り直した見開きのページ番号の読み取りは使えませんでした。処理のあとで確かめます")
        except Exception:
            self.warnings.append("撮り直した見開きのページ番号を読めませんでした")

    def capture_stop(self):
        """撮り足しを終える（撮り直しの途中でやめる場合も）。結果を返す。"""
        return self._capture_stop(self.active)

    def _capture_stop(self, reading):
        if reading is not None and reading.kind in CAPTURE_KINDS:
            try:
                # 止めるのは、要求を受けたときの撮影だけ。待っている間に別の撮影が始まっていても止めない。
                self.stop("button", timeout=60, expected=reading)
            except ValueError:
                # 撮り直しが自動で止まったところだった。
                pass
            if reading.final is not None:
                return reading.final
            last = self.last_capture
            return last if last is not None else {**reading.snapshot(), "book": reading.id}
        if self.last_capture is not None:
            return self.last_capture
        raise ValueError("撮り直し・撮り足しの最中ではありません")

    def shelf(self):
        books = []
        if self.root.is_dir():
            active = self.active
            for path in self.root.iterdir():
                if cli.BOOK_ID_RE.fullmatch(path.name) and path.resolve() == path and self.is_book(path):
                    session = active.scanner.session if active and active.id == path.name else None
                    try:
                        item = Book(path, self.history(path)).shelf_item(session)
                        item["processing"] = self.processing(path.name)
                        item["finalize_pending"] = self.finalize_pending(path.name)
                        item["pending_shots"] = len(self.interrupted_shots(path.name))
                        books.append(item)
                    except (OSError, ValueError):
                        # ほかの本は、台帳を読めない本があっても表示する。
                        continue
        books.sort(key=lambda row: (
            row["id"] != self.preferred, -(session_time(row["last_read"]) or 0), row["id"],
        ))
        return {"books": books, "default_id": date_id(), "preferred": self.preferred}

    def _mkdir_dated(self):
        """book-YYYYMMDD の本のフォルダを作る（重なれば -2, -3…）。self.mutations の中で呼ぶ。"""
        stem = date_id()
        suffix = 1
        while True:
            path = self.root / (stem if suffix == 1 else f"{stem}-{suffix}")
            try:
                path.mkdir()
                return path
            except FileExistsError:
                suffix += 1

    @staticmethod
    def _clean_title(title):
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200:
            raise ValueError("書名は 1〜200 文字で入力してください")
        return title.strip()

    @staticmethod
    def _clean_total(total):
        if total is not None and (type(total) is not int or total < 1):
            raise ValueError("総ページ数は 1 以上の整数で入力してください")
        if total is not None and total > MAX_TOTAL_PAGES:
            raise ValueError(f"総ページ数は {MAX_TOTAL_PAGES} までにしてください")
        return total

    @staticmethod
    def _clean_field(value, label):
        if value is None:
            return ""
        if not isinstance(value, str) or len(value.strip()) > META_FIELD_MAX:
            raise ValueError(f"{label}は {META_FIELD_MAX} 文字以内で入力してください")
        return value.strip()

    def create(self, data):
        title = data.get("title")
        self._clean_title(title)
        total = self._clean_total(data.get("total_pages"))
        with self.mutations:
            self.root.mkdir(parents=True, exist_ok=True)
            if "id" in data:
                path = self.path(data["id"], must_exist=False)
                try:
                    path.mkdir()
                except FileExistsError:
                    raise ValueError("その ID は既に使われています") from None
            else:
                path = self._mkdir_dated()
            try:
                write_json(path / "book.json", {"title": title.strip(), "total_pages": total,
                                               "created_at": timestamp()})
            except OSError:
                path.rmdir()
                raise
        return {"id": path.name}

    def _history_entry(self, path, session, *, start=False):
        history = self.history(path)
        entry = next((row for row in history if row["session"] == session), None)
        if entry is None and start:
            entry = {"session": session, "started_at": timestamp(), "ended_at": None, "closed": False}
            history.append(entry)
        if entry is None:
            raise ValueError("その読書の記録がありません")
        return history, entry

    def start(self, id, mode):
        if mode not in ("reading", "batch"):
            raise ValueError("読書のモードを指定してください")
        return self._begin(id, mode)

    def start_capture(self, data):
        """撮り直し（kind=retake）か撮り足し（kind=fill）のために、読書と同じ準備でカメラを使い始める。"""
        kind = data.get("kind")
        if kind not in CAPTURE_KINDS:
            raise ValueError("kind は retake か fill にしてください")
        id = data.get("book")
        path = self.path(id)
        if kind == "retake":
            shot = data.get("shot")
            if not isinstance(shot, str) or not SHOT_ID_RE.fullmatch(shot):
                raise ValueError("撮影番号は 4 桁の数字で指定してください")
            if not (path / "raw" / f"{shot}.jpg").is_file():
                raise ValueError("その撮影の画像がありません")
            target = {"shot": shot}
        else:
            after, before = data.get("after_shot"), data.get("before_shot")
            if not isinstance(after, str) or not SHOT_ID_RE.fullmatch(after):
                raise ValueError("前の撮影番号は 4 桁の数字で指定してください")
            if before is not None and (not isinstance(before, str) or not SHOT_ID_RE.fullmatch(before)):
                raise ValueError("次の撮影番号は 4 桁の数字で指定してください")
            if after not in ledger.load(path)["shots"]:
                raise ValueError("前の撮影が台帳にありません")
            target = {"after_shot": after, "before_shot": before}
        return self._begin(id, kind, target)

    def _last_session(self, path):
        history = self.history(path)
        return history[-1]["session"] if history else None

    def _lock_existing_book(self, path):
        """本のフォルダの lock を取り、まだ本が残っているか確かめる。なければ lock を返して ValueError を上げる。"""
        guard = capture.book_lock(path)
        guard.__enter__()
        if not self.is_book(path):
            # lock を取る前に別のインスタンスが改名・削除した。book_lock が作り直した空のフォルダを残さない。
            guard.__exit__(None, None, None)
            with suppress(OSError):
                path.rmdir()
            raise ValueError("その本は見つかりません（改名または削除されました）")
        return guard

    def _begin(self, id, kind, target=None):
        capturing = kind in CAPTURE_KINDS
        with self.mutations:
            if self.finished.is_set():
                raise ValueError("画面を終了しています")
            if self.stopping:
                raise ValueError("前の読書を止めています")
            if self.active is not None:
                raise ValueError("読書中の本があります")
            if self._registering():
                raise ValueError("本の登録の途中です")
            path = self.path(id)
            book = self.book(id)
            guard = self._lock_existing_book(path)
            try:
                config = detect.load_config(self.config)
                detector = detect.Detector(config)
                if capturing:
                    # 場面に入ったときに開いているページは撮らない（8-57）。
                    detector = ArmedDetector(detector)
                # 撮り直しの撮影は、差し替えたあとの番号でページ番号を読む。
                options = {"pagenum": False} if kind == "retake" else {}
                if self.no_process:
                    # 画像を送らない設定なので、ページ番号の読み取りには何も送らない読み取り役を使う。
                    options["pagenum_reader"] = NoSendReader()
                # 撮り直しは台帳の照合をしない batch にする。reading だと、対象の撮影 S が台帳の候補に入り、
                # 開き直した S が same_page と判定されて撮れない。batch は候補の撮影・置き換えも栞の記録もしない。
                scanner = scan.Scanner(path, record=self.record, sound=False,
                                       mode="batch" if kind in ("batch", "retake") else "reading", **options)
                scanner.session = (self.current_sessions.get(id)
                                   or (self._last_session(path) if capturing else None) or timestamp())
                result = {}
                if kind == "retake":
                    result = {"kind": kind, "shot": target["shot"], "pages": [], "done": False}
                elif kind == "fill":
                    result = {"kind": kind, **target, "shots": [], "done": False}
                gutter = book.meta.get("gutter")
                reading = Reading(id, book.title, kind, scanner, guard,
                                  kind=kind, target=target, result=result, detector=detector,
                                  gutter=gutter if valid_gutter(gutter) else None)
                scanner.guide = reading.gutter
                self.active = reading
                self.last_capture = None
                self.camera.open(self.finished)
                history, entry = self._history_entry(path, scanner.session, start=True)
                entry.update(ended_at=None, reading_s=reading_seconds(entry) or 0)
                if not capturing:
                    entry["closed"] = False
                write_json(path / "reading.json", {"sessions": history})
                reading.thread = threading.Thread(target=self._run_scanner, args=(reading, detector, config))
                reading.reading_started = time.perf_counter()
                reading.thread.start()
                self.current_sessions[id] = scanner.session
                self.last_book = id
                # 撮り直し・撮り足しの最中は、前の回の残りを動かさない（差し替える画像を処理しないため）。
                if not capturing:
                    left = sorted({name[:4] for name in book.processing if name[:4].isdigit()}
                                  | set(self.pending_shots(id)))
                    if left:
                        self.processor(id).enqueue(left)
                    if self.finalize_pending(id):
                        self.processor(id).finalize()
                return {"book": id, "session": scanner.session, "reading_id": reading.reading_id,
                        "mode": kind, "kind": kind, "target": target}
            except BaseException:
                self.active = None
                guard.__exit__(None, None, None)
                raise

    def _run_scanner(self, reading, detector, config):
        scanner = reading.scanner

        @contextmanager
        def source():
            with self.camera.source(scanner.stop_event) as frames:
                def observed():
                    for frame in frames:
                        yield frame
                        reading.status()
                        self.watch(reading)

                yield observed()

        scanner.run(source(), detector, detect.downscale, config)

    def reading_status(self):
        active = self.active
        if active is None or active.kind == "register":
            return {"phase": "shelf" if active is None else "register", "book": None, "session": None, "mode": None, "scanner": None,
                    "attention": None, "today_pages": 0, "state": None, "count": 0, "improvements": 0,
                    "bookmark": None, "camera": self.camera.state, "note": None, "latest": None, "gutter": None,
                    "reading_id": None,
                    "processing": None, "kind": None if active is None else "register", "target": None,
                    "armed": None if active is None else (True if getattr(active, "side", None) == "mat"
                                                          else getattr(active.detector, "armed", None)),
                    "result": self.last_capture}
        status, attention = active.status()
        session = active.scanner.session
        derived = status.get("ledger") or {}
        error = active.scanner.error
        return {
            "phase": "reading", "book": active.id, "title": active.title, "session": session,
            "reading_id": active.reading_id,
            "mode": active.mode, "scanner": status, "attention": attention,
            "today_pages": session_group(derived, session).get("pages", 0),
            "state": status.get("state"), "count": status.get("count", 0),
            "improvements": status.get("improvements", 0),
            "gutter": active.gutter if active.kind in ("reading", "batch") else None,
            "bookmark": derived.get("bookmark"), "camera": self.camera.state,
            "note": status.get("note"), "latest": next(iter(status.get("shots") or []), None),
            "error": cli.safe_message(error) if error is not None else None,
            "processing": self.processing(active.id),
            "kind": active.kind, "target": active.target,
            "result": active.snapshot() or None,
            "armed": getattr(active.detector, "armed", None) if active.kind in CAPTURE_KINDS else None,
        }

    def set_reading_gutter(self, data):
        with self.mutations:
            reading = self.active
            if reading is None or reading.kind not in ("reading", "batch"):
                raise ValueError("読書中の本がありません")
            book, session, reading_id = data.get("book"), data.get("session"), data.get("reading_id")
            if (not isinstance(book, str) or not isinstance(session, str) or not isinstance(reading_id, str)
                    or book != reading.id or session != reading.scanner.session
                    or reading_id != reading.reading_id):
                raise ValueError("読書中の本か撮影の回が変わったため中央線を保存しませんでした")
            x = data.get("x")
            if "x" not in data or (x is not None and not valid_gutter(x)):
                raise ValueError("中央線は 5% から 95% の範囲で指定する")
            path = self.path(reading.id) / "book.json"
            try:
                meta = _read_json_for_update(path)
            except (OSError, ValueError, RecursionError) as exc:
                raise ValueError("book.json を読めないため中央線を保存できません") from exc
            meta["gutter"] = x
            write_json(path, meta)
            with reading.scanner.changed:
                reading.gutter = x
                reading.scanner.guide = x
        return {"gutter": x}

    def reading_strip(self):
        reading = self.active
        if reading is None or reading.kind not in ("reading", "batch"):
            return {"items": [], "latest": None}
        scanner = reading.scanner
        names = [row["file"] for row in list(scanner.shots)]
        latest = Path(names[-1]).stem if names else None
        path = self.root / reading.id
        versions = {}
        for image in sorted((path / "raw").glob("*.jpg")):
            if not SHOT_ID_RE.fullmatch(image.stem) or not image.is_file():
                continue
            try:
                versions[image.stem] = image.stat().st_mtime_ns
            except OSError:
                continue
        try:
            derived = ledger.load(path)["derived"]
        except (OSError, ValueError):
            derived = {}
        session = set(session_group(derived, scanner.session).get("shots", []))
        session.update(Path(name).stem for name in names)
        duplicates = {shot for row in derived.get("duplicates", []) for shot in row["shots"]}

        def item(shot, labels, inferred):
            return {"shot": shot, "labels": labels, "inferred": inferred, "session": shot in session,
                    "duplicate": shot in duplicates, "v": versions.get(shot)}

        spreads = []
        for shot, pages in groupby(derived.get("pages", []), key=lambda page: page["shot"]):
            rows = list(pages)
            spreads.append(item(shot, [row["label"] for row in rows], any(row["inferred"] for row in rows)))
        order = [row["shot"] for row in spreads]
        adjacent = set(zip(order, order[1:]))
        gaps = defaultdict(list)
        tail = []
        for row in (*derived.get("missing", []), *derived.get("skipped", [])):
            gap = {"gap": True, **{key: row.get(key) for key in ("kind", "label", "message", "cause")}}
            pair = (row.get("after_shot"), row.get("before_shot"))
            (gaps[pair] if pair in adjacent else tail).append(gap)
        items = []
        for index, spread in enumerate(spreads):
            if index:
                items.extend(gaps.get((order[index - 1], order[index]), ()))
            items.append(spread)
        items.extend(tail)
        items.extend({**item(shot, [], False), "pending": True} for shot in sorted(versions.keys() - set(order)))
        return {"items": items, "latest": latest}

    # ---- 表紙で本を登録する ----

    def _registering(self):
        """登録の途中（done 以外）か。"""
        reg = self.registration
        return reg is not None and reg.stage != "done"

    def _open_registration(self):
        if not self._registering():
            raise ValueError("本の登録の途中ではありません")
        return self.registration

    def register_start(self, data):
        """表紙（と裏表紙）を撮って本を登録し始める。book を渡すと、その本の表紙だけを撮り直す。"""
        book = data.get("book")
        with self.mutations:
            if self.finished.is_set():
                raise ValueError("画面を終了しています")
            if self.stopping:
                raise ValueError("前の読書を止めています")
            if self.active is not None:
                raise ValueError("読書中の本があります")
            if self._registering():
                raise ValueError("本の登録の途中です")
            path = self.path(book) if book is not None else None
            # 一時名のフォルダに scan.lock を取ってから .register-* に公開する（掃除に消されない）。
            work, work_guard = self._open_work_folder()
            if book is not None:
                # 撮り直しでも作業フォルダに持ち主の印（scan.lock）を置き、起動時の片付けから守る。
                try:
                    guard = self._lock_existing_book(path)
                except BaseException:
                    work_guard.__exit__(None, None, None)
                    shutil.rmtree(work, ignore_errors=True)
                    raise
            else:
                guard, work_guard = work_guard, None
            reg = Registration(secrets.token_hex(4), work, book, guard, work_guard, mat=self.known_mat)
            try:
                self._register_capture(reg, "front" if reg.mat is not None else "mat")
            except BaseException:
                self._register_release(reg)
                shutil.rmtree(work, ignore_errors=True)
                raise
            self.registration = reg
            return self._register_status()

    def _open_work_folder(self):
        """登録の作業フォルダ（.register-<乱数>）を作り、中に scan.lock を取って返す。

        先に一時名（.registering-<pid>-<乱数>）で作って lock を取り、改名して公開する。
        掃除は一時名の pid が生きている間は消さない。"""
        token = secrets.token_hex(4)
        temp = self.root / f"{REGISTERING_PREFIX}{os.getpid()}-{token}"
        work = self.root / f"{REGISTER_PREFIX}{token}"
        lock = capture.book_lock(temp)
        try:
            lock.__enter__()
        except BaseException:
            shutil.rmtree(temp, ignore_errors=True)
            raise
        try:
            os.rename(temp, work)
        except BaseException:
            lock.__exit__(None, None, None)
            shutil.rmtree(temp, ignore_errors=True)
            raise
        lock.__exit__(None, None, None)  # 元のパス（もう無い）を消すだけ
        return work, _RelocatedLock(work)

    def _register_capture(self, reg, side):
        """side の画像を 1 枚撮るスキャナーを始める。self.mutations の中で呼ぶ。"""
        shot_dir = reg.work / f"shot-{side}"
        shutil.rmtree(shot_dir, ignore_errors=True)
        config = detect.load_config(self.config)
        # 場面に入ったときに置かれているものは撮らず、動きを見てから止まったものを撮る（8-57）。
        if side == "mat":
            detector = ManualTrigger(MatDetector(config))
        else:
            detector = ManualTrigger(ArmedDetector(CoverDetector(config, mat=reg.mat), forget_suppressed=True))
        scanner = scan.Scanner(shot_dir, record=False, sound=False, mode="batch", pagenum=False)
        reading = Reading(reg.work.name, "", "batch", scanner, nullcontext(), kind="register",
                          detector=detector, side=side)
        self.active = reading
        try:
            self.camera.open(self.finished)
            reading.thread = threading.Thread(target=self._run_scanner, args=(reading, detector, config))
            reading.reading_started = time.perf_counter()
            reading.thread.start()
        except BaseException:
            self.active = None
            raise
        with reg.lock:
            reg.reading = reading
            reg.stage = side
            reg.message = REGISTER_MESSAGES[side]

    def _register_ready(self, reading):
        scanner = reading.scanner
        if reading.finishing:
            return
        with scanner.changed:
            ready = len(scanner.shots) >= 1 and not scanner.pending
        if not ready:
            return
        reading.finishing = True
        threading.Thread(target=self._register_shot_done, args=(reading,), daemon=True).start()

    def _register_halt(self, reading):
        """登録の撮影のスキャナーを止め、カメラを空ける。self.mutations の中で呼ぶ。"""
        scanner = reading.scanner
        self.stopping = True
        try:
            scanner.stop("register")
            if not scanner.done.wait(60):
                raise RuntimeError(_SAVE_UNFINISHED)
            if reading.thread is not None:
                reading.thread.join()
            scanner._close_pagenum()
        finally:
            thread = reading.thread
            if scanner.done.is_set() and thread is not None and not thread.is_alive():
                if self.active is reading:
                    self.active = None
                self.stopping = False

    def _register_shot_done(self, reading):
        """1 枚撮れたら、別のスレッドで止め、切り出して、次の段へ進む。"""
        reg = None
        try:
            if not self.mutations.acquire(timeout=60):
                self.warnings.append("本の登録の撮影を止められませんでした")
                return
            try:
                reg = self.registration  # register_start の代入は self.mutations の中なので、取ってから読む
                if reg is None or self.active is not reading or reg.reading is not reading:
                    return
                self._register_halt(reading)
                self._register_store(reg, reading)
            finally:
                self.mutations.release()
        except Exception as exc:
            if reg is not None:
                reg.error = f"撮影を完了できませんでした（{cli.safe_message(exc)}）"

    @staticmethod
    def _crop_cover(image):
        return _crop_cover_with_method(image)[0]

    def _register_store(self, reg, reading):
        """撮れた画像を cover/<side>.jpg に置き、次の段（裏表紙、書誌の検索、表紙の差し替え）へ進む。"""
        side = reading.side
        shot = next(iter(sorted(reading.scanner.raw_dir.glob("[0-9][0-9][0-9][0-9].jpg"))), None)
        image = None
        if shot is not None:
            data = np.fromfile(shot, dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
        if image is None:
            reg.error = "撮影画像を読めませんでした。もう一度撮ります"
            self._register_capture(reg, side)
            return
        found = getattr(reading.detector, "mat_found", None)
        if side == "mat":
            if found is None:
                found = MatDetector._gray(detect.downscale(image))
            reg.mat = found
            self.known_mat = found
            shutil.rmtree(reg.work / f"shot-{side}", ignore_errors=True)
            with reg.lock:
                reg.error = None
            if reg.book is not None or not (reg.work / "cover" / "front.jpg").is_file():
                self._register_capture(reg, "front")
            elif not (reg.work / "cover" / "back.jpg").is_file():
                self._register_capture(reg, "back")
            else:
                self._register_start_lookup(reg)
            return
        if found is not None:
            if reg.mat is None:
                reg.mat = found
            self.known_mat = found
        cover = reg.work / "cover"
        original = cover / "original"
        original.mkdir(parents=True, exist_ok=True)
        _write_cover_file(original / f"{side}.jpg", scan.jpeg_bytes(image, COVER_JPEG_QUALITY))
        _write_cover_file(cover / f"{side}.jpg", scan.jpeg_bytes(self._crop_cover(image), COVER_JPEG_QUALITY))
        shutil.rmtree(reg.work / f"shot-{side}", ignore_errors=True)
        with reg.lock:
            reg.version[side] += 1
            reg.error = None
        if reg.book is not None:
            self._register_replace_cover(reg)
        elif not (cover / "front.jpg").is_file():
            self._register_capture(reg, "front")
        elif not (cover / "back.jpg").is_file():
            self._register_capture(reg, "back")
        else:
            self._register_start_lookup(reg)

    def _register_start_lookup(self, reg):
        with reg.lock:
            reg.stage = "lookup"
            reg.message = REGISTER_MESSAGES["lookup"]
            reg.reading = None
            generation = reg.generation
        threading.Thread(target=self._register_lookup, args=(reg, generation), daemon=True).start()

    def _register_current(self, reg, generation):
        """この登録が取り消されも撮り直されもしていないかを確かめ、そうなら「この世代で外部呼び出しを始めた」を記録する。

        確認と記録は reg.lock の中でまとめる。取り消しと撮り直しは reg.lock の中で世代を進めるので、
        進めたあとは新しい外部呼び出しが始まらない。self.mutations は取らない。"""
        with reg.lock:
            if self.registration is not reg or reg.generation != generation:
                return False
            reg.calling = generation
            return True

    def _register_lookup(self, reg, generation):
        """バーコード、NDL サーチ、必要なら Haiku の順に書誌を調べる。"""
        found, meta, confident, isbn, error = None, {}, {}, None, None
        try:
            images = {side: (reg.work / "cover" / f"{side}.jpg").read_bytes() for side in COVER_SIDES}
            # 外へ出す前に、まず手元（OpenCV）でバーコードを読む。
            for side in ("back", "front"):
                isbn = bookinfo.read_isbn(bookinfo.decode_image(images[side]))
                if not isbn:
                    original = reg.work / "cover" / "original" / f"{side}.jpg"
                    try:
                        data = original.read_bytes()
                    except FileNotFoundError:
                        pass
                    else:
                        isbn = bookinfo.read_isbn(bookinfo.decode_image(data))
                if isbn:
                    break
            # 外へ出す呼び出しの直前ごとに、取り消されていないか確かめる。
            lookup_failed = False
            if isbn:
                if not self._register_current(reg, generation):
                    return
                try:
                    found = bookinfo.lookup_ndl(isbn)
                except bookinfo.LookupFailed:
                    # 通信障害は「見つからなければ Haiku で読む」の範囲に入らない。画像は送らず、手入力にする。
                    lookup_failed = True
                    error = NDL_UNREACHABLE_MESSAGE
            if found is None and not lookup_failed and not self.no_process:
                if not self._register_current(reg, generation):
                    return
                try:
                    read = bookinfo.read_cover(images["front"], images["back"],
                                               usage_path=reg.work / "usage.jsonl")
                except Exception as exc:
                    error = f"表紙の文字を読み取れませんでした（{cli.safe_message(exc)}）"
                else:
                    meta = {key: read[key] for key in ("title", "author", "publisher")}
                    confident = read["confident"]
                    if isbn is None and bookinfo.is_book_isbn(read["isbn"]):
                        isbn = read["isbn"]
                        if not self._register_current(reg, generation):
                            return
                        try:
                            found = bookinfo.lookup_ndl(isbn)
                        except bookinfo.LookupFailed:
                            found = None  # 読んだ書名で続ける
        except Exception as exc:
            error = f"書誌を調べられませんでした（{cli.safe_message(exc)}）"
        with self.mutations:
            if self.registration is not reg or reg.generation != generation:
                return
            try:
                if found is not None:
                    self._register_finish(reg, found, "ndl", [])
                    return
                meta = {"title": meta.get("title", ""), "author": meta.get("author", ""),
                        "publisher": meta.get("publisher", ""), "isbn": isbn or "", "total_pages": None}
                uncertain = [key for key in ("title", "author", "publisher")
                             if not meta[key] or not confident.get(key)]
                if meta["title"] and "title" not in uncertain:
                    self._register_finish(reg, meta, "haiku", uncertain)
                    return
                if error is None:
                    if self.no_process:
                        error = "画像を送らない設定（--no-process）なので、書名を入力してください"
                    elif isbn:
                        error = "国立国会図書館サーチに見つかりませんでした。書名を入力してください"
                with reg.lock:
                    reg.meta, reg.confident, reg.error = meta, confident, error
                    reg.uncertain, reg.source = uncertain, "haiku" if meta["title"] else "manual"
                    reg.stage, reg.message = "needs_input", REGISTER_MESSAGES["needs_input"]
            except Exception as exc:
                with reg.lock:
                    reg.error = f"本を登録できませんでした（{cli.safe_message(exc)}）"
                    reg.stage, reg.message = "needs_input", REGISTER_MESSAGES["needs_input"]

    def _register_release(self, reg):
        # 作業フォルダのロックを先に返す（そのあと呼び出し側が作業フォルダを消す）。
        work_guard, reg.work_guard = reg.work_guard, None
        guard, reg.guard = reg.guard, None
        try:
            if work_guard is not None:
                work_guard.__exit__(None, None, None)
        finally:
            if guard is not None:
                guard.__exit__(None, None, None)

    def _register_finish(self, reg, meta, source, uncertain):
        """作業の表紙を新しい本のフォルダに置き、book.json を書く。self.mutations の中で呼ぶ。"""
        if reg.created is not None:
            # 本は作ってあり、後片付けだけが残っている（再送）。新しい本は作らず、後片付けをやり直して完了にする。
            self._register_cleanup(reg)
            self._register_done(reg, reg.created_meta or meta, reg.created_source or source,
                                reg.created_uncertain if reg.created_uncertain is not None else uncertain)
            return
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._mkdir_dated()
        try:
            shutil.copytree(reg.work / "cover", path / "cover")
            usage = reg.work / "usage.jsonl"
            if usage.is_file():
                shutil.copyfile(usage, path / "usage.jsonl")
            rejected = reg.work / "rejected"
            if rejected.is_dir():
                shutil.copytree(rejected, path / "rejected")
            taken = timestamp()
            write_json(path / "book.json", {
                "title": meta["title"].strip(), "author": meta.get("author") or "",
                "publisher": meta.get("publisher") or "", "isbn": meta.get("isbn") or "",
                "total_pages": meta.get("total_pages"), "created_at": taken,
                "cover": {"front": "cover/front.jpg", "back": "cover/back.jpg", "taken_at": taken},
                "metadata_source": source, "uncertain": list(uncertain),
            })
        except BaseException:
            shutil.rmtree(path, ignore_errors=True)
            raise
        # 本を作った印を残す。以降の後片付けの失敗で、同じ登録がもう一冊作らないように。
        with reg.lock:
            reg.created, reg.created_meta, reg.created_source = path.name, dict(meta), source
            reg.created_uncertain = list(uncertain)
        self._register_cleanup(reg)
        self._register_done(reg, meta, source, uncertain)

    def _register_cleanup(self, reg):
        """作業フォルダの scan.lock を外してから、フォルダごと消す。失敗しても本は作ってあるので、警告にとどめる。"""
        try:
            self._register_release(reg)
            shutil.rmtree(reg.work, ignore_errors=True)
        except Exception as exc:
            self.warnings.append(f"登録の作業フォルダを片付けられませんでした（{cli.safe_message(exc)}）")
            return
        if reg.work.exists():
            self.warnings.append("登録の作業フォルダを片付けられませんでした")

    def _register_done(self, reg, meta, source, uncertain):
        with reg.lock:
            reg.meta = {key: meta.get(key) for key in ("title", "author", "publisher", "isbn", "total_pages")}
            reg.uncertain, reg.source = list(uncertain), source
            reg.result = {"id": reg.created}
            reg.stage, reg.message, reg.error = "done", REGISTER_MESSAGES["done"], None

    def _register_replace_cover(self, reg):
        """既存の本の表紙を撮り直した画像で置き換える（前の画像は cover/_replaced/ に残す）。"""
        path = self.path(reg.book)
        cover = path / "cover"
        (cover / "original").mkdir(parents=True, exist_ok=True)
        files = (Path("original/front.jpg"), Path("front.jpg"))
        # どちらも控えてから差し替え、途中で失敗したら置き換えた分だけ戻す。
        archive = cover / "_replaced"
        archive_name = f"front-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.jpg"
        backups = {}
        for relative in files:
            current = cover / relative
            if current.is_file():
                backup = archive / relative.with_name(archive_name)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(current, backup)
                backups[relative] = backup

        replaced = []
        try:
            for relative in files:
                data = (reg.work / "cover" / relative).read_bytes()
                _write_cover_file(cover / relative, data)
                replaced.append(relative)
            meta = read_json(path / "book.json", {})
            row = meta.get("cover") if isinstance(meta.get("cover"), dict) else {}
            row = {**row, "front": "cover/front.jpg", "taken_at": timestamp()}
            if (cover / "back.jpg").is_file():
                row["back"] = "cover/back.jpg"
            write_json(path / "book.json", {**meta, "cover": row})
        except BaseException:
            for relative in reversed(replaced):
                current = cover / relative
                with suppress(OSError):
                    if relative in backups:
                        _write_cover_file(current, backups[relative].read_bytes())
                    else:
                        current.unlink(missing_ok=True)
            raise
        self._register_release(reg)
        shutil.rmtree(reg.work, ignore_errors=True)
        with reg.lock:
            reg.result = {"id": reg.book}
            reg.stage, reg.message = "done", REGISTER_MESSAGES["done"]

    def _register_status(self):
        reg = self.registration
        if reg is None:
            return {"active": False, "stage": None}
        with reg.lock:
            images = {side: (f"/api/register/image?side={side}&v={reg.version[side]}"
                             if reg.version[side] and reg.stage != "done" else None) for side in COVER_SIDES}
            reading = reg.reading
            scanner_error = reading.scanner.error if reading is not None else None
            return {
                "active": reg.stage != "done", "stage": reg.stage, "message": reg.message,
                "mode": "cover" if reg.book else "new", "book": reg.book, "images": images,
                "isbn": reg.meta.get("isbn") or None, "meta": dict(reg.meta),
                "confident": dict(reg.confident), "uncertain": list(reg.uncertain), "source": reg.source,
                "error": (cli.safe_message(scanner_error) if scanner_error is not None else reg.error),
                "result": reg.result, "camera": self.camera.state, "no_process": self.no_process,
                "armed": (True if reading.side == "mat" else getattr(reading.detector, "armed", None))
                if reading is not None else None,
            }

    def register_status(self):
        return self._register_status()

    def register_retake(self, data):
        side = data.get("side")
        if side not in COVER_SIDES + ("mat",):
            raise ValueError("side は front、back、mat のどれかにしてください")
        with self.mutations:
            reg = self._open_registration()
            if side == "mat":
                if reg.stage not in REGISTER_CAMERA_STAGES:
                    raise ValueError("マットを覚え直せるのは、撮影の段だけです")
            elif reg.book is not None and side != "front":
                raise ValueError("既存の本では表紙だけ撮り直せます")
            with reg.lock:
                # 書誌を調べている途中なら、その結果は捨てる。
                reg.generation += 1
                reg.error = None
                if side != "mat":
                    reg.meta, reg.confident, reg.uncertain = {}, {}, []
                    reg.version[side] += 1
            active = self.active
            if active is not None and active.kind == "register":
                self._register_halt(active)
            if side == "mat":
                # 撮れていた表紙・裏表紙はそのまま残し、覚え直したあと、まだ撮っていない面へ進む。
                reg.mat = None
                self.known_mat = None
            else:
                cover = reg.work / "cover"
                (cover / f"{side}.jpg").unlink(missing_ok=True)
                (cover / "original" / f"{side}.jpg").unlink(missing_ok=True)
            self._register_capture(reg, side)
            return self._register_status()

    def register_shoot(self):
        """「撮る」ボタン。撮影中の検知器に、次のフレームで撮るよう頼む。"""
        with self.mutations:
            reg = self._open_registration()
            with reg.lock:
                reading = reg.reading
                stage = reg.stage
            if stage not in REGISTER_CAMERA_STAGES or reading is None or reading is not self.active:
                raise ValueError("今は撮れません")
            request = getattr(reading.detector, "request", None)
            if request is None:
                raise ValueError("今は撮れません")
            request()
            return self._register_status()

    def register_confirm(self, data):
        """書名が分からなかった本を、利用者が入れた書誌で登録する。"""
        title = self._clean_title(data.get("title"))
        meta = {
            "title": title, "author": self._clean_field(data.get("author"), "著者"),
            "publisher": self._clean_field(data.get("publisher"), "出版社"),
            "isbn": self._clean_field(data.get("isbn"), "ISBN"),
            "total_pages": self._clean_total(data.get("total_pages")),
        }
        with self.mutations:
            reg = self._open_registration()
            if reg.stage != "needs_input":
                raise ValueError("書名を入力する段ではありません")
            with reg.lock:
                read = dict(reg.meta)
                flagged = list(reg.uncertain)
            if not meta["isbn"]:
                meta["isbn"] = read.get("isbn") or ""
            # 書名・著者・総ページ数は利用者が確かめた。ほかは、読んだ値のまま送られたら確からしくないまま残す。
            uncertain = [key for key in flagged
                         if key not in ("title", "author", "total_pages")
                         and str(meta.get(key) or "").strip() == str(read.get(key) or "").strip()]
            self._register_finish(reg, meta, "manual", uncertain)
            return self._register_status()

    def register_cancel(self, *, quiet=False, timeout=None):
        """登録を取り消す（作業のフォルダを消し、撮影を止める）。"""
        if not self.mutations.acquire(timeout=-1 if timeout is None else timeout):
            raise RuntimeError(_SAVE_UNFINISHED)
        try:
            reg = self.registration
            if reg is None or reg.stage == "done":
                self.registration = None
                if quiet:
                    return {"active": False, "stage": None}
                raise ValueError("本の登録の途中ではありません")
            with reg.lock:
                reg.generation += 1
            active = self.active
            if active is not None and active.kind == "register":
                try:
                    self._register_halt(active)
                except BaseException:
                    # 止まらなかったので、撮影の続きに備えて登録の状態・ロック・作業フォルダは残す。
                    # もう一度取り消せば、もう一度止めにいく。
                    reg.error = _SAVE_UNFINISHED
                    raise
            self._register_release(reg)
            shutil.rmtree(reg.work, ignore_errors=True)
            self.registration = None
        finally:
            self.mutations.release()
        return {"active": False, "stage": None}

    def register_image(self, side, size=None):
        """作業中の表紙の縮小画像（JPEG）。なければ None。"""
        reg = self.registration
        if reg is None or side not in COVER_SIDES or reg.stage == "done":
            return None
        return self._scaled_jpeg(reg.work / "cover" / f"{side}.jpg", size or RAW_THUMB_WIDTH, None)

    def _scaled_jpeg(self, file, width, key):
        """画像を幅 width 以下の JPEG にする（拡大はしない）。key があれば、ファイルが変わるまで覚える。"""
        try:
            stat = file.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            if key is not None:
                with self.raw_cache_lock:
                    cached = self.raw_cache.get(key)
                if cached is not None and cached[0] == signature:
                    return cached[1]
            data = np.fromfile(file, dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
            if image is None:
                return None
            height, original = image.shape[:2]
            if width < original:
                image = cv2.resize(image, (width, max(1, round(width * height / original))),
                                   interpolation=cv2.INTER_AREA)
            body = scan.jpeg_bytes(image, 85)
        except (OSError, cv2.error):
            return None
        if key is not None:
            with self.raw_cache_lock:
                self.raw_cache.pop(key, None)
                self.raw_cache[key] = (signature, body)
                while len(self.raw_cache) > RAW_THUMB_CACHE_SIZE:
                    del self.raw_cache[next(iter(self.raw_cache))]
        return body

    def cover_image(self, id, side, size=None):
        """本の表紙・裏表紙の縮小画像（JPEG）。なければ None。パスは本のフォルダの中だけ読む。"""
        if side not in COVER_SIDES:
            return None
        try:
            book = self.path(id)
            root = book.resolve(strict=True)
            file = (root / "cover" / f"{side}.jpg").resolve(strict=True)
        except (ValueError, OSError, RuntimeError):
            return None
        if not file.is_relative_to(root) or not file.is_file():
            return None
        width = COVER_THUMB_WIDTH if size is None else size
        return self._scaled_jpeg(file, width, ("cover", id, side, width))

    # ---- 本の詳細、修正、削除 ----

    @staticmethod
    def _folder_bytes(path):
        total = 0
        for base, _dirs, files in os.walk(path):
            for name in files:
                with suppress(OSError):
                    file = Path(base) / name
                    if not file.is_symlink():
                        total += file.stat().st_size
        return total

    @staticmethod
    def _shot_count(path):
        raw = path / "raw"
        if not raw.is_dir():
            return 0
        return sum(1 for file in raw.glob("*.jpg") if scan.SHOT_NAME.fullmatch(file.name))

    def _other_instance_processing(self, id):
        """別のアプリのインスタンスが、その本の裏の処理をしている印（生きている別の pid）があるか。"""
        folder = self.root / id
        for mark_path in [*folder.glob(PROCESSING_MARKS), folder / PROCESSING_LOCK]:
            mark = read_json(mark_path, {})
            pid = mark.get("pid") if isinstance(mark, dict) else None
            if type(pid) is int and pid != os.getpid() and _pid_alive(pid):
                return True
        return False

    def _busy_reason(self, id, *, own_lock=False):
        """その本の撮影や成果物を変更できない理由。own_lock は、自分が scan.lock を取っているとき。"""
        active = self.active
        if active is not None and active.id == id:
            return "読書中・撮影中の本は変えられません"
        reg = self.registration
        if reg is not None and reg.stage != "done" and reg.book == id:
            return "表紙を撮り直している本は変えられません"
        with self.processors_lock:
            processor = self.processors.get(id)
        if processor is not None:
            if processor.busy():
                return "裏の処理が動いているか待っている本は変えられません"
        # 別のアプリのインスタンスが裏の処理をしている印（自分の印は processors の判定に任せる）。
        if self._other_instance_processing(id):
            return "別のアプリで裏の処理をしている本は変えられません"
        with self.retake_lock:
            reading_numbers = self.pagenum_active.get(id, 0) > 0
        if reading_numbers:
            return "撮り直した見開きのページ番号を読んでいる本は変えられません"
        if not own_lock and (self.root / id / "scan.lock").exists():
            return "撮影の途中の本は変えられません（scan.lock）"
        return None

    def book_info(self, id):
        path = self.path(id)
        book = self.book(id)
        return self._book_info(path, book)

    def _book_info(self, path, book, *, raw_files=None):
        id = path.name
        active = self.active
        session = active.scanner.session if active and active.id == id else None
        has_shots = (None if raw_files is None else
                     bool(book.derived["sessions"] or any(stamp is not None for stamp in raw_files.values())))
        item = book.shelf_item(session, has_shots=has_shots)
        item["processing"] = self.processing(id)
        item["finalize_pending"] = self.finalize_pending(id)
        item["pending_shots"] = len(self.interrupted_shots(id))
        shots = self._shot_count(path) if raw_files is None else len(raw_files)
        reason = self._busy_reason(id)
        uncertain = book.meta.get("uncertain")
        return {
            **item,
            "publisher": book.text("publisher"),
            "metadata_source": book.meta.get("metadata_source"),
            "uncertain": [name for name in uncertain if isinstance(name, str)] if isinstance(uncertain, list) else [],
            "covers": {side: book.cover_url(side) for side in COVER_SIDES},
            "paper": _effective_paper(book.meta.get("paper")),
            "papers": PAPER_NAMES,
            "has_pdf": (path / "pdf" / "book.pdf").is_file(),
            "has_markdown": (path / "md" / "book.md").is_file(),
            "shot_count": shots,
            "size_bytes": self._folder_bytes(path),
            "deletable": reason is None, "delete_reason": reason,
            "renamable": reason is None and shots == 0,
        }

    def book_pages(self, id):
        path = self.path(id, must_exist=False)
        if not self.is_book(path):
            raise NotFound("本棚にその本がありません")
        book = Book(path, self.history(path))
        raw_files = file_stamps(path / "raw", scan.SHOT_NAME)
        info = self._book_info(path, book, raw_files=raw_files)
        session = self.current_sessions.get(id)
        entries = book.page_entries(session, info["last_read"], raw_files)
        return {
            "info": info,
            "map": book.page_map(session, has_shots=info["has_shots"]),
            "entries": entries,
            # 本の中身の「処理中」は、台帳にない撮影も含めて返す項目から数える（本棚の件数は変えない）。
            "counts": {"unread": info["unread"], "missing": info["missing"], "review": info["review"],
                       "processing": sum(1 for entry in entries
                                         if entry["type"] == "page" and entry["processing"])},
        }

    def _progress_book(self, id):
        """進み具合の対象の本。ID の形が不正なら ValueError（400）、本棚にない本は NotFound（404）。"""
        path = self.path(id, must_exist=False)
        if not self.is_book(path):
            raise NotFound("本棚にその本がありません")
        return path, Book(path, self.history(path))

    def _retake_or_fill_active(self, id):
        active = self.active
        return active is not None and active.id == id and getattr(active, "kind", None) in CAPTURE_KINDS

    def _retry_plan(self, id, path, status, pending, pages_by_shot):
        """もう一度処理するときに入れる (理由, 撮影, 仕上げ)。理由が None でなければ押せない。"""
        shots = set(pending["shots"])
        shots.update(status.get("failed_steps", {}))
        # 見た目の補正の記録だけがなくても、そのために再処理しない。
        shots.update(shot for shot, pages in pages_by_shot.items()
                     if any(state == "stale" or (state == "waiting" and key != "refine")
                            for page in pages for key, state in page["stages"].items()))
        # 撮影の画像がないページは process.py に渡しても処理できない。
        shots = sorted(shot for shot in shots if (path / "raw" / f"{shot}.jpg").is_file())
        finalize = pending["finalize"] or bool(status.get("finalize_failed_step"))
        reg = self.registration
        reason = None
        if self.no_process:
            reason = "この起動では裏の処理をしません"
        elif status.get("running"):
            reason = "いま処理している最中です"
        elif self._other_instance_processing(id):
            reason = "別のアプリで裏の処理をしている最中です"
        elif self._retake_or_fill_active(id) or (reg is not None and reg.stage != "done" and reg.book == id):
            reason = "撮り直し・撮り足しの最中は処理できません"
        elif not shots and not finalize:
            reason = "やり直す処理はありません"
        return reason, shots, finalize

    def book_progress(self, id):
        path, book = self._progress_book(id)
        status = self._processing_status(id) or {}
        queued = list(status.get("queued") or [])
        interrupted = [] if self.no_process else self.interrupted_shots(id)
        running = bool(status.get("running"))
        history = read_process_history(path)
        now = None
        if running:
            now = {"kind": status["kind"], "steps": status["steps"], "step": status["step"],
                   "elapsed_s": status["elapsed_s"], "step_elapsed_s": status["step_elapsed_s"],
                   "shots": list(status["batch"]) if status["kind"] == "batch" else []}
            now["eta_s"] = progress_eta(history, now, queued)
        stage_keys = [key for key, _label in PROGRESS_STAGES]
        running_shots = set(now["shots"]) if now else set()
        running_step = now["step"] if now else None
        running_stage = "issues" if running_step == "ledger" else running_step
        failed_steps = status.get("failed_steps", {})

        ledger_pages = book.derived["pages"]
        grouped = _progress_pages(path, ledger_pages)
        pending = read_pending(path)
        reason, remaining, _finalize = self._retry_plan(id, path, status, pending, grouped)
        for shot, pages in grouped.items():
            failed_step = failed_steps.get(shot)
            failed_stage = "issues" if failed_step == "ledger" else failed_step
            for page in pages:
                states = page["stages"]
                if (shot in running_shots and running_stage in states
                        and (running_step == "ledger" or states[running_stage] != "done")):
                    states[running_stage] = "running"
                if failed_stage in states:
                    state = states[failed_stage]
                    if state != "running" and (failed_step == "ledger" or state != "done"):
                        states[failed_stage] = "failed"
        ledger_ids = {row["page"] for row in ledger_pages}
        spreads = [{"shot": shot, "label": _spread_label([page["label"] for page in pages]),
                    "inferred": any(page["inferred"] for page in pages), "pages": pages}
                   for shot, pages in grouped.items()]
        counts = {key: sum(1 for spread in spreads for page in spread["pages"]
                           if page["page"] in ledger_ids and page["stages"][key] == "done") for key in stage_keys}

        finalize_failed = status.get("finalize_failed_step")
        failed = bool(failed_steps or finalize_failed)
        pdf, markdown = path / "pdf" / "book.pdf", path / "md" / "book.md"
        step = status.get("step") if now and now["kind"] == "finalize" else (finalize_failed if finalize_failed else None)
        final = {"state": "none", "step": step if step in ("export", "markdown") else None,
                 "pdf": f"/book/{id}/pdf/book.pdf" if pdf.is_file() else None,
                 "markdown": f"/book/{id}/md/book.md" if markdown.is_file() else None,
                 "at": _iso_ns(mtime(pdf)), "paper": _effective_paper(book.meta.get("paper"))}
        if now and now["kind"] == "finalize":
            final["state"] = "running"
        elif finalize_failed:
            final["state"] = "failed"
        elif pending["finalize"]:
            final["state"] = "pending"
        elif pdf.is_file():
            final["state"] = "done"

        if self.no_process:
            state = "off"
        elif running:
            state = "running"
        elif failed:
            state = "failed"
        elif pending["finalize"]:
            state = "finalize_pending"
        elif queued or interrupted or remaining:
            state = "waiting"
        else:
            state = "done"
        error = None
        if failed and not self.no_process:
            step = status.get("failed_step")
            error = {"step": step, "message": status.get("failed_message") or f"{step} で止まりました",
                     "shots": sorted(failed_steps), "steps": failed_steps}
        return {"book": id, "title": book.title, "no_process": self.no_process, "state": state, "now": now,
                "queued": queued, "interrupted": interrupted, "error": error, "finalize": final,
                "stages": [{"key": key, "label": label} for key, label in PROGRESS_STAGES],
                "counts": counts, "total_pages": len(ledger_pages), "spreads": spreads, "history": history,
                "can_retry": reason is None, "retry_reason": reason}

    def progress_retry(self, data):
        id = data.get("book")
        with self.mutations:
            path = self.path(id, must_exist=False)
            if not self.is_book(path):
                raise NotFound("本棚にその本がありません")
            if self.finished.is_set():
                raise Conflict("画面を終了しています")
            # 読書・撮影や登録で自分が持っている scan.lock は取り直さない。
            held = (self.active is not None and self.active.id == id) or (
                self.registration is not None and self.registration.stage != "done" and self.registration.book == id)
            try:
                guard = None if held else self._lock_existing_book(path)
            except RuntimeError as exc:
                raise Conflict(str(exc)) from None
            try:
                path, book = self._progress_book(id)
                processor = self.processor(id)
                # 処理状態の確認から予約まで、ワーカーに待ち行列を取り出させない。
                with processor.changed:
                    status = {} if self.no_process else processor.status()
                    pending = read_pending(path)
                    pages = _progress_pages(path, book.derived["pages"])
                    reason, shots, finalize = self._retry_plan(id, path, status, pending, pages)
                    if reason is not None:
                        raise Conflict(reason)
                    try:
                        processor.ensure_mark()
                        if shots:
                            processor.enqueue(shots)
                        if finalize:
                            processor.finalize()
                    except OSError as exc:
                        raise Conflict(f"処理を予約できませんでした（{cli.safe_message(exc)}）") from None
                    finally:
                        processor._sync_mark()
            finally:
                if guard is not None:
                    guard.__exit__(None, None, None)
        return {"book": id, "shots": shots, "finalize": finalize}

    def book_update(self, data):
        id = data.get("book")
        changes = {}
        if "title" in data:
            changes["title"] = self._clean_title(data["title"])
        for key, label in (("author", "著者"), ("publisher", "出版社")):
            if key in data:
                changes[key] = self._clean_field(data[key], label)
        if "total_pages" in data:
            changes["total_pages"] = self._clean_total(data["total_pages"])
        if "paper" in data:
            paper = data["paper"]
            if paper not in PAPER_NAMES:
                raise ValueError(f"PDF の用紙は {', '.join(PAPER_NAMES)} のいずれかを指定してください")
            changes["paper"] = paper
        with self.mutations:
            path = self.path(id)
            meta = read_json(path / "book.json", {})
            finalize_requested = (not self.no_process and "paper" in changes
                                  and changes["paper"] != _effective_paper(meta.get("paper"))
                                  and self._shot_count(path) > 0)
            uncertain = meta.get("uncertain")
            uncertain = ([name for name in uncertain if isinstance(name, str) and name not in changes]
                         if isinstance(uncertain, list) else [])
            meta = {**meta, **changes, "uncertain": uncertain}
            if not finalize_requested:
                write_json(path / "book.json", meta)
            else:
                # 別のアプリが同じ本を仕上げている最中に、別の用紙で仕上げを並行させない。
                if self._other_instance_processing(id):
                    raise Conflict("別のアプリで裏の処理をしている本は、PDF の用紙を変えられません")
                # 仕上げを始める間だけ scan.lock を取り、削除・改名と排他にする（取れなければ使用中）。
                # 読書中・登録中の本は自分が lock を持っているので取らない。
                held = (self.active is not None and self.active.id == id) or (
                    self.registration is not None and self.registration.stage != "done"
                    and self.registration.book == id)
                try:
                    guard = None if held else self._lock_existing_book(path)
                except RuntimeError as exc:
                    raise ValueError(str(exc)) from None
                processor = self.processor(id)
                try:
                    try:
                        with processor.changed:
                            processor.ensure_mark()
                    except OSError as exc:
                        raise ValueError(
                            f"処理中の印を書けなかったので、用紙を変えられませんでした（{cli.safe_message(exc)}）") from None
                    write_json(path / "book.json", meta)
                    processor.finalize()
                finally:
                    # 仕事が無いまま印だけ残らないようにする。
                    with processor.changed:
                        processor._sync_mark()
                    if guard is not None:
                        guard.__exit__(None, None, None)
        return {"book": id, "uncertain": uncertain, "finalize_requested": finalize_requested, **changes}

    def book_rename(self, data):
        id, new = data.get("book"), data.get("new_id")
        with self.mutations:
            path = self.path(id)
            target = self.path(new, must_exist=False)

            def check(own_lock=False):
                reason = self._busy_reason(id, own_lock=own_lock)
                if reason is not None:
                    raise ValueError(reason)
                if self._shot_count(path):
                    raise ValueError("撮影画像のある本の ID は変えられません")
                if target.exists():
                    raise ValueError("その ID は既に使われています")

            check()
            # 別のインスタンスが撮影を始められないよう、scan.lock を取ってから確かめ直して改名する。
            # capture.book_lock は返すとき元のパスの lock を消す。改名のあとに別の誰かが作った lock を消さないよう、自前で作る。
            lock = _take_book_lock(path)
            try:
                check(own_lock=True)
                path.rename(target)
            except BaseException:
                with suppress(OSError):
                    lock.unlink(missing_ok=True)
                raise
            # 移した先の lock だけを消す（元のパスには触らない）。
            with suppress(OSError):
                (target / "scan.lock").unlink(missing_ok=True)
            self._forget_book(id, new)
        return {"id": new}

    def _forget_book(self, id, new=None):
        """本の ID が消えた（または変わった）ので、覚えている参照を片付ける。"""
        with self.processors_lock:
            processor = self.processors.pop(id, None)
        if processor is not None:
            processor.close(5)
        session = self.current_sessions.pop(id, None)
        if self.last_book == id:
            self.last_book = new
        if self.preferred == id:
            self.preferred = new
        if new is not None and session is not None:
            self.current_sessions[new] = session
        # 読書の要約の行（呼び出し側は self.mutations を持っている）。改名なら新しい ID に、削除なら外す。
        if new is not None:
            for row in self.sessions:
                if row["book"] == id:
                    row["book"] = new
        with self.raw_cache_lock:
            for key in [key for key in self.raw_cache if id in key]:
                del self.raw_cache[key]
        # 登録の完了画面が持つ本の ID も合わせる（呼び出し側は self.mutations を持っている）。
        reg = self.registration
        if reg is not None and reg.stage == "done" and (reg.book == id or (reg.result or {}).get("id") == id):
            if new is None:
                # 削除された本を指したまま残すと、再読み込みで存在しない本を読み続けて止まる。
                self.registration = None
            else:
                with reg.lock:
                    if reg.book == id:
                        reg.book = new
                    if (reg.result or {}).get("id") == id:
                        reg.result = {**reg.result, "id": new}

    def book_delete(self, data):
        id, mode = data.get("book"), data.get("mode")
        if mode not in ("trash", "permanent"):
            raise ValueError("mode は trash か permanent にしてください")
        with self.mutations:
            path = self.path(id)
            reason = self._busy_reason(id)
            if reason is not None:
                raise ValueError(reason)
            if mode == "permanent":
                confirm = data.get("confirm_title")
                if not isinstance(confirm, str) or confirm.strip() != self.book(id).title:
                    raise ValueError("書名が一致しないので、完全には削除しません")
            # 念のため、まだ書いていないページ番号の読み取りの結果を捨てる（鍵の順序は mutations → retake_lock）。
            with self.retake_lock:
                for key in [key for key in self.retake_generation if key[0] == id]:
                    self.retake_generation[key] += 1
            lock = _take_book_lock(path)
            moved = False
            undo = None
            try:
                # lock を取ったあとに、処理中でないかを確かめ直す（別のインスタンスの仕上げの開始との競合）。
                reason = self._busy_reason(id, own_lock=True)
                if reason is not None:
                    raise ValueError(reason)
                if mode == "trash":
                    trash = self.root / TRASH_DIR
                    trash.mkdir(exist_ok=True)
                    destination = trash / f"{id}-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
                    # 別のインスタンスが送ってしまわないよう、移す前に持ち主の印を隣に置く。書けなければ本は動かさない。
                    owner = _trash_owner_path(destination)
                    # 書き終えてから公開する（書き込み途中の空の印を、別のインスタンスが孤児として消さないように）。
                    owner_tmp = owner.with_name(f".{owner.name}-{os.getpid()}.tmp")
                    try:
                        owner_tmp.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
                        os.replace(owner_tmp, owner)
                    except OSError as exc:
                        with suppress(OSError):
                            owner_tmp.unlink(missing_ok=True)
                        with suppress(OSError):
                            owner.unlink(missing_ok=True)
                        raise ValueError(f"ごみ箱の印を書けなかったので、削除を中止しました（{cli.safe_message(exc)}）") from None
                    try:
                        path.rename(destination)
                    except BaseException:
                        with suppress(OSError):
                            owner.unlink(missing_ok=True)
                        raise
                    moved = True
                    # 移した先に撮影のロックを持ち越さない（元に戻したとき使用中に見えないように）。消せなくても続ける。
                    with suppress(OSError):
                        (destination / "scan.lock").unlink(missing_ok=True)
                    undo = secrets.token_urlsafe(8)
                    self.trashed[undo] = (id, destination)
                else:
                    shutil.rmtree(path)
                    moved = True
            except BaseException:
                # 移せなかったときだけ、元のパスの自分の lock を消す。移したあとの元のパスには触らない。
                if not moved:
                    with suppress(OSError):
                        lock.unlink(missing_ok=True)
                raise
            self._forget_book(id)
            removed = [row for row in self.sessions if row["book"] == id]
            self.sessions[:] = [row for row in self.sessions if row["book"] != id]
            if undo is not None and removed:
                self.trashed_sessions[undo] = removed
        return {"book": id, "mode": mode, "undo": undo}

    def book_restore(self, data):
        token = data.get("undo")
        with self.mutations:
            entry = self.trashed.get(token) if isinstance(token, str) else None
            if entry is None or not entry[1].is_dir():
                raise ValueError("元に戻せる本がありません")
            id, source = entry
            target = self.path(id, must_exist=False)
            if target.exists():
                raise ValueError("同じ ID の本が既にあるので、元に戻せません")
            # 消せなかった古い scan.lock が残っていれば、公開の前に消す（公開後に消すと、別のインスタンスが
            # 取った新しい lock を消しうる）。消せなければ、トークンを残して中止する。
            try:
                (source / "scan.lock").unlink(missing_ok=True)
            except OSError as exc:
                raise ValueError(f"元に戻す準備ができませんでした。もう一度お試しください（{cli.safe_message(exc)}）") from None
            source.rename(target)
            with suppress(OSError):
                _trash_owner_path(source).unlink(missing_ok=True)
            del self.trashed[token]
            self.sessions.extend(self.trashed_sessions.pop(token, []))
        return {"id": id}

    def _empty_trash(self):
        """.trash に移した本を OS のごみ箱に送る。送れなければ .trash に残し、警告に出す。"""
        trash = self.root / TRASH_DIR
        if not trash.is_dir():
            return
        failed = 0
        entries = sorted(trash.iterdir())
        for entry in entries:
            if not entry.is_dir():
                tmp = re.fullmatch(r"\..+\.owner-(\d+)\.tmp", entry.name)
                if tmp:
                    # 印の書き込み途中の一時ファイル。書いたインスタンスが生きていれば残す。
                    if not _pid_alive(int(tmp.group(1))):
                        with suppress(OSError):
                            entry.unlink()
                    continue
                if entry.suffix == ".owner" and not entry.with_suffix("").is_dir():
                    # フォルダのない印。持ち主が生きていれば、移す前かもしれないので残す。
                    try:
                        pid = json.loads(entry.read_text(encoding="utf-8")).get("pid")
                    except (OSError, ValueError, AttributeError):
                        pid = None
                    if type(pid) is int and _pid_alive(pid):
                        continue
                    with suppress(OSError):
                        entry.unlink()  # 孤児
                continue
            owner = _trash_owner(entry)
            if owner is not None and owner != os.getpid() and _pid_alive(owner):
                continue  # 別のインスタンスが移したばかりの本は、そちらの「元に戻す」のために残す
            try:
                _send_to_trash(entry)
            except Exception:
                failed += 1
            else:
                with suppress(OSError):
                    _trash_owner_path(entry).unlink(missing_ok=True)
        self.trashed = {token: row for token, row in self.trashed.items() if row[1].exists()}
        self.trashed_sessions = {token: rows for token, rows in self.trashed_sessions.items() if token in self.trashed}
        if failed:
            self.warnings.append(f"削除した本 {failed} 冊を OS のごみ箱に送れませんでした。"
                                 f"本棚の {TRASH_DIR} フォルダに残っています")
        else:
            with suppress(OSError):
                trash.rmdir()

    def review(self, id):
        data = self.book(id).review_data()
        # 撮り直しなどで裏の処理に入っている見開きは、まだ処理中として見せる。
        waiting = self.in_flight(id)
        retaken = self._retaken_at(self.root / id)
        issued = read_issued(self.root / id)
        for page in data["pages"]:
            page["processing"] = page["processing"] or page["shot"] in waiting
            page["can_decide"] = self._decidable(self.root / id, page["page"], waiting, retaken, issued)
        return data

    @staticmethod
    def _retaken_at(path):
        """撮り直した撮影の、最後に撮り直した時刻（秒）。"""
        found = {}
        for shot, entry in ledger.load(path)["shots"].items():
            retakes = entry.get("retakes")
            at = session_time(retakes[-1].get("at")) if retakes and isinstance(retakes[-1], dict) else None
            if at is not None:
                found[shot] = at
        return found

    @staticmethod
    def _decidable(path, page, waiting, retaken, issued=None):
        """撮り直したページは、新しい成果物（pages の画像と html が撮り直しより新しい）ができ、
        確認一覧までの処理が撮り直しのあとに成功するまで判定できない。"""
        shot = page[:4]
        if shot in waiting:
            return False
        at = retaken.get(shot)
        if at is None:
            return True
        done = (issued or {}).get(shot)
        if done is None or done < at:
            return False
        times = [mtime(path / "pages" / f"{page}.png"), mtime(path / "html" / f"{page}.html")]
        return None not in times and min(times) / 1e9 >= at

    def review_decide(self, data):
        page, decision = data.get("page"), data.get("decision")
        if not isinstance(page, str) or not REVIEW_PAGE_RE.fullmatch(page):
            raise ValueError("ページ ID は 4 桁の数字に L か R を付けた形で指定してください")
        if decision not in DECISIONS:
            raise ValueError("判定は ok、later、retake のどれかにしてください")
        path = self.path(data.get("book"))
        # 裏の処理の状態は、鍵の外で読む（鍵の順序を増やさない）。
        waiting = self.in_flight(path.name)
        # 判定の可否の確認と保存は、撮り直しの差し替え（_finish_retake）と同じ retake_lock で守る。
        # 鍵の順序は retake_lock → decisions_lock にそろえる。読書の停止（mutations）は待たせない。
        with self.retake_lock, self.decisions_lock:
            decidable = self._decidable(path, page, waiting, self._retaken_at(path),
                                        read_issued(path))
            row = Book(path, []).issue_pages.get(page)
            if row is None:
                raise ValueError("そのページは確認の一覧にありません")
            items = row.get("items")
            items = items if isinstance(items, list) else []
            sig = data.get("items_sig")
            if sig is not None and sig != items_signature(items):
                raise Conflict("確認の内容が変わりました。再読み込みします")
            if not decidable:
                raise Conflict("撮り直したページは、新しい画像の処理が終わってから判定できます")
            file = path / "review" / "decisions.json"
            pages = read_json(file, {}).get("pages")
            pages = dict(pages) if isinstance(pages, dict) else {}
            pages[page] = {"decision": decision, "at": timestamp(),
                           "items_sig": items_signature(items)}
            file.parent.mkdir(exist_ok=True)
            write_json(file, {"version": 1, "pages": pages})
        return {"page": page, "decision": decision}

    def review_exclude(self, data):
        id, shot = data.get("book"), data.get("shot")
        if not isinstance(shot, str) or not SHOT_ID_RE.fullmatch(shot):
            raise ValueError("撮影番号は 4 桁の数字で指定してください")
        with self.mutations:
            if self.finished.is_set():
                raise Conflict("画面を終了しています")
            path = self.path(id)
            reason = self._busy_reason(id)
            if reason is not None:
                raise Conflict(f"撮影を除けません。{reason}")
            try:
                guard = self._lock_existing_book(path)
            except RuntimeError as exc:
                raise Conflict(str(exc)) from None
            try:
                reason = self._busy_reason(id, own_lock=True)
                if reason is not None:
                    raise Conflict(f"撮影を除けません。{reason}")
                with self.retake_lock, self.decisions_lock:
                    result = self._archive_shot(path, shot)
                if not self.no_process:
                    self.processor(id).finalize()
            finally:
                guard.__exit__(None, None, None)
        return result

    def _archive_shot(self, path, shot):
        """呼び出し側が scan.lock、retake_lock、decisions_lock を持つ。台帳の更新を最後に行う。"""
        before = ledger.load(path)
        raw = path / "raw" / f"{shot}.jpg"
        if shot not in before["shots"] and not raw.is_file():
            raise ValueError("その撮影は本にありません")
        sources = [raw] if raw.is_file() else []
        page_ids = set()
        for folder in (*PURGE_DIRS, "md/figures"):
            for file in sorted((path / folder).glob(f"{shot}*")):
                if file.is_file():
                    sources.append(file)
                    page_ids.add(PAGE_ID.match(file.name)[0])
        if not has_book_pages(path, other_than=shot):
            # 最後の撮影を除くと書き出せるページがなくなる。前の本全体の出力も退避する。
            sources.extend(file for name in ("pdf/book.pdf", "pdf/book.pages.json", "md/book.md")
                           if (file := path / name).is_file())

        review = path / "review"
        issues = read_json(review / "issues.json", {})
        reports = issues.get("pages")
        reports = reports if isinstance(reports, list) else []
        checked = issues.get("pages_checked")
        checked = checked if isinstance(checked, list) else []
        decisions = read_json(review / "decisions.json", {})
        decided = decisions.get("pages")
        decided = decided if isinstance(decided, dict) else {}
        report_ids = [row.get("page") for row in reports if isinstance(row, dict)]
        page_ids.update(page for page in (*report_ids, *checked, *decided)
                        if isinstance(page, str) and PAGE_ID.fullmatch(page))
        labels = {row["page"]: row["label"] for row in before["derived"]["pages"] if row["shot"] == shot}
        pages = shot_pages(shot, labels, page_ids)
        removed = {row["page"] for row in pages}
        crops_path = path / "pages" / "pages.json"
        crops = read_json(crops_path, {})
        pending_path = path / "logs" / PENDING_FILE
        pending = read_json(pending_path, {})
        issued_path = path / "logs" / ISSUED_FILE
        issued = read_json(issued_path, {})
        archive = path / EXCLUDED_DIR / shot
        archive.parent.mkdir(exist_ok=True)
        at = timestamp()
        try:
            archive.mkdir()
        except FileExistsError:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            archive = Path(tempfile.mkdtemp(prefix=f"{shot}-{stamp}-", dir=archive.parent))

        moved, rewritten = [], []
        directories = {archive}

        def rewrite(file, original, updated):
            if updated != original:
                write_json(file, updated)
                rewritten.append((file, original))

        try:
            for source in sources:
                target = archive / source.relative_to(path)
                directories.update(parent for parent in target.parents if parent.is_relative_to(archive))
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
                moved.append((source, target))
            if shot in crops:
                folder = archive / "pages"
                directories.add(folder)
                folder.mkdir(exist_ok=True)
                write_json(folder / "pages.json", {shot: crops[shot]})
                rewrite(crops_path, crops, {key: value for key, value in crops.items() if key != shot})
            removed_decisions = {page: row for page, row in decided.items() if page in removed}
            if removed_decisions:
                folder = archive / "review"
                directories.add(folder)
                folder.mkdir(exist_ok=True)
                write_json(folder / "decisions.json", {"pages": removed_decisions})
                kept = {page: row for page, row in decided.items() if page not in removed}
                rewrite(review / "decisions.json", decisions, {**decisions, "pages": kept})
            kept_reports = [row for row in reports
                            if not (isinstance(row, dict) and isinstance(row.get("page"), str)
                                    and row["page"] in removed)]
            kept_checked = [page for page in checked if not (isinstance(page, str) and page in removed)]
            if kept_reports != reports or kept_checked != checked:
                updated = dict(issues)
                if kept_reports != reports:
                    updated["pages"] = kept_reports
                if kept_checked != checked:
                    updated["pages_checked"] = kept_checked
                rewrite(review / "issues.json", issues, updated)
            if isinstance(pending.get("shots"), list) and shot in pending["shots"]:
                rewrite(pending_path, pending, {**pending, "shots": [key for key in pending["shots"] if key != shot]})
            if isinstance(issued.get("shots"), dict) and shot in issued["shots"]:
                rewrite(issued_path, issued, {**issued, "shots": {key: value for key, value in issued["shots"].items()
                                                                  if key != shot}})
            write_json(archive / "excluded.json", {"at": at, "shot": shot, "pages": pages})
            ledger.remove_shot(path, shot)
        except Exception:
            restored = True
            for file, original in reversed(rewritten):
                try:
                    write_json(file, original)
                except OSError:
                    restored = False
                    self.warnings.append(f"撮影 {shot} の除外前の {file.name} を戻せませんでした")
            for source, target in reversed(moved):
                try:
                    target.rename(source)
                except OSError:
                    restored = False
                    self.warnings.append(f"撮影 {shot} の {source.name} を戻せませんでした。{EXCLUDED_DIR}/ を確認してください")
            if restored:
                with suppress(OSError):
                    (archive / "excluded.json").unlink(missing_ok=True)
                    (archive / "pages" / "pages.json").unlink(missing_ok=True)
                    (archive / "review" / "decisions.json").unlink(missing_ok=True)
                for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
                    with suppress(OSError):
                        directory.rmdir()
            raise
        return {"shot": shot, "pages": pages, "archive": archive.relative_to(path).as_posix()}

    def _book_path(self, id, kind, name):
        """本のフォルダの中の読み取り専用のファイルの実体。なければ None。"""
        try:
            book = self.path(id)
        except ValueError:
            return None
        if not BOOK_FILE_NAMES[kind].fullmatch(name):
            return None
        try:
            root = book.resolve(strict=True)
            file = (root / kind / name).resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if not file.is_relative_to(root) or not file.is_file():
            return None
        return file

    def book_file(self, id, kind, name):
        """本のフォルダの中の読み取り専用のファイル。なければ None。"""
        file = self._book_path(id, kind, name)
        if file is None:
            return None
        try:
            return file.read_bytes(), BOOK_FILE_TYPES[Path(name).suffix.lower()]
        except OSError:
            return None

    def raw_thumbnail(self, id, name):
        """撮影画像の縮小（幅 480px の JPEG）。ファイルが変わったら作り直す。"""
        file = self._book_path(id, "raw", name)
        if file is None:
            return None
        try:
            stat = file.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            key = (id, name)
            with self.raw_cache_lock:
                cached = self.raw_cache.get(key)
            if cached is not None and cached[0] == signature:
                return cached[1]
            data = np.fromfile(file, dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_REDUCED_COLOR_4) if data.size else None
            if image is not None and image.shape[1] < RAW_THUMB_WIDTH:
                image = cv2.imdecode(data, cv2.IMREAD_COLOR)
            if image is None:
                return None
            height, width = image.shape[:2]
            small = cv2.resize(image, (RAW_THUMB_WIDTH, max(1, round(RAW_THUMB_WIDTH * height / width))),
                               interpolation=cv2.INTER_AREA)
            body = scan.jpeg_bytes(small, 80)
        except (OSError, cv2.error):
            return None
        with self.raw_cache_lock:
            self.raw_cache.pop(key, None)
            self.raw_cache[key] = (signature, body)
            while len(self.raw_cache) > RAW_THUMB_CACHE_SIZE:
                del self.raw_cache[next(iter(self.raw_cache))]
        return body

    def close_data(self, id, session=None):
        book = self.book(id)
        if session is None:
            session = self.current_sessions.get(id)
            if session is None and book.reading:
                session = book.reading[-1]["session"]
        entry = next((row for row in book.reading if row["session"] == session), None)
        if entry is None:
            raise ValueError("その読書の記録がありません")
        return {**book.close_data(entry), "processing": self.processing(id)}

    def close_done(self, id, session):
        if not isinstance(session, str) or not session:
            raise ValueError("読書の回を指定してください")
        with self.mutations:
            path = self.path(id)
            history, entry = self._history_entry(path, session)
            if self.active and self.active.id == id and self.active.scanner.session == session:
                raise ValueError("読書を停止してから本を閉じてください")
            # 仕上げを始める間だけ scan.lock を取り、削除・改名と排他にする（取れなければ使用中）。
            # 読書中・登録中の本は自分が lock を持っているので取らない。
            held = (self.active is not None and self.active.id == id) or \
                (self.registration is not None and self.registration.stage != "done" and self.registration.book == id)
            try:
                guard = None if held else self._lock_existing_book(path)
            except RuntimeError as exc:
                raise ValueError(str(exc)) from None
            processor = self.processor(id)
            try:
                try:
                    with processor.changed:
                        processor.ensure_mark()
                except OSError as exc:
                    raise ValueError(
                        f"処理中の印を書けなかったので、本を閉じられませんでした（{cli.safe_message(exc)}）") from None
                entry["closed"] = True
                write_json(path / "reading.json", {"sessions": history})
                for row in self.sessions:
                    if (row["book"], row["session"]) == (id, session):
                        row["closed"] = True
                # finalize は処理中の印（processing-<pid>.lock）を同期的に書いてから戻る。
                processor.finalize()
            finally:
                # 仕事が無いまま印だけ残らないようにする（閉じている、または途中で失敗した場合）。
                with processor.changed:
                    processor._sync_mark()
                if guard is not None:
                    guard.__exit__(None, None, None)
        return {"closed": True}

    def stop(self, reason="button", *, allow_idle=False, timeout=None, expected=None):
        """読書を止める。expected を渡すと、ロックを取ったあとも今の撮影がそれと同じときだけ止める。"""
        if timeout is None:
            with self.mutations:
                if expected is not None and self.active is not expected:
                    return None
                return self._stop_locked(reason, allow_idle, None)
        started = time.perf_counter()
        if not self.mutations.acquire(timeout=timeout):
            if _SAVE_UNFINISHED not in self.warnings:
                self.warnings.append(_SAVE_UNFINISHED)
            raise RuntimeError(_SAVE_UNFINISHED)
        try:
            if expected is not None and self.active is not expected:
                return None
            return self._stop_locked(reason, allow_idle, max(0.0, timeout - (time.perf_counter() - started)))
        finally:
            self.mutations.release()

    def _stop_locked(self, reason, allow_idle, timeout):
        reading = self.active
        if reading is None:
            if allow_idle:
                return None
            raise ValueError("読書中の本がありません")
        if reading.kind == "register":
            if allow_idle:
                self._register_halt(reading)
                return None
            raise ValueError("本の登録の途中です。登録を取り消してください")
        scanner = reading.scanner
        path = scanner.book_dir
        self.stopping = True
        try:
            elapsed_reading = time.perf_counter() - reading.reading_started
            scanner.stop(reason)
            if not scanner.done.wait(timeout):
                self.warnings.append(_SAVE_UNFINISHED)
                raise RuntimeError(_SAVE_UNFINISHED)
            if reading.thread is not None:
                reading.thread.join()
            renamed = None
            if reading.kind == "retake":
                renamed = self._finish_retake(reading)
                if renamed:
                    self.processor(reading.id).finalize()
            elif reading.kind == "fill":
                self._fill_new(reading)
                self._retry_unplaced(reading)
                with reading.result_lock:
                    reading.result["done"] = True
                    fetched = bool(reading.result["shots"])
                if fetched:
                    # 閉じたあとの本でも、撮り足しを PDF と Markdown に反映する（止めるとき 1 回だけ）。
                    self.processor(reading.id).finalize()
            else:
                self.feed(reading)
            if reading.kind in CAPTURE_KINDS:
                # あとの記録で失敗しても、差し替えの結果は返せるようにしておく。
                self.last_capture = reading.final = {**reading.snapshot(), "book": reading.id}
            ended_at = timestamp()
            scanner._close_pagenum()
            summary = scanner.summary()
            if renamed:
                summary = renamed_summary(summary, renamed)
            if self.no_process:
                summary = {**summary, "warnings": [NO_SEND_WARNING if w == SCANNER_UNAVAILABLE_WARNING else w
                                                   for w in summary["warnings"]]}
            self.warnings.extend(summary["warnings"])
            log = {
                "step": "scan", "ok": scanner.error is None, "failed": [],
                "elapsed_s": round(time.perf_counter() - reading.started, 3), **summary,
            }
            if scanner.error is not None:
                error = f"撮影を完了できませんでした（{cli.safe_message(scanner.error)}）"
                log["error"] = self.error = error
                log["failed"] = [cli.failure(f"{n:04d}", error) for n in sorted(scanner.pending)]
            try:
                with (path / "scan_log.jsonl").open("a", encoding="utf-8", newline="\n") as file:
                    file.write(scan.json_text(log) + "\n")
            except OSError as exc:
                self.warnings.append(f"scan_log.jsonl に書けませんでした（{cli.safe_message(exc)}）")
            history, entry = self._history_entry(path, scanner.session)
            if reading.kind not in CAPTURE_KINDS:
                entry["reading_s"] = (reading_seconds(entry) or 0) + elapsed_reading
            entry["ended_at"] = ended_at
            write_json(path / "reading.json", {"sessions": history})
            book = Book(path, history)
            data = book.close_data(entry)
            row = {key: data[key] for key in ("book", "session", "pages", "first_label", "last_label",
                                             "skipped", "closed", "processing_left")}
            row.update(shots=summary["count"],
                       attention_counts=summary.get("attention_counts", {}),
                       improvements=len(summary.get("improved", [])),
                       missing=[gap["label"] for gap in book.derived["missing"]])
            self.sessions.append(row)
            return data
        finally:
            thread = reading.thread
            if scanner.done.is_set() and thread is not None and not thread.is_alive():
                self.active = None
                self.stopping = False
                reading.lock.__exit__(None, None, None)

    def quit(self, reason):
        if not self.finished.is_set():
            self.stopped_by = reason
            self.finished.set()

    def shutdown(self):
        # 開きかけのセッションは quit を見てロックを解放する。保存が戻らなければロックは残す。
        capturing = self.active is not None and self.active.kind in CAPTURE_KINDS
        try:
            if self.registration is not None:
                self.register_cancel(quiet=True, timeout=SHUTDOWN_STOP_TIMEOUT)
        except Exception as exc:
            self.warnings.append(f"本の登録を取り消せませんでした（{cli.safe_message(exc)}）")
        try:
            self.stop(self.stopped_by, allow_idle=True, timeout=SHUTDOWN_STOP_TIMEOUT)
        except RuntimeError as exc:
            if str(exc) != _SAVE_UNFINISHED:
                raise
            if capturing:
                self.warnings.append("撮り直し・撮り足しの途中で終了しました。新しく撮った画像は raw に残り、"
                                     "元の撮影は変わっていません（次に開いたとき単独の撮影として処理されます）")
        finally:
            try:
                self._wait_pagenum()
                self.close_processors()
            finally:
                self.camera.close()
                self._empty_trash()

    def _wait_pagenum(self, timeout=None):
        """撮り直した見開きのページ番号の読み取り（llm の CLI の子プロセス）を、期限つきで待つ。"""
        threads, self.pagenum_threads = self.pagenum_threads, []
        if not threads:
            return
        timeout = PAGENUM_JOIN_TIMEOUT if timeout is None else timeout
        deadline = time.perf_counter() + timeout
        alive = []
        for thread in threads:
            thread.join(max(0.0, deadline - time.perf_counter()))
            if thread.is_alive():
                alive.append(thread)
        if alive:
            self.pagenum_threads = alive
            self.warnings.append("撮り直した見開きのページ番号の読み取りが終わっていません。"
                                 "処理のあとで確かめられます（process.py の後処理で台帳を確かめ直します）")

    def close_processors(self, timeout=60):
        with self.processors_lock:
            processors = list(self.processors.items())
        left = 0
        for id, processor in processors:
            result = processor.close(timeout)
            left += result["shots"]
            if result["finalize"] or processor.left_shots:
                processor.update_pending(add=processor.left_shots, finalize=True if result["finalize"] else None)
            if result["finalize"]:
                title = read_json(self.root / id / "book.json", {}).get("title")
                title = title if isinstance(title, str) and title else id
                self.warnings.append(
                    f"{title} の PDF と Markdown の仕上げが終わらないまま終了しました。"
                    "次にこの本を開いたとき作り直します（process.py でも作れます）")
        if left:
            self.warnings.append(f"裏の処理が {left} 枚分残りました。次に開いたときか process.py で処理できます")
        return left

    def processing_summary(self):
        with self.processors_lock:
            ids = list(self.processors)
        return {id: {**(self.processing(id) or {}), "finalize_pending": self.finalize_pending(id)} for id in ids}


def make_server(app: App, port: int) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe()
    assets = {
        "/": ("text/html", (UI_DIR / "index.html").read_text(encoding="utf-8")
              .replace("__SCAN_TOKEN__", token).encode("utf-8")),
        "/app.js": ("text/javascript", (UI_DIR / "app.js").read_bytes()),
        "/app.css": ("text/css", (UI_DIR / "app.css").read_bytes()),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def setup(self):
            self.request.settimeout(15)
            super().setup()

        def parse_request(self):
            if not super().parse_request():
                return False
            hosts = self.headers.get_all("Host", [])
            port = self.server.server_port
            if len(hosts) != 1 or hosts[0] not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                self.send_error(403)
                return False
            return True

        def send_error(self, code, message=None, explain=None):
            messages = {400: "リクエストを解釈できません", 403: "アクセスできません",
                        404: "指定の場所がありません", 415: "本文は application/json にしてください",
                        503: "カメラの映像を準備しています"}
            self._json(code, {"error": messages.get(code, "このリクエストには対応していません")})

        def _send(self, code, content_type, body, headers=None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if headers is not None:
                for key, value in headers.items():
                    self.send_header(key, value)
            elif content_type.startswith("text/html"):
                self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code, body):
            self._send(code, "application/json; charset=utf-8", scan.json_text(body).encode("utf-8"))

        def _error(self, exc):
            self._json(409 if isinstance(exc, Conflict) else 404 if isinstance(exc, NotFound) else 400,
                       {"error": cli.japanese_reason("操作に失敗しました", cli.safe_message(exc))})

        def do_GET(self):
            try:
                self._get()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                self._error(exc)

        def _get(self):
            url = urlsplit(self.path)
            path = url.path
            query = parse_qs(url.query, keep_blank_values=True)
            book = query.get("book", [None])[0]
            if path in assets:
                kind, content = assets[path]
                self._send(200, f"{kind}; charset=utf-8", content)
            elif path in {"/api/status", "/api/reading"}:
                data = app.reading_status()
                if path == "/api/reading":
                    data.pop("scanner")
                self._json(200, data)
            elif path == "/api/shelf":
                self._json(200, app.shelf())
            elif path == "/api/reading/strip":
                self._json(200, app.reading_strip())
            elif path == "/api/book":
                item = app.book(book)
                self._json(200, {**item.page_map(app.current_sessions.get(book)),
                                 "processing": app.processing(book)})
            elif path == "/api/book/info":
                self._json(200, app.book_info(book))
            elif path == "/api/book/pages":
                self._json(200, app.book_pages(book))
            elif path == "/api/book/progress":
                self._json(200, app.book_progress(book))
            elif path == "/api/register":
                self._json(200, app.register_status())
            elif path in {"/api/register/image", "/api/cover"}:
                side = query.get("side", [None])[0]
                text = query.get("size", [None])[0]
                try:
                    size = None if text is None else int(text)
                    if size is not None and not 16 <= size <= COVER_MAX_WIDTH:
                        raise ValueError
                except ValueError:
                    raise ValueError(f"size は 16 以上 {COVER_MAX_WIDTH} 以下の整数にしてください") from None
                image = (app.register_image(side, size) if path == "/api/register/image"
                         else app.cover_image(book, side, size))
                if image is None:
                    self.send_error(404)
                else:
                    self._send(200, "image/jpeg", image, {"X-Content-Type-Options": "nosniff"})
            elif path == "/api/close":
                self._json(200, app.close_data(book, query.get("session", [None])[0]))
            elif path == "/api/review":
                self._json(200, app.review(book))
            elif BOOK_FILE_ROUTE.fullmatch(path):
                id, kind, name = (unquote(part) for part in BOOK_FILE_ROUTE.fullmatch(path).groups())
                if kind == "raw":
                    thumbnail = app.raw_thumbnail(id, name)
                    if thumbnail is None:
                        self.send_error(404)
                    else:
                        self._send(200, "image/jpeg", thumbnail, {"X-Content-Type-Options": "nosniff"})
                    return
                found = app.book_file(id, kind, name)
                if found is None:
                    self.send_error(404)
                    return
                body, content_type = found
                headers = {"X-Content-Type-Options": "nosniff"}
                if kind == "katex/fonts":
                    headers["Access-Control-Allow-Origin"] = "*"
                if content_type.startswith("text/html"):
                    headers["Content-Security-Policy"] = BOOK_HTML_CSP
                elif content_type == "image/svg+xml":
                    headers["Content-Security-Policy"] = SVG_CSP
                self._send(200, content_type, body, headers)
            elif path == "/preview.jpg":
                active = app.active
                frame = active.scanner.preview if active else None
                if frame is None:
                    self.send_error(503)
                else:
                    self._send(200, "image/jpeg", scan.jpeg_bytes(frame, 70))
            elif path.startswith("/thumb/"):
                name = path.removeprefix("/thumb/")
                active = app.active
                thumbnail = active.scanner.thumbs.get(name) if active and scan.SHOT_NAME.fullmatch(name) else None
                if thumbnail is None:
                    self.send_error(404)
                else:
                    self._send(200, "image/jpeg", thumbnail)
            else:
                self.send_error(404)

        def _body(self):
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or self.headers.get("Transfer-Encoding") is not None:
                raise ValueError("本文の長さを指定してください")
            try:
                size = int(lengths[0])
                if not 0 < size <= MAX_JSON_BYTES:
                    raise ValueError
            except ValueError:
                raise ValueError("本文は 64 KB 以内の JSON にしてください") from None
            try:
                data = json.loads(self.rfile.read(size).decode("utf-8"))
            except (ValueError, RecursionError):
                raise ValueError("本文を JSON として読み取れません") from None
            if not isinstance(data, dict):
                raise ValueError("本文は JSON オブジェクトにしてください")
            return data

        def do_POST(self):
            supplied = self.headers.get_all("X-Scan-Token", [])
            if len(supplied) != 1 or not secrets.compare_digest(supplied[0].encode("latin-1"), token.encode()):
                self.send_error(403)
                return
            if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
                self.send_error(415)
                return
            try:
                self._post(self._body())
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                self._error(exc)

        def _post(self, data):
            path = urlsplit(self.path).path
            if path == "/api/books":
                result = app.create(data)
            elif path == "/api/reading/start":
                result = app.start(data.get("book"), data.get("mode"))
            elif path == "/api/reading/stop":
                result = app.stop(timeout=60)
            elif path == "/api/reading/gutter":
                result = app.set_reading_gutter(data)
            elif path == "/api/capture/start":
                result = app.start_capture(data)
            elif path == "/api/capture/stop":
                result = app.capture_stop()
            elif path == "/api/register/start":
                result = app.register_start(data)
            elif path == "/api/register/retake":
                result = app.register_retake(data)
            elif path == "/api/register/shoot":
                result = app.register_shoot()
            elif path == "/api/register/confirm":
                result = app.register_confirm(data)
            elif path == "/api/register/cancel":
                result = app.register_cancel()
            elif path == "/api/book/update":
                result = app.book_update(data)
            elif path == "/api/book/rename":
                result = app.book_rename(data)
            elif path == "/api/book/progress/retry":
                result = app.progress_retry(data)
            elif path == "/api/book/delete":
                result = app.book_delete(data)
            elif path == "/api/book/restore":
                result = app.book_restore(data)
            elif path == "/api/close/done":
                result = app.close_done(data.get("book"), data.get("session"))
            elif path == "/api/review/decide":
                result = app.review_decide(data)
            elif path == "/api/review/exclude":
                result = app.review_exclude(data)
            elif path == "/api/quit":
                try:
                    self._json(200, {"ok": True})
                finally:
                    app.quit("button")
                return
            else:
                self.send_error(404)
                return
            self._json(200, result)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


class AppParser(cli.ArgumentParser):
    def parse_args(self, args=None, namespace=None):
        argv = list(sys.argv[1:] if args is None else args)
        for index, token in enumerate(argv):
            if token == "--":
                break
            option, separator, value = token.partition("=")
            if option == "--book":
                if not separator:
                    value = argv[index + 1] if index + 1 < len(argv) else ""
                self.book = value if cli.BOOK_ID_RE.fullmatch(value) else None
        parsed = argparse.ArgumentParser.parse_args(self, argv, namespace)
        if parsed.book is not None and cli.BOOK_ID_RE.fullmatch(parsed.book) is None:
            self.book = None
            self.invalid("--book は英数字、ハイフン、アンダースコアだけ使えます")
        self.book = parsed.book
        return parsed

    def invalid(self, message):
        raise SystemExit(cli.emit_summary("app", self.book, self.started, error=message, code=2,
                                          sessions=[], stopped_by="error"))


def parse_args(argv=None):
    parser = AppParser("app", description="本棚から読書と撮影を始める", allow_abbrev=False)
    parser.add_argument("--books-dir", help="本棚のフォルダ")
    parser.add_argument("--book", help="本棚の先頭に出す本の ID")
    parser.add_argument("--port", default=8767, type=int, help="待ち受けるポート（既定: 8767）")
    parser.add_argument("--no-browser", action="store_true", help="ブラウザを開かない")
    parser.add_argument("--config", type=Path, help="めくり検知の設定ファイル")
    parser.add_argument("--no-record", action="store_true", help="縮小映像と判定を録画しない")
    parser.add_argument("--max-seconds", type=float, help="起動から指定した秒数で停止する")
    parser.add_argument("--no-process", action="store_true",
                        help="裏の処理（補正・OCR・図や数式の認識・仕上げ）をしない")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.invalid("--port は 1 から 65535 にしてください")
    if args.max_seconds is not None and (not math.isfinite(args.max_seconds) or args.max_seconds < 0):
        parser.invalid("--max-seconds は 0 以上の有限の秒数にしてください")
    return args


def run(args):
    started = time.perf_counter()
    app = None
    error = None
    try:
        app = App(cli.resolve_books_dir(args.books_dir), book=args.book, config=args.config,
                  record=not args.no_record, no_process=args.no_process)
        with make_server(app, args.port) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/"
                print(url, file=sys.stderr, flush=True)
                if not args.no_browser and args.max_seconds != 0:
                    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
                remaining = None if args.max_seconds is None else max(0, args.max_seconds - (time.perf_counter() - started))
                if not app.finished.wait(remaining):
                    app.quit("timeout")
            except KeyboardInterrupt:
                app.quit("interrupt")
            finally:
                try:
                    app.quit("error")
                    app.shutdown()
                finally:
                    server.shutdown()
                    thread.join()
    except Exception as exc:
        error = cli.japanese_reason("画面の処理に失敗しました", cli.safe_message(exc))
    return cli.emit_summary(
        "app", args.book or (app.last_book if app else None), started,
        error=error or (app.error if app else None), warnings=app.warnings if app else [],
        sessions=app.sessions if app else [], processing=app.processing_summary() if app else {},
        stopped_by=(app.stopped_by if app else None) or "error",
    )


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    return run(args)


if __name__ == "__main__":
    scan._terminate(main())
