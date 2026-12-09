from __future__ import annotations

import http.client
import inspect
import io
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import cv2
import numpy as np
import pytest

import app
import capture
import detect
import ledger
import pagenum
import scan
from test_scan import FakeConfig, FakeDecision, FakeDetector, downscale, frame, wait_for_shots

TODAY = "2026-12-06T08:00:00+00:00"
PRIOR = "2026-12-05T08:00:00+00:00"


def add_page(path, shot, label, session):
    ledger.ensure_shot(path, shot, [""], session=session)
    reading = (ledger.make_reading("none") if label is None else
               ledger.make_reading("ok", text=label, confidence=0.95, position="bottom"))
    ledger.record_reading(path, shot, "", "ocr", reading)


def rendered(path, name, *, stale=False):
    png = path / "pages" / f"{name}.png"
    html = path / "html" / f"{name}.html"
    png.parent.mkdir(exist_ok=True)
    html.parent.mkdir(exist_ok=True)
    png.touch()
    html.touch()
    os.utime(png, (200, 200))
    os.utime(html, (100, 100) if stale else (300, 300))


def issues(path):
    (path / "review").mkdir()
    app.write_json(path / "review" / "issues.json", {"pages": [
        {"page": "0007", "items": [{"kind": "blur"}]},
        {"page": "0008", "items": [], "info": [{"kind": "example"}]},
    ]})


REAL_BUILD_COMMAND = app.build_command


@pytest.fixture(autouse=True)
def no_real_process(monkeypatch):
    # 実際の process.py は動かさない。何もしない子プロセスに差し替える。
    monkeypatch.setattr(app, "build_command", lambda book, books_dir, pages=None: [
        sys.executable, "-c", "print('{\"ok\": true}')"])


@pytest.fixture
def map_app(tmp_path):
    library = app.App(tmp_path, book="preferred")
    library.create({"title": " 台帳の本 ", "id": "map", "total_pages": 32})
    path = tmp_path / "map"
    for index, (label, session) in enumerate([
        ("i", PRIOR), ("1", PRIOR), ("4", PRIOR), ("8", TODAY), (None, TODAY),
        ("10", TODAY), ("14", TODAY), (None, TODAY), ("14", TODAY),
    ], 1):
        add_page(path, f"{index:04d}", label, session)
    for name in ["0001", "0002", "0003", "0004", "0005", "0006", "0008", "0009"]:
        rendered(path, name)
    rendered(path, "0007", stale=True)
    # 撮影済みで番号が分かっていても、HTML が未作成なら処理が残る。
    (path / "html" / "0006.html").unlink()
    issues(path)
    app.write_json(path / "reading.json", {"sessions": [
        {"session": PRIOR, "started_at": PRIOR, "ended_at": PRIOR, "closed": True},
        {"session": TODAY, "started_at": TODAY, "ended_at": "2026-12-06T08:45:20+00:00", "closed": False},
    ]})
    library.current_sessions["map"] = TODAY
    return library


def test_book_create_and_shelf(map_app, tmp_path):
    library = map_app
    default = app.date_id()
    assert library.create({"title": "最初の本"}) == {"id": default}
    assert library.create({"title": "次の本", "total_pages": None}) == {"id": default + "-2"}
    payload = app.read_json(tmp_path / default / "book.json", {})
    assert payload["title"] == "最初の本" and payload["total_pages"] is None and payload["created_at"]
    for data in [
        {"title": "重複", "id": "map"}, {"title": "   "}, {"title": "あ" * 201}, {},
        {"title": "型", "total_pages": True}, {"title": "範囲", "total_pages": 0},
        {"title": "パス", "id": "../map"}, {"title": "空の ID", "id": ""},
    ]:
        with pytest.raises(ValueError):
            library.create(data)
    (tmp_path / "legacy" / "raw").mkdir(parents=True)
    (tmp_path / "legacy" / "raw" / "0001.jpg").touch()
    (tmp_path / "ignore").mkdir()
    (tmp_path / "invalid id" / "raw").mkdir(parents=True)
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    add_page(fallback, "0001", "1", None)
    os.utime(fallback / "ledger.json", (1, 1))

    shelf = library.shelf()["books"]
    assert [row["id"] for row in shelf][:3] == ["preferred", "map", "fallback"]
    assert "ignore" not in {row["id"] for row in shelf}
    assert "invalid id" not in {row["id"] for row in shelf}
    item = shelf[1]
    assert item["title"] == "台帳の本"
    assert item["last_read"] and item["total_pages"] == 32 and item["percent"] == 25
    assert item["pages"] == 8 and item["unread"] == 6 and item["missing"] == 2
    assert item["processing_left"] == 2 and item["review"] == 1
    assert item["bookmark"]["shot"] == "0009"
    legacy = next(row for row in shelf if row["id"] == "legacy")
    assert legacy["title"] == "legacy" and legacy["has_shots"]


def test_unread_counts_skipped_pages_when_bookmark_moves_back(tmp_path):
    # p.1 と p.20 を撮ったあと、最後の撮影が p.3 でも未読は飛ばした 18 ページ。
    # p.21 と p.3 の重複は、台帳が p.20 を外れ値にしたり p.3 をそのあいだへ動かしたりしない並び。
    library = app.App(tmp_path)
    library.create({"title": "拾い読み", "id": "skip", "total_pages": 40})
    path = tmp_path / "skip"
    for index, label in enumerate(("1", "20", "21", "3", "3"), 1):
        add_page(path, f"{index:04d}", label, TODAY)
    item = library.shelf()["books"][0]
    assert item["total_pages"] == 40 and item["bookmark"]["label"] == "3"
    assert item["unread"] == sum(gap["count"] for gap in ledger.load(path)["derived"]["skipped"]) == 18


def test_close_and_map(map_app):
    library = map_app
    item = library.close_data("map")
    assert item["range"] == "p.8–14" and item["pages"] == 6 and item["minutes"] == 45
    assert "reading_s" not in item and type(item["minutes"]) is int
    assert item["missing"] == []
    prior = library.close_data("map", PRIOR)
    assert [gap["label"] for gap in prior["missing"]] == ["p.2–3"]
    assert prior["missing"][0]["cause"] == "double_turn"
    assert item["skipped"] == ["p.5–7", "p.11–13"]
    assert item["review"] == 1 and item["processing_left"] == 2
    assert library.shelf()["books"][1]["unclosed"]["session"] == TODAY
    restarted = app.App(library.root)
    assert restarted.close_data("map")["session"] == TODAY
    assert restarted.close_done("map", TODAY) == {"closed": True}
    assert library.shelf()["books"][1]["unclosed"] is None

    result = library.book("map").page_map(TODAY)
    roman, arabic, last = result["bands"]
    assert roman["numbering"] == "roman" and roman["cells"][0]["label"] == "i"
    assert arabic["title"] == "p.1–30" and last["title"] == "p.31–32"
    cells = {cell["number"]: cell for cell in arabic["cells"]}
    assert cells[1]["state"] == "read" and cells[2]["state"] == "gap"
    assert cells[5]["state"] == "unread" and cells[8]["state"] == "today"
    assert cells[9]["inferred"] and cells[9]["shots"] == ["0005"]
    assert cells[10]["state"] == "processing" and cells[10]["today"]
    assert cells[14]["state"] == "review" and cells[14]["duplicate"]
    assert cells[14]["shots"] == ["0007", "0009"]
    assert result["unnumbered"] == 1


def test_close_range_splits_roman_and_arabic(tmp_path):
    library = app.App(tmp_path)
    library.create({"title": "前付け", "id": "front"})
    path = tmp_path / "front"
    add_page(path, "0001", "ii", TODAY)
    add_page(path, "0002", "12", TODAY)
    app.write_json(path / "reading.json", {"sessions": [
        {"session": TODAY, "started_at": TODAY, "ended_at": TODAY, "closed": False},
    ]})
    item = library.close_data("front", TODAY)
    assert item["first_label"] == "ii" and item["last_label"] == "12"
    assert item["range"] == "p.ii 〜 p.12"
    assert app.label_range("ii", "iv") == "p.ii–iv"
    assert app.label_range("8", "14") == "p.8–14"
    assert app.label_range(1, 30) == "p.1–30"


def test_iso_local_handles_negative_and_extreme_values():
    for value in (-1.0, -86400.0 * 365, 1.7e9, 2e11):
        text = app._iso_local(value)
        assert isinstance(text, str) and re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", text)


def test_shelf_shows_book_with_pre_1970_ledger(tmp_path):
    library = app.App(tmp_path, book="old")
    library.create({"id": "second", "title": "二冊目"})
    ledger_path = tmp_path / "second" / "ledger.json"
    app.write_json(ledger_path, {"version": 1, "book": "second", "updated_at": "2020-01-01T00:00:00+00:00", "shots": {}})
    try:
        os.utime(ledger_path, (-86400, -86400))
    except (OSError, OverflowError, ValueError):
        pytest.skip("負の更新時刻を設定できない")
    rows = {row["id"]: row for row in library.shelf()["books"]}
    assert "second" in rows and isinstance(rows["second"]["last_read"], str)


@pytest.mark.parametrize("contents", [b"{", b"\xff", b"[]"])
def test_shelf_with_unreadable_json(tmp_path, contents):
    library = app.App(tmp_path, book="healthy")
    path = tmp_path / "damaged"
    (path / "review").mkdir(parents=True)
    for file in ("book.json", "review/issues.json", "reading.json"):
        (path / file).write_bytes(contents)
    broken_ledger = tmp_path / "broken-ledger"
    broken_ledger.mkdir()
    (broken_ledger / "ledger.json").write_bytes(contents)

    healthy, damaged = library.shelf()["books"]
    assert healthy["id"] == "healthy"
    assert damaged["id"] == damaged["title"] == "damaged"
    assert damaged["total_pages"] is None and damaged["review"] == 0 and damaged["unclosed"] is None


@pytest.mark.parametrize("invalid_total", [True, 0, -2, "12", 12.5])
def test_shelf_with_invalid_metadata_and_rows(tmp_path, invalid_total):
    library = app.App(tmp_path, book="one")
    library.create({"id": "two", "title": "二冊目"})
    first, second = tmp_path / "one", tmp_path / "two"
    app.write_json(first / "book.json", {"title": ["書名"], "total_pages": invalid_total})
    for book in (first, second):
        (book / "review").mkdir()
    app.write_json(first / "review" / "issues.json", {"pages": [
        None, [], {"page": ["0001"], "items": [1]}, {"items": [1]},
        {"page": "0002", "items": [1]}, {"page": "0003", "items": []},
    ]})
    app.write_json(first / "reading.json", {"sessions": [
        None, [], {"session": 42}, {}, {"session": TODAY},
    ]})
    app.write_json(second / "review" / "issues.json", {"pages": {"invalid": []}})
    app.write_json(second / "reading.json", {"sessions": None})

    one, two = library.shelf()["books"]
    assert one["title"] == "one" and one["total_pages"] is None and one["review"] == 1
    assert one["unclosed"] == {"session": TODAY}
    assert two["review"] == 0 and two["unclosed"] is None
    assert library.close_data("one", TODAY)["minutes"] is None
    library.close_done("one", TODAY)
    assert app.read_json(first / "reading.json", {}) == {"sessions": [{"session": TODAY, "closed": True}]}


def test_attention_notice_priority_and_unknown():
    assert app.attention_notice({}) is None
    assert app.attention_notice({"attention": []}) is None
    assert app.attention_notice({"attention": None}) is None
    assert app.attention_notice({"attention": ["blur", "unknown"]}) is None
    assert app.attention_notice({"attention": ["dark", "edge", "lost"]})["code"] == "lost"
    assert app.attention_notice({"attention": ["dark", "edge"]})["code"] == "edge"
    assert app.attention_notice({"attention": ["x", "dark"]}) == {
        "code": "dark", "title": "照明が暗い", "instruction": "本に照明を当ててください"}
    assert app.attention_notice({"attention": ["lost"]})["title"] == "カメラが本を見失いました"


class FakeCamera:
    def __init__(self):
        self.opened = self.settled = self.closed = self.reads = 0

    def __enter__(self):
        self.opened += 1
        return self

    def __exit__(self, *args):
        self.closed += 1

    def wait_until_settled(self):
        self.settled += 1

    def read(self):
        time.sleep(.003)
        self.reads += 1
        return frame(120)


class LocalPageReader:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def read(self, bands):
        return {band.side: ledger.make_reading("none") for band in bands}


def test_reading_capture_reuse_and_shutdown(tmp_path, monkeypatch):
    camera = FakeCamera()
    app_instance = app.App(tmp_path, book="one", record=False, camera_factory=lambda: camera)
    app_instance.create({"title": "二冊目", "id": "two"})
    config_path = tmp_path / "test-config.json"
    app_instance.config = config_path
    config = FakeConfig()

    def load(path):
        assert path == config_path
        return config

    def detector(loaded):
        assert loaded is config
        return FakeDetector(itertools.chain(
            [FakeDecision("ready", capture=True)], itertools.repeat(FakeDecision("ready")),
        ))

    monkeypatch.setattr(detect, "load_config", load)
    monkeypatch.setattr(detect, "Detector", detector)
    monkeypatch.setattr(detect, "downscale", downscale)
    monkeypatch.setattr(pagenum, "LlmReader", LocalPageReader)
    clock = [10.0]
    monkeypatch.setattr(app, "time", SimpleNamespace(perf_counter=lambda: clock[0], sleep=time.sleep))
    assert camera.opened == 0
    assert app_instance.reading_status()["improvements"] == 0
    path = tmp_path / "one"
    with capture.book_lock(path), pytest.raises(RuntimeError, match="使用中"):
        app_instance.start("one", "reading")
    try:
        started = app_instance.start("one", "reading")
        scanner = app_instance.active.scanner
        assert not scanner.sound and (path / "scan.lock").exists()
        with pytest.raises(ValueError, match="読書中"):
            app_instance.start("two", "reading")
        wait_for_shots(scanner, 1)
        info = app_instance.reading_status()
        assert info["latest"] == "0001.jpg" and info["improvements"] == 0
        scanner_status = scanner.status
        with monkeypatch.context() as patch:
            patch.setattr(scanner, "status", lambda: {**scanner_status(), "improvements": 1})
            assert app_instance.reading_status()["improvements"] == 1
            patch.setattr(app, "ThreadingHTTPServer", MemoryServer)
            send = app.make_server(app_instance, 8767).send
            info = json.loads(send("GET", "/api/reading")[2])
            assert info["latest"] == "0001.jpg" and info["improvements"] == 1 and "scanner" not in info
            code, _, jpeg = send("GET", "/thumb/0001.jpg?v=1")
            assert code == 200 and jpeg == scanner.thumbs["0001.jpg"]
        clock[0] += 85
        assert scanner.mode == "reading"
        stopped = app_instance.stop()
        assert stopped["session"] == started["session"] and stopped["pages"] == 2
        assert stopped["ended_at"] and not stopped["closed"]
        assert stopped["reading_s"] == 85 and stopped["minutes"] == 1
        assert (path / "raw" / "0001.jpg").is_file()
        assert not (path / "scan.lock").exists()
        with capture.book_lock(path):
            assert (path / "scan.lock").exists()
        lines = [json.loads(line) for line in (path / "scan_log.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(lines) == 1 and lines[0]["step"] == "scan" and lines[0]["ok"]
        assert lines[0]["stopped_by"] == "button" and lines[0]["shots"][0]["file"] == "0001.jpg"
        saved_frames = scanner.frames
        reads = camera.reads
        deadline = time.monotonic() + 2
        while camera.reads == reads and time.monotonic() < deadline:
            time.sleep(.003)
        assert camera.reads > reads and scanner.frames == saved_frames

        clock[0] += 3600
        again = app_instance.start("one", "batch")
        assert again["session"] == started["session"]
        assert app_instance.reading_status()["mode"] == "batch"
        assert app_instance.active.scanner.mode == "batch"
        wait_for_shots(app_instance.active.scanner, 1)
        clock[0] += 73
        app_instance.quit("interrupt")
    finally:
        app_instance.quit("error")
        app_instance.shutdown()
    assert len(app_instance.sessions) == 2 and [row["shots"] for row in app_instance.sessions] == [1, 1]
    assert app_instance.sessions[-1]["pages"] == 4
    assert all(row["attention_counts"] == {} and row["improvements"] == 0 for row in app_instance.sessions)
    assert app_instance.shelf()["books"][0]["unclosed"]["session"] == started["session"]
    assert (camera.opened, camera.settled, camera.closed) == (1, 1, 1)
    history = app_instance.history(path)
    assert len(history) == 1 and history[0]["ended_at"] and not history[0]["closed"]
    assert history[0]["reading_s"] == 158
    minutes = app_instance.close_data("one")["minutes"]
    assert minutes == 3 and type(minutes) is int
    assert not (path / "scan.lock").exists()


class _Gate:
    def __init__(self, event):
        self.event = event

    def is_set(self):
        return self.event.is_set()

    def wait(self, timeout=None):
        return self.event.wait(timeout)


def _hanging_reading(library, path):
    guard = capture.book_lock(path)
    guard.__enter__()
    done = threading.Event()

    class Scanner:
        def __init__(self):
            self.done = _Gate(done)
            self.book_dir = path

        def stop(self, reason):
            self.stopped_by = reason

    thread = threading.Thread(target=lambda: done.wait(5))
    thread.start()
    reading = app.Reading(path.name, path.name, "reading", Scanner(), guard)
    reading.thread = thread
    reading.reading_started = time.perf_counter()
    library.active = reading
    return reading, done


def _release_hanging(library, path, reading, done):
    done.set()
    reading.thread.join(timeout=2)
    if (path / "scan.lock").exists():
        reading.lock.__exit__(None, None, None)
    library.active = None
    library.stopping = False


def test_stop_timeout_keeps_lock_and_blocks_start(tmp_path):
    library = app.App(tmp_path, book="one")
    path = tmp_path / "one"
    reading, done = _hanging_reading(library, path)
    try:
        with pytest.raises(RuntimeError, match="撮影の保存が終わらないまま終了しました"):
            library.stop(timeout=0)
        assert library.warnings == [app._SAVE_UNFINISHED]
        assert library.active is reading and (path / "scan.lock").is_file()
        with pytest.raises(ValueError, match="前の読書を止めています"):
            library.start("one", "reading")
    finally:
        _release_hanging(library, path, reading, done)


def test_stop_interrupt_keeps_lock_until_scanner_finishes(tmp_path):
    library = app.App(tmp_path, book="one")
    path = tmp_path / "one"
    reading, done = _hanging_reading(library, path)

    def wait(timeout=None):
        raise KeyboardInterrupt

    reading.scanner.done.wait = wait
    try:
        with pytest.raises(KeyboardInterrupt):
            library.stop()
        assert library.warnings == []
        assert library.active is reading and (path / "scan.lock").is_file()
        with pytest.raises(ValueError, match="前の読書を止めています"):
            library.start("one", "reading")
    finally:
        _release_hanging(library, path, reading, done)


def test_shutdown_bounds_save_and_continues(tmp_path):
    camera = FakeCamera()
    library = app.App(tmp_path, book="one", camera_factory=lambda: camera)
    seen = {}

    def stop(reason, *, allow_idle=False, timeout=None):
        seen.update(reason=reason, allow_idle=allow_idle, timeout=timeout)
        raise RuntimeError(app._SAVE_UNFINISHED)

    library.stop = stop
    library.quit("interrupt")
    library.shutdown()
    assert seen == {"reason": "interrupt", "allow_idle": True, "timeout": app.SHUTDOWN_STOP_TIMEOUT}
    assert library.camera.closing


def test_shutdown_returns_while_unbounded_stop_holds_lock(tmp_path, monkeypatch):
    camera = FakeCamera()
    library = app.App(tmp_path, book="one", camera_factory=lambda: camera)
    path = tmp_path / "one"
    reading, done = _hanging_reading(library, path)
    monkeypatch.setattr(app, "SHUTDOWN_STOP_TIMEOUT", 0.2)
    first = threading.Thread(target=lambda: library.stop(), daemon=True)
    first.start()
    try:
        deadline = time.monotonic() + 2
        while not library.stopping and time.monotonic() < deadline:
            time.sleep(0.01)
        assert library.stopping and first.is_alive()
        started = time.monotonic()
        library.quit("interrupt")
        library.shutdown()
        assert time.monotonic() - started < 3
        assert library.camera.closing
        assert library.warnings == [app._SAVE_UNFINISHED]
    finally:
        done.set()
        first.join(timeout=5)
        _release_hanging(library, path, reading, done)


def test_stop_with_timeout_fails_when_lock_is_held(tmp_path):
    library = app.App(tmp_path, book="one")
    library.mutations.acquire()
    try:
        started = time.monotonic()
        for _ in range(2):
            with pytest.raises(RuntimeError, match="撮影の保存が終わらないまま終了しました"):
                library.stop(timeout=0.1)
        assert time.monotonic() - started < 3
        assert library.warnings == [app._SAVE_UNFINISHED]
    finally:
        library.mutations.release()


def test_camera_error_releases_lock(tmp_path):
    def broken_camera():
        raise RuntimeError("カメラが見つかりません")

    library = app.App(tmp_path, book="one", camera_factory=broken_camera)
    try:
        with pytest.raises(RuntimeError, match="カメラが見つかりません"):
            library.start("one", "reading")
        assert library.active is None and library.camera.state == "error"
        assert not (tmp_path / "one" / "scan.lock").exists()
        assert not (tmp_path / "one" / "reading.json").exists()
    finally:
        library.quit("test")
        library.shutdown()


class MemoryServer:
    def __init__(self, address, handler):
        assert address[0] == "127.0.0.1"
        self.server_port = address[1]
        self.handler = handler

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def serve_forever(self, **kwargs):
        pass

    def shutdown(self):
        pass

    def send(self, method, url, *, headers=None, body="", host=None, duplicate_host=False):
        headers = {**(headers or {}), "Host": host or f"127.0.0.1:{self.server_port}"}
        if body:
            headers["Content-Length"] = str(len(body.encode()))
        lines = [f"{method} {url} HTTP/1.1", *(f"{key}: {value}" for key, value in headers.items())]
        if duplicate_host:
            lines.append(f"Host: localhost:{self.server_port}")
        raw = ("\r\n".join(lines) + "\r\n\r\n" + body).encode()

        # HTTP の構文解析からレスポンスまでをソケットなしで通す。
        class Handler(self.handler):
            def setup(self):
                self.rfile = io.BytesIO(raw)
                self.wfile = io.BytesIO()

            def finish(self):
                pass

        handler = Handler(None, ("127.0.0.1", 0), self)

        class ResponseSocket:
            def makefile(self, mode):
                return io.BytesIO(handler.wfile.getvalue())

        response = http.client.HTTPResponse(ResponseSocket())
        response.begin()
        return response.status, dict(response.getheaders()), response.read()


def test_http(map_app, monkeypatch):
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    server = app.make_server(map_app, 8767)
    send = server.send
    status, headers, body = send("GET", "/")
    assert status == 200 and headers["Content-Security-Policy"] == app.CSP
    assert headers["Cache-Control"] == "no-store"
    token = re.search(rb'<meta name="scan-token" content="([^"]+)"', body)[1].decode()
    assert send("GET", "/", host="localhost:8767")[0] == 200
    assert send("GET", "/", host="example.test:8767")[0] == 403
    invalid_host = send("GET", "/", duplicate_host=True)
    assert invalid_host[0] == 403 and invalid_host[1]["Cache-Control"] == "no-store"
    assert send("GET", "/app.css")[0] == send("GET", "/app.js")[0] == 200
    assert send("GET", "/index.html")[0] == send("GET", "/app.py")[0] == 404
    for endpoint in ("/api/book", "/api/close"):
        assert send("GET", endpoint + "?" + urlencode({"book": "../map"}))[0] == 400

    auth = {"X-Scan-Token": token}
    headers = {**auth, "Content-Type": "application/json"}
    assert send("POST", "/api/books", body="{}")[0] == 403
    assert send("POST", "/api/books", headers=auth, body="{}")[0] == 415
    assert send("POST", "/api/books", headers=headers, body=" " * 65537)[0] == 400
    assert send("POST", "/api/books", headers=headers, body="[]")[0] == 400
    assert send("POST", "/api/books", headers=headers, body='{"title":"New"}')[0] == 200
    assert send("GET", "/thumb/12.jpg")[0] == 404
    assert send("GET", "/preview.jpg")[0] == 503
    assert send("POST", "/api/close/done", headers=headers,
                body=json.dumps({"book": "map", "session": TODAY}))[0] == 200
    assert json.loads(send("GET", "/api/close?book=map")[2])["closed"]
    assert json.loads(send("GET", "/api/status")[2])["phase"] == "shelf"


def test_book_pages_http(map_app, tmp_path, monkeypatch):
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(map_app, 8767).send
    path = tmp_path / "map"
    (path / "raw").mkdir(exist_ok=True)
    (path / "raw" / "0008.jpg").touch()
    (path / "pages" / "0008.png").unlink()
    (path / "pages" / "0009.png").unlink()
    (path / "html" / "0009.html").unlink()

    endpoint = "/api/book/pages"
    status, _, body = send("GET", endpoint + "?book=map")
    assert status == 200
    result = json.loads(body)
    assert result["info"] == json.loads(send("GET", "/api/book/info?book=map")[2])
    old_map = json.loads(send("GET", "/api/book?book=map")[2])
    old_map.pop("processing")
    assert result["map"] == old_map
    entries = result["entries"]
    assert [(row["type"], row.get("page", row["label"])) for row in entries] == [
        ("page", "0001"), ("page", "0002"), ("missing", "p.2–3"), ("page", "0003"),
        ("unread", "p.5–7"), ("page", "0004"), ("page", "0005"), ("page", "0006"),
        ("unread", "p.11–13"), ("page", "0007"), ("page", "0008"), ("page", "0009"),
        ("bookmark", "14"), ("rest", "p.15〜32"),
    ]
    pages = {row["page"]: row for row in entries if row["type"] == "page"}
    assert pages["0001"]["html"].startswith("/book/map/html/0001.html?")
    assert pages["0001"]["image"].startswith("/book/map/pages/0001.png?")
    assert "raw" not in pages["0001"] and not pages["0001"]["today"]
    assert pages["0006"]["html"] is None and pages["0006"]["processing"]
    assert pages["0007"]["review"] and pages["0007"]["processing"] and pages["0007"]["today"]
    assert pages["0008"]["image"] is None and pages["0008"]["raw"].startswith("/book/map/raw/0008.jpg?")
    assert pages["0009"]["html"] is pages["0009"]["image"] is pages["0009"]["raw"] is None
    assert entries[2]["after_shot"] == "0002" and entries[2]["before_shot"] == "0003"
    assert entries[-2]["next_label"] == "15" and entries[-2]["date"] == result["info"]["last_read"]
    assert entries[-1]["count"] == 18
    assert result["counts"] == {"unread": 6, "missing": 2, "review": 1, "processing": 3}
    assert send("GET", endpoint + "?book=absent")[0] == 404
    assert send("GET", endpoint + "?book=../map")[0] == 400
    map_app.create({"title": "撮影前", "id": "empty", "total_pages": 42})
    assert json.loads(send("GET", endpoint + "?book=empty")[2])["entries"] == []


def test_book_pages_http_includes_retakes_without_page_numbers(tmp_path, monkeypatch):
    library = app.App(tmp_path, no_process=True)
    library.create({"title": "撮り直した本", "id": "retaken", "total_pages": 8})
    path = tmp_path / "retaken"
    for number in range(1, 6):
        add_page(path, f"{number:04d}", str(number), TODAY)
    ledger.set_after(path, "0002", "0001")
    ledger.record_retake(path, "0002")
    ledger.record_retake(path, "0004")
    # 0006 は台帳に記録される前の撮影。
    make_raw(path, "0001", "0002", "0003", "0004", "0005", "0006")
    data = ledger.load(path)
    assert data["shots"]["0002"]["sides"] == data["shots"]["0004"]["sides"] == {}
    assert data["derived"]["order"] == ["0001", "0003", "0005"]

    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send
    status, _, body = send("GET", "/api/book/pages?book=retaken")
    assert status == 200
    payload = json.loads(body)
    entries = payload["entries"]
    pages = {row["page"]: row for row in entries if row["type"] == "page"}
    # 台帳にある 0004 は台帳の撮影順（0003 の後ろ）に置き、台帳にない 0006 だけが末尾。
    assert list(pages) == ["0001", "0002", "0003", "0004", "0005", "0006"]
    # 本の中身の「処理中」の件数は、返す項目の処理中を数える（未確定の撮影を含む）。
    assert payload["counts"]["processing"] == sum(row["processing"] for row in pages.values()) >= 3
    assert entries[-1]["type"] == "rest"
    for shot in ("0002", "0004", "0006"):
        row = pages[shot]
        assert row["number_pending"] and row["label"] is None and row["processing"]
        assert row["html"] is row["image"] is None
        assert row["raw"].startswith(f"/book/retaken/raw/{shot}.jpg?")
        status, headers, image = send("GET", row["raw"])
        assert status == 200 and headers["Content-Type"] == "image/jpeg"
        assert cv2.imdecode(np.frombuffer(image, dtype=np.uint8), cv2.IMREAD_COLOR) is not None


def test_cli_summary(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    argv = ["--books-dir", str(tmp_path), "--no-browser"]
    assert app.main([*argv, "--max-seconds", "0"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["step"] == "app" and summary["book"] is None and summary["ok"]
    assert summary["sessions"] == [] and summary["stopped_by"] == "timeout"
    assert app.main([*argv, "--book", "valid", "--max-seconds", "nan"]) == 2
    assert json.loads(capsys.readouterr().out)["book"] == "valid"


FAKE_PROCESS = r"""
import json, os, sys, time
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
mode = os.environ.get("FAKE_MODE", "ok")
gate = os.environ.get("FAKE_GATE")
if gate:
    while not os.path.exists(gate):
        time.sleep(0.01)
if mode == "sleep":
    print("[process] correct: 1 ページ", file=sys.stderr, flush=True)
    time.sleep(60)
steps = ["correct", "ocr", "rebuild", "refine", "ledger", "issues"]
for step in steps:
    print(f"[process] {step}: 1 ページ（済み 0）", file=sys.stderr, flush=True)
    if mode == "fail_ocr" and step == "ocr":
        print(json.dumps({"ok": False, "stopped_at": "ocr", "error": "ocr で止まりました: 失敗しました"}))
        sys.exit(1)
    if mode == "fail" and step == "ocr":
        print(json.dumps({"ok": False, "stopped_at": "rebuild", "error": "rebuild で止まりました: 失敗しました"}))
        sys.exit(1)
    if mode == "fail_late" and step == "refine":
        print(json.dumps({"ok": False, "stopped_at": "ledger", "error": "ledger で止まりました: 失敗しました"}))
        sys.exit(1)
    if mode == "sleep_late" and step == "refine":
        time.sleep(60)
    if step == os.environ.get("FAKE_PAUSE"):
        time.sleep(0.3)
print(json.dumps({"ok": True, "stopped_at": None}))
"""


@pytest.fixture
def fake_process(tmp_path, monkeypatch):
    script = tmp_path / "fake_process.py"
    script.write_text(FAKE_PROCESS, encoding="utf-8")
    log = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(log))

    def command(book, books_dir, pages=None):
        argv = [sys.executable, str(script), "--book", book, "--books-dir", str(books_dir)]
        return argv + (["--pages", ",".join(pages), "--no-export"] if pages is not None else [])

    def calls():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    return SimpleNamespace(command=command, calls=calls, gate=tmp_path / "gate")


NOTHING_LEFT = {"shots": 0, "finalize": False}


def wait_until(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "待ち時間を超えました"
        time.sleep(0.01)


def wait_idle(processor, done=None, failed=None, timeout=10):
    """期待する最終状態（running が False、待ち行列が空、回数）まで待つ。"""
    def settled():
        status = processor.status()
        return (not status["running"] and not status["queued"] and not processor.full
                and (done is None or status["done_batches"] == done)
                and (failed is None or status["failed_batches"] == failed))
    wait_until(settled, timeout)


def wait_pending(path, shots=None, finalize=None, gone=False, timeout=10):
    """保留ファイルが期待する中身（または消えた状態）になるまで待つ。"""
    def settled():
        file = path / "logs" / "app_pending.json"
        if gone:
            return not file.exists()
        if not file.exists():
            return False
        data = read_pending_file(path)
        return (shots is None or data["shots"] == shots) and (finalize is None or data["finalize"] is finalize)
    wait_until(settled, timeout)


def make_processor(tmp_path, fake, warnings=None):
    warnings = [] if warnings is None else warnings
    return app.Processor("one", tmp_path, command=fake.command, warn=warnings.append), warnings


def test_processor_batches_and_dedupes(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    processor, warnings = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001", "0002", "0001"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    assert processor.status()["batch"] == ["0001", "0002"] and processor.status()["step"] == "correct"
    # 実行中に来た撮影は次のバッチ。実行中のバッチの撮影も、もう一度来たら入れる。
    processor.enqueue(["0003", "0002", "0003"])
    assert processor.status()["queued"] == ["0003", "0002"]
    fake_process.gate.touch()
    wait_idle(processor, done=2)
    first, second = fake_process.calls()
    assert first[:4] == ["--book", "one", "--books-dir", str(tmp_path)]
    assert first[4:] == ["--pages", "0001,0002", "--no-export"]
    assert second[4:] == ["--pages", "0003,0002", "--no-export"]
    status = processor.status()
    assert status == {"running": False, "step": None, "batch": [], "queued": [], "done_batches": 2,
                      "failed_batches": 0, "last_error": None, "kind": None, "steps": [], "elapsed_s": None,
                      "step_elapsed_s": None, "failed_shots": [], "failed_step": None, "failed_steps": {},
                      "failed_message": None, "failed_kind": None,
                      "finalize_failed_step": None}
    assert warnings == [] and processor.close(5) == NOTHING_LEFT


def test_processor_reads_steps(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_PAUSE", "ocr")
    processor, _ = make_processor(tmp_path, fake_process)
    seen = []
    processor.enqueue(["0001"])
    wait_until(lambda: processor.status()["done_batches"] == 1 or seen.append(processor.status()["step"]))
    # ocr の行のあとは、いまの工程が rebuild になる。
    assert "rebuild" in seen and "correct" in seen and "export" not in seen
    assert processor.close(5) == NOTHING_LEFT


def test_processor_failure_is_not_repeated(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "fail")
    processor, warnings = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001", "0002"])
    wait_idle(processor, failed=1)
    time.sleep(0.2)
    status = processor.status()
    assert status["last_error"] == "rebuild で止まりました: 失敗しました" and status["queued"] == []
    assert len(fake_process.calls()) == 1 and status["done_batches"] == 0
    assert warnings == ["裏の処理が rebuild で止まりました: 失敗しました"]
    assert "/" not in warnings[0]
    processor.close(5)


def test_processor_failure_without_summary(tmp_path, monkeypatch):
    command = lambda book, books_dir, pages=None: [sys.executable, "-c", "import sys; sys.exit(3)"]
    warnings = []
    processor = app.Processor("one", tmp_path, command=command, warn=warnings.append)
    processor.enqueue(["0001"])
    wait_idle(processor, failed=1)
    assert "終了コード 3" in processor.status()["last_error"] and len(warnings) == 1
    processor.close(5)


def test_processor_finalize_once(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    processor, _ = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    processor.finalize()
    processor.finalize()
    fake_process.gate.touch()
    wait_idle(processor, done=2)
    time.sleep(0.2)
    first, full = fake_process.calls()
    assert "--pages" in first and full == ["--book", "one", "--books-dir", str(tmp_path)]
    assert "--no-export" not in full and processor.status()["done_batches"] == 2
    processor.close(5)


def test_processor_close_terminates(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "sleep")
    processor, warnings = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001", "0002"])
    wait_until(lambda: processor.status()["step"] == "ocr")
    processor.enqueue(["0003"])
    started = time.monotonic()
    assert processor.close(0.3) == {"shots": 3, "finalize": False}
    assert time.monotonic() - started < 8
    assert not processor.status()["running"] and processor.proc is None
    assert warnings == [] and processor.status()["failed_batches"] == 0
    processor.enqueue(["0004"])
    assert processor.status()["queued"] == ["0003"] or processor.status()["queued"] == []


GRANDCHILD = r"""
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open(sys.argv[1], "w") as f:
    f.write(str(child.pid))
time.sleep(60)
"""


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as status:
            return any(line.startswith("State:") and "Z" in line.split()[1] for line in status)
    except OSError:
        return False


@pytest.mark.skipif(os.name != "posix", reason="POSIX のプロセスグループ")
def test_processor_close_kills_grandchildren(tmp_path):
    script = tmp_path / "grand.py"
    script.write_text(GRANDCHILD, encoding="utf-8")
    pid_file = tmp_path / "pid"
    command = lambda book, books_dir, pages=None: [sys.executable, str(script), str(pid_file)]
    processor = app.Processor("one", tmp_path, command=command)
    processor.enqueue(["0001"])
    wait_until(lambda: pid_file.exists() and pid_file.read_text())
    pid = int(pid_file.read_text())
    assert not _gone(pid)
    try:
        assert processor.close(0.3) == {"shots": 1, "finalize": False}
        wait_until(lambda: _gone(pid), 5)
    finally:
        with suppress_all():
            os.kill(pid, signal.SIGKILL)


STUBBORN = r"""
import signal, subprocess, sys, time
code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"
child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
child.stdout.readline()
with open(sys.argv[1], "w") as f:
    f.write(str(child.pid))
time.sleep(60)
"""


@pytest.mark.skipif(os.name != "posix", reason="POSIX のプロセスグループ")
def test_processor_close_kills_sigterm_ignoring_grandchild(tmp_path, monkeypatch):
    script = tmp_path / "stubborn.py"
    script.write_text(STUBBORN, encoding="utf-8")
    pid_file = tmp_path / "pid"
    command = lambda book, books_dir, pages=None: [sys.executable, str(script), str(pid_file)]
    monkeypatch.setattr(app.time, "sleep", time.sleep)
    processor = app.Processor("one", tmp_path, command=command)
    processor.enqueue(["0001"])
    wait_until(lambda: pid_file.exists() and pid_file.read_text())
    pid = int(pid_file.read_text())
    try:
        assert not _gone(pid)
        processor.close(0.3)
        wait_until(lambda: _gone(pid), 10)
    finally:
        with suppress_all():
            os.kill(pid, signal.SIGKILL)


class suppress_all:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True


class FakeProc:
    pid = 4321

    def __init__(self):
        self.calls = []

    def terminate(self):
        self.calls.append("terminate")

    def kill(self):
        self.calls.append("kill")


@pytest.mark.parametrize("force", [False, True])
def test_stop_tree_windows_uses_taskkill(monkeypatch, force):
    monkeypatch.setattr(os, "name", "nt")
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.append((cmd, kw)) or SimpleNamespace(returncode=0))
    proc = FakeProc()
    app._stop_tree(proc, force=force)
    assert seen[0][0] == ["taskkill", "/PID", "4321", "/T", "/F"]
    assert seen[0][1]["capture_output"] and seen[0][1]["timeout"] == 10
    assert seen[0][1]["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert proc.calls == []


@pytest.mark.parametrize("failure", ["code", "missing", "timeout"])
@pytest.mark.parametrize("force", [False, True])
def test_stop_tree_windows_falls_back(monkeypatch, force, failure):
    monkeypatch.setattr(os, "name", "nt")

    def run(cmd, **kw):
        if failure == "missing":
            raise FileNotFoundError
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 10)
        return SimpleNamespace(returncode=128)

    monkeypatch.setattr(subprocess, "run", run)
    proc = FakeProc()
    app._stop_tree(proc, force=force)
    # 親だけを先に止める terminate には落とさない。
    assert proc.calls == ["kill"]


def test_reap_tree_windows_without_job_uses_taskkill(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.append(cmd) or SimpleNamespace(returncode=0))
    app._reap_tree(777)
    assert seen == [["taskkill", "/PID", "777", "/T", "/F"]]


def _alive(pid):
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


@pytest.mark.skipif(os.name != "nt", reason="Windows のみ")
def test_windows_job_stops_whole_tree(tmp_path, monkeypatch):
    code = "\n".join([
        "import os, subprocess, sys, time",
        "depth, out = int(sys.argv[1]), sys.argv[2]",
        "open(os.path.join(out, f'{depth}.pid'), 'w').write(str(os.getpid()))",
        "if depth < 2:",
        "    subprocess.Popen([sys.executable, '-c', sys.argv[3], str(depth + 1), out, sys.argv[3]]).wait()",
        "else:",
        "    time.sleep(120)",
    ])
    flags = (getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000)
             | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))
    proc = subprocess.Popen([sys.executable, "-c", code, "0", str(tmp_path), code], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
    pids = []
    try:
        app._attach_job(proc)
        assert app._JOBS.get(proc.pid) is not None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and len(list(tmp_path.glob("*.pid"))) < 3:
            time.sleep(0.1)
        pids = [int((tmp_path / f"{i}.pid").read_text()) for i in range(3)]
        # taskkill を失敗させ、ジョブの経路だけで木が止まることを確かめる。
        real_run = subprocess.run
        killed = []
        monkeypatch.setattr(proc, "kill", lambda: killed.append(1))

        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "taskkill":
                return SimpleNamespace(returncode=1)
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)
        app._stop_tree(proc, force=False)
        monkeypatch.setattr(subprocess, "run", real_run)
        assert killed == []
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
            time.sleep(0.2)
        assert not any(_alive(pid) for pid in pids)
    finally:
        monkeypatch.undo()
        app._release_job(proc.pid, terminate=True)
        for pid in pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def test_run_windows_creationflags(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    seen = {}

    def popen(*args, **kwargs):
        seen.update(kwargs)
        raise OSError("stop here")

    monkeypatch.setattr(subprocess, "Popen", popen)
    processor = app.Processor("one", tmp_path, command=lambda *a: ["x"], warn=lambda m: None)
    processor.update_pending = lambda **kwargs: None
    processor._run(["0001"])
    flags = seen["creationflags"]
    for name, default in [("BELOW_NORMAL_PRIORITY_CLASS", 0x4000), ("CREATE_NO_WINDOW", 0x08000000),
                          ("CREATE_NEW_PROCESS_GROUP", 0x200)]:
        assert flags & getattr(subprocess, name, default)
    assert "start_new_session" not in seen


@pytest.mark.skipif(os.name != "posix", reason="POSIX のみ")
def test_stop_tree_posix_signals_and_fallback(monkeypatch):
    sent = []
    monkeypatch.setattr(os, "getpgid", lambda pid: 99)
    monkeypatch.setattr(os, "killpg", lambda group, sig: sent.append((group, sig)))
    proc = FakeProc()
    app._stop_tree(proc, force=False)
    app._stop_tree(proc, force=True)
    assert sent == [(99, signal.SIGTERM), (99, signal.SIGKILL)] and proc.calls == []

    def gone(group, sig):
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", gone)
    app._stop_tree(proc, force=False)
    assert proc.calls == []

    def no_group(pid):
        raise ProcessLookupError

    monkeypatch.setattr(os, "getpgid", no_group)
    app._stop_tree(proc, force=False)
    app._stop_tree(proc, force=True)
    assert proc.calls == ["terminate", "kill"]


def test_app_feeds_processor(tmp_path, fake_process, monkeypatch):
    camera = FakeCamera()
    library = app.App(tmp_path, book="one", record=False, camera_factory=camera_factory(camera),
                      process_command=fake_process.command)
    path = tmp_path / "one"
    # 前回の残り（HTML がない）は読書の開始で入る。
    add_page(path, "0005", "5", PRIOR)
    monkeypatch.setattr(detect, "load_config", lambda p: FakeConfig())
    monkeypatch.setattr(detect, "Detector", lambda c: FakeDetector(itertools.chain(
        [FakeDecision("ready", capture=True)], itertools.repeat(FakeDecision("ready")))))
    monkeypatch.setattr(detect, "downscale", downscale)
    monkeypatch.setattr(pagenum, "LlmReader", LocalPageReader)
    try:
        library.start("one", "reading")
        wait_for_shots(library.active.scanner, 1)
        wait_until(lambda: library.processing("one")["queued"] or library.processing("one")["done_batches"])
        assert library.reading_status()["processing"] is not None
        library.stop()
        wait_until(lambda: library.processing("one")["done_batches"] >= 1 and not library.processing("one")["running"]
                   and not library.processing("one")["queued"])
        pages = {page for call in fake_process.calls() for page in call[call.index("--pages") + 1].split(",")}
        assert pages == {"0005", "0001"}
        assert library.shelf()["books"][0]["processing"] is not None
        assert library.close_data("one")["processing"] is not None
        before = len(fake_process.calls())
        session = library.history(path)[-1]["session"]
        library.close_done("one", session)
        wait_until(lambda: len(fake_process.calls()) == before + 1)
        assert "--pages" not in fake_process.calls()[-1]
    finally:
        library.quit("test")
        library.shutdown()


def camera_factory(camera):
    return lambda: camera


def test_app_feed_uses_file_name_difference(tmp_path):
    library = app.App(tmp_path, book="one")
    raw = tmp_path / "one" / "raw"
    raw.mkdir(exist_ok=True)
    guides = raw / "guides.json"
    queued = []

    def enqueue(shots):
        queued.append((shots, app.read_json(guides, {})))

    library.processor("one").enqueue = enqueue
    scanner = SimpleNamespace(shots=[{"file": "0001.jpg"}, {"file": "0002.jpg"}])
    app.write_json(guides, {"0001": 0.5031, "0002": 0.48})
    reading = app.Reading("one", "one", "reading", scanner, None, gutter=0.60)
    library.feed(reading)
    library.feed(reading)
    assert queued == [(["0001", "0002"], {"0001": 0.5031, "0002": 0.48})]
    # 撮り直しで 0002 が消え、また同じ番号で撮れたら、もう一度入れる。
    scanner.shots = [{"file": "0001.jpg"}]
    library.feed(reading)
    app.correct.write_guide(raw, "0002", None)
    scanner.shots = [{"file": "0001.jpg"}, {"file": "0002.jpg"}]
    library.feed(reading)
    assert queued[-1] == (["0002"], {"0001": 0.5031})
    assert len(queued) == 2


@pytest.mark.parametrize("contents", [b'{"0001": 0.51,', b'[]'])
def test_feed_preserves_unreadable_guides(tmp_path, contents):
    library = app.App(tmp_path, book="one")
    raw = tmp_path / "one" / "raw"
    raw.mkdir(exist_ok=True)
    guides = raw / "guides.json"
    guides.write_bytes(contents)
    queued = []
    library.processor("one").enqueue = queued.append
    scanner = SimpleNamespace(shots=[{"file": "0002.jpg"}])
    reading = app.Reading("one", "one", "reading", scanner, None, gutter=0.5031)

    library.feed(reading)

    assert guides.read_bytes() == contents
    assert queued == [["0002"]]
    assert not library.warnings


def test_shutdown_closes_processors(tmp_path):
    library = app.App(tmp_path, book="one")
    seen = []

    class Fake:
        left_shots = []

        def close(self, timeout):
            seen.append(timeout)
            return {"shots": 4, "finalize": False}

        def status(self):
            return {"running": False}

    library.processors["one"] = Fake()
    library.quit("test")
    library.shutdown()
    assert seen == [60]
    assert library.warnings == ["裏の処理が 4 枚分残りました。次に開いたときか process.py で処理できます"]
    assert library.processing_summary() == {"one": {"running": False, "finalize_pending": False}}


@pytest.fixture
def review_app(tmp_path):
    library = app.App(tmp_path)
    library.create({"title": "確認の本", "id": "rev", "total_pages": 10})
    path = tmp_path / "rev"
    for index, label in enumerate(("1", "2", "3", "4"), 1):
        add_page(path, f"{index:04d}", label, TODAY)
        rendered(path, f"{index:04d}")
    (path / "review").mkdir()
    box = {"kind": "equation_latex", "box": [10, 20, 110, 70], "latex": "x", "ocr_text": "y"}
    # issues.json は本の順でなくてもよい（返すときに台帳の順に並べる）。
    app.write_json(path / "review" / "issues.json", {"pages": [
        {"page": "0003", "reasons": {"blur": 1}, "items": [{"kind": "blur", "box": None}]},
        {"page": "0001", "reasons": {"equation_latex": 1}, "items": [box]},
        {"page": "0002", "reasons": {"stale": 1}, "items": [{"kind": "stale", "box": None}]},
        {"page": "0004", "reasons": {}, "items": [], "info": [{"kind": "code_text_minor", "box": None}]},
    ]})
    app.write_json(path / "reading.json", {"sessions": [
        {"session": TODAY, "started_at": TODAY, "ended_at": "2026-12-06T08:45:20+00:00", "closed": False},
    ]})
    return library


def review_numbers(library):
    shelf = next(row for row in library.shelf()["books"] if row["id"] == "rev")
    return shelf["review"], library.close_data("rev", TODAY)["review"]


@pytest.fixture
def review_spread(review_app, tmp_path):
    path = tmp_path / "rev"
    shot = "0012"
    pages = [f"{shot}L", f"{shot}R"]
    files = [f"raw/{shot}.jpg"]
    ledger.ensure_shot(path, shot, ["L", "R"], session=TODAY)
    for page, label in zip(pages, ("viii", "ix")):
        reading = ledger.make_reading("ok", text=label, confidence=0.95, position="bottom")
        ledger.record_reading(path, shot, page[-1], "ocr", reading)
        rendered(path, page)
        files.extend([f"pages/{page}.png", f"layout/{page}.json", f"layout/ndlocr/{page}.json",
                      f"html/{page}.html", f"html/{page}.haiku.json", f"html/{page}.haiku.meta.json",
                      f"html/{page}.fallback.jpg", f"figures/{page}-fig1.jpg",
                      f"md/figures/{page}-fig1.jpg", f"refine/{page}-run-r1.jpg"])
    for name in files:
        file = path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        if not file.exists():
            file.write_bytes(b"test")
    app.write_json(path / "pages" / "pages.json", {shot: {"complete": True}, "0001": {}})
    report = path / "review" / "issues.json"
    issues = app.read_json(report, {})
    issues["pages_checked"] = ["0001", *pages]
    issues["pages"].extend({"page": page, "items": [{"kind": "blur", "box": None}]} for page in pages)
    app.write_json(report, issues)
    for page in ["0001", *pages]:
        review_app.review_decide({"book": "rev", "page": page, "decision": "later"})
    review_app.no_process = True
    return review_app, path, {"book": "rev", "shot": shot}, files


def test_review_exclude_archives_shot_and_forgets_pages(review_spread, monkeypatch):
    library, path, data, files = review_spread
    shot = data["shot"]
    pages = [{"page": "0012L", "label": "viii"}, {"page": "0012R", "label": "ix"}]
    assert [row["shot_pages"] for row in library.review("rev")["pages"] if row["shot"] == shot] == [pages, pages]
    (path / "logs").mkdir(exist_ok=True)
    app.write_json(path / "logs" / app.PENDING_FILE, {"shots": [shot, "0001"], "finalize": False})
    app.write_json(path / "logs" / app.ISSUED_FILE, {"shots": {shot: TODAY, "0001": TODAY}})
    library.no_process = False
    finalized = []
    monkeypatch.setattr(library, "processor", lambda id: SimpleNamespace(finalize=lambda: finalized.append(id)))
    decisions_path = path / "review" / "decisions.json"
    decisions = app.read_json(decisions_path, {})["pages"]

    result = library.review_exclude(data)
    assert result == {"shot": shot, "pages": pages, "archive": "_excluded/0012"}
    archive = path / result["archive"]
    for name in files:
        assert not (path / name).exists() and (archive / name).is_file()
    assert app.read_json(archive / "pages" / "pages.json", {}) == {shot: {"complete": True}}
    assert app.read_json(path / "pages" / "pages.json", {}) == {"0001": {}}
    assert shot not in ledger.load(path)["shots"]
    assert shot not in ledger.refresh_from_results(path)[0]["shots"]
    assert app.read_json(archive / "review" / "decisions.json", {}) == {
        "pages": {"0012L": decisions["0012L"], "0012R": decisions["0012R"]},
    }
    assert app.read_json(decisions_path, {})["pages"] == {"0001": decisions["0001"]}
    assert app.read_json(path / "review" / "issues.json", {})["pages_checked"] == ["0001"]
    assert [row["page"] for row in library.review("rev")["pages"]] == ["0001", "0002", "0003"]
    record = app.read_json(archive / "excluded.json", {})
    assert app.session_time(record.pop("at")) is not None
    assert record == {"shot": shot, "pages": pages}
    assert app.read_pending(path)["shots"] == ["0001"]
    assert set(app.read_issued(path)) == {"0001"}
    assert finalized == ["rev"]


def test_review_exclude_reused_number_keeps_prior_archive(review_spread, monkeypatch):
    library, path, data, _ = review_spread

    def unexpected_processor(_):
        pytest.fail("--no-process で仕上げを要求しました")

    monkeypatch.setattr(library, "processor", unexpected_processor)
    first = library.review_exclude(data)
    raw = path / "raw" / "0012.jpg"
    raw.write_bytes(b"new")
    second = library.review_exclude(data)
    assert second["archive"] != first["archive"]
    assert (path / first["archive"] / "raw" / raw.name).read_bytes() == b"test"
    assert (path / second["archive"] / "raw" / raw.name).read_bytes() == b"new"
    assert second["pages"] == [{"page": "0012", "label": None}]
    assert not (path / second["archive"] / "review" / "decisions.json").exists()


def test_review_exclude_last_shot_archives_exports_and_finishes(tmp_path):
    library = app.App(tmp_path, book="last")
    path = tmp_path / "last"
    files = ("raw/0001.jpg", "pdf/book.pdf", "pdf/book.pages.json", "md/book.md")
    for name in files:
        file = path / name
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b"test")
    result = library.review_exclude({"book": "last", "shot": "0001"})
    processor = library.processor("last")
    try:
        wait_idle(processor, done=1, failed=0)
        assert not library.finalize_pending("last")
        for name in files:
            assert not (path / name).exists()
            assert (path / result["archive"] / name).read_bytes() == b"test"
    finally:
        processor.close(5)


def test_review_exclude_http(review_spread, monkeypatch):
    library, path, data, _ = review_spread
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send
    token = re.search(rb'<meta name="scan-token" content="([^\"]+)"', send("GET", "/")[2])[1].decode()
    headers = {"X-Scan-Token": token, "Content-Type": "application/json"}
    endpoint = "/api/review/exclude"
    body = json.dumps(data)
    (path / "scan.lock").touch()
    status, _, response = send("POST", endpoint, headers=headers, body=body)
    assert status == 409 and "scan.lock" in json.loads(response)["error"]
    (path / "scan.lock").unlink()
    status, _, response = send("POST", endpoint, headers=headers, body=body)
    assert status == 200 and json.loads(response)["archive"] == "_excluded/0012"
    assert send("POST", endpoint, headers=headers, body=body)[0] == 400


@pytest.mark.parametrize(("busy", "reason"), [("reading", "読書中"), ("retake", "読書中"),
                         ("fill", "読書中"), ("processing", "裏の処理"), ("lock", "scan.lock")])
def test_review_exclude_refuses_busy_book(review_spread, busy, reason):
    library, path, data, files = review_spread
    if busy == "processing":
        library.processors["rev"] = SimpleNamespace(busy=lambda: True)
    elif busy == "lock":
        (path / "scan.lock").touch()
    else:
        library.active = SimpleNamespace(id="rev", kind=busy)
    before = ledger.load(path)
    with pytest.raises(app.Conflict, match=reason):
        library.review_exclude(data)
    assert all((path / name).is_file() for name in files)
    assert ledger.load(path) == before
    assert not (path / "_excluded").exists()
    assert (path / "scan.lock").exists() == (busy == "lock")


@pytest.mark.parametrize("shot", ["9999", "123", "0012L", "../0012", "raw/0012.jpg", "００１２", 12, None])
def test_review_exclude_rejects_missing_or_invalid_shot(review_spread, shot):
    library, path, data, files = review_spread
    with pytest.raises(ValueError, match="その撮影|4 桁"):
        library.review_exclude({**data, "shot": shot})
    assert all((path / name).is_file() for name in files)
    assert not (path / "_excluded").exists()


@pytest.mark.parametrize("failure", ["move", "ledger"])
def test_review_exclude_rolls_back_on_failure(review_spread, monkeypatch, failure):
    library, path, data, files = review_spread
    rename = Path.rename

    def fail_move(source, target):
        if source == path / "pages" / "0012R.png":
            raise OSError("move failed")
        return rename(source, target)

    def fail_ledger(*_):
        raise OSError("ledger failed")

    if failure == "move":
        monkeypatch.setattr(Path, "rename", fail_move)
    else:
        monkeypatch.setattr(ledger, "remove_shot", fail_ledger)
    shared = [path / name for name in ("ledger.json", "pages/pages.json", "review/decisions.json", "review/issues.json")]
    before = [file.read_bytes() for file in shared]
    with pytest.raises(OSError, match="failed"):
        library.review_exclude(data)
    assert [file.read_bytes() for file in shared] == before
    assert all((path / name).is_file() for name in files)
    assert not (path / "_excluded" / "0012").exists() and not (path / "scan.lock").exists()


def test_review_queue_and_decisions(review_app, tmp_path):
    library = review_app
    path = tmp_path / "rev"
    queue = library.review("rev")
    assert [row["page"] for row in queue["pages"]] == ["0001", "0002", "0003"]
    assert queue["book"] == "rev" and queue["title"] == "確認の本" and queue["done"] == 0 and queue["total"] == 3
    first = queue["pages"][0]
    assert first["label"] == "1" and first["shot"] == "0001" and first["decision"] is None
    assert first["items"][0]["box"] == [10, 20, 110, 70] and first["reasons"] == {"equation_latex": 1}
    assert first["has_html"] and first["has_image"] and not first["processing"]
    assert review_numbers(library) == (3, 3)

    assert library.review_decide({"book": "rev", "page": "0001", "decision": "ok"}) == {
        "page": "0001", "decision": "ok"}
    saved = app.read_json(path / "review" / "decisions.json", {})
    assert saved["version"] == 1 and set(saved["pages"]["0001"]) == {"decision", "at", "items_sig"}
    assert not list((path / "review").glob("*.tmp"))
    queue = library.review("rev")
    assert [row["page"] for row in queue["pages"]] == ["0002", "0003"]
    assert queue["done"] == 1 and queue["total"] == 3
    assert review_numbers(library) == (2, 2)

    # later と retake は列に残り、decision に出る。
    library.review_decide({"book": "rev", "page": "0002", "decision": "later"})
    library.review_decide({"book": "rev", "page": "0003", "decision": "retake"})
    queue = library.review("rev")
    assert [(row["page"], row["decision"]) for row in queue["pages"]] == [
        ("0002", "later"), ("0003", "retake")]
    assert review_numbers(library) == (2, 2)
    # ok から later に変えると、列に戻る。
    library.review_decide({"book": "rev", "page": "0001", "decision": "later"})
    assert [row["page"] for row in library.review("rev")["pages"]] == ["0001", "0002", "0003"]

    # ok のあとに items が変わると列に戻る。
    library.review_decide({"book": "rev", "page": "0001", "decision": "ok"})
    assert "0001" not in {row["page"] for row in library.review("rev")["pages"]}
    report = app.read_json(path / "review" / "issues.json", {})
    report["pages"][1]["items"][0]["box"] = [10, 20, 110, 80]
    app.write_json(path / "review" / "issues.json", report)
    assert "0001" in {row["page"] for row in library.review("rev")["pages"]}
    assert library.review("rev")["done"] == 0
    # items の中身（kind と box 以外）が変わっても、判定は有効のまま。
    library.review_decide({"book": "rev", "page": "0001", "decision": "ok"})
    report["pages"][1]["items"][0]["latex"] = "z"
    app.write_json(path / "review" / "issues.json", report)
    assert "0001" not in {row["page"] for row in library.review("rev")["pages"]}
    cell = next(cell for band in library.book("rev").page_map(TODAY)["bands"] for cell in band["cells"]
                if cell["number"] == 1)
    assert cell["state"] != "review" and cell["review_pages"] == []


def test_review_decide_validation(review_app, tmp_path):
    library = review_app
    for data in [
        {"book": "rev", "page": "1", "decision": "ok"},
        {"book": "rev", "page": "../0001", "decision": "ok"},
        {"book": "rev", "page": "0001X", "decision": "ok"},
        {"book": "rev", "page": 1, "decision": "ok"},
        {"book": "rev", "page": "0009", "decision": "ok"},
        {"book": "rev", "page": "0001", "decision": "skip"},
        {"book": "rev", "page": "0001", "decision": None},
        {"book": "../rev", "page": "0001", "decision": "ok"},
        {"book": "none", "page": "0001", "decision": "ok"},
        {"page": "0001", "decision": "ok"},
    ]:
        with pytest.raises(ValueError):
            library.review_decide(data)
    assert not (tmp_path / "rev" / "review" / "decisions.json").exists()
    # issues.json に対応する L / R の ID も受け付ける。
    report = app.read_json(tmp_path / "rev" / "review" / "issues.json", {})
    report["pages"].append({"page": "0005L", "reasons": {"blur": 1}, "items": [{"kind": "blur", "box": None}]})
    app.write_json(tmp_path / "rev" / "review" / "issues.json", report)
    assert library.review_decide({"book": "rev", "page": "0005L", "decision": "later"})["page"] == "0005L"


def test_review_with_broken_files(tmp_path):
    library = app.App(tmp_path, book="empty")
    assert library.review("empty") == {"book": "empty", "title": "empty", "pages": [], "done": 0, "total": 0}
    (tmp_path / "empty" / "review").mkdir()
    (tmp_path / "empty" / "review" / "decisions.json").write_text("{broken", encoding="utf-8")
    app.write_json(tmp_path / "empty" / "review" / "issues.json", {"pages": [
        {"page": "0001", "items": [{"kind": "blur", "box": None}]}]})
    assert [row["page"] for row in library.review("empty")["pages"]] == ["0001"]
    library.review_decide({"book": "empty", "page": "0001", "decision": "ok"})
    assert library.review("empty")["pages"] == []


def test_review_http_and_files(review_app, tmp_path, monkeypatch):
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    server = app.make_server(review_app, 8767)
    send = server.send
    path = tmp_path / "rev"
    token = re.search(rb'<meta name="scan-token" content="([^"]+)"', send("GET", "/")[2])[1].decode()
    index = send("GET", "/")[1]["Content-Security-Policy"]
    assert "frame-src 'self'" in index and "img-src 'self' data:" in index

    assert [row["page"] for row in json.loads(send("GET", "/api/review?book=rev")[2])["pages"]] == [
        "0001", "0002", "0003"]
    assert send("GET", "/api/review?book=" + "..%2Frev")[0] == 400
    body = json.dumps({"book": "rev", "page": "0001", "decision": "ok"})
    assert send("POST", "/api/review/decide", body=body, headers={"Content-Type": "application/json"})[0] == 403
    headers = {"X-Scan-Token": token, "Content-Type": "application/json"}
    assert send("POST", "/api/review/decide", body=body, headers={"X-Scan-Token": "x", "Content-Type": "application/json"})[0] == 403
    assert send("POST", "/api/review/decide", headers=headers, body=body)[0] == 200
    assert send("POST", "/api/review/decide", headers=headers,
                body=json.dumps({"book": "rev", "page": "0001", "decision": "no"}))[0] == 400
    assert json.loads(send("GET", "/api/review?book=rev")[2])["done"] == 1

    (path / "pages" / "0001.png").write_bytes(b"\x89PNG-data")
    (path / "html" / "0001.html").write_text("<p>再現</p>", encoding="utf-8")
    (path / "html" / "0001.fallback.jpg").write_bytes(b"\xff\xd8jpeg")
    (path / "figures").mkdir()
    (path / "figures" / "0001-fig1-abc123.jpg").write_bytes(b"\xff\xd8fig")
    (path / "figures" / "0001-fig2-abc123.svg").write_text("<svg/>", encoding="utf-8")

    status, headers, content = send("GET", "/book/rev/pages/0001.png")
    assert status == 200 and content == b"\x89PNG-data" and headers["Content-Type"] == "image/png"
    assert headers["Cache-Control"] == "no-store" and headers["X-Content-Type-Options"] == "nosniff"
    status, headers, content = send("GET", "/book/rev/html/0001.html")
    assert status == 200 and content == "<p>再現</p>".encode()
    assert headers["Content-Type"] == "text/html; charset=utf-8" and headers["X-Content-Type-Options"] == "nosniff"
    policy = headers["Content-Security-Policy"]
    assert policy == app.BOOK_HTML_CSP and "cdn.jsdelivr.net" not in policy and "frame-ancestors 'self'" in policy
    for directive in ("script-src 'self' 'unsafe-inline'", "style-src 'self' 'unsafe-inline'", "font-src 'self' data:"):
        assert directive in policy.split("; ")
    assert send("GET", "/book/rev/html/0001.fallback.jpg")[1]["Content-Type"] == "image/jpeg"
    assert send("GET", "/book/rev/figures/0001-fig1-abc123.jpg")[1]["Content-Type"] == "image/jpeg"
    status, headers, _ = send("GET", "/book/rev/figures/0001-fig2-abc123.svg")
    assert status == 200 and headers["Content-Type"] == "image/svg+xml" and "sandbox" in headers["Content-Security-Policy"]

    for url in [
        "/book/rev/pages/0009.png",  # ファイルがない
        "/book/rev/pages/..%2Fraw%2F0001.jpg", "/book/rev/pages/../0001.png", "/book/rev/pages/0001.png/x",
        "/book/rev/pages/0001.jpg", "/book/rev/pages/1.png", "/book/rev/html/0001.fallback.html",
        "/book/rev/html/0001L.html", "/book/rev/figures/0001.jpg", "/book/rev/figures/fig.jpg",
        "/book/rev/figures/0001-fig1-abc123.gif", "/book/rev/raw/0001.jpg", "/book/rev/review/issues.json",
        "/book/..%2Frev/pages/0001.png", "/book/none/pages/0001.png", "/book/rev/pages/",
        "/book/rev/pages/0001.png%00",
    ]:
        assert send("GET", url)[0] == 404, url
    assert send("POST", "/book/rev/pages/0001.png", headers={"X-Scan-Token": token, "Content-Type": "application/json"},
                body="{}")[0] == 404


def test_book_files_do_not_follow_links_out(review_app, tmp_path):
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")
    path = tmp_path / "rev"
    (path / "figures").mkdir()
    try:
        (path / "pages" / "0002.png").unlink()
        (path / "pages" / "0002.png").symlink_to(outside)
        (path / "figures" / "0001-fig1-x.png").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("シンボリックリンクを作れない")
    assert review_app.book_file("rev", "pages", "0002.png") is None
    assert review_app.book_file("rev", "figures", "0001-fig1-x.png") is None
    assert review_app.book_file("rev", "pages", "0001.png") is not None
    # フォルダごと外を指す場合も出ない。
    other = tmp_path / "other"
    other.mkdir()
    (other / "0003.png").write_bytes(b"x")
    (path / "pages" / "0003.png").unlink()
    for child in (path / "pages").iterdir():
        child.unlink()
    (path / "pages").rmdir()
    (path / "pages").symlink_to(other, target_is_directory=True)
    assert review_app.book_file("rev", "pages", "0003.png") is None


def test_book_katex_files(review_app, tmp_path, monkeypatch):
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(review_app, 8767).send
    katex = tmp_path / "rev" / "katex"
    (katex / "fonts").mkdir(parents=True)
    for name, content_type in (
        ("katex.min.js", "text/javascript; charset=utf-8"),
        ("katex.min.css", "text/css; charset=utf-8"),
        ("fonts/KaTeX_Main-Regular.woff2", "font/woff2"),
    ):
        data = name.encode()
        (katex / name).write_bytes(data)
        status, headers, body = send("GET", f"/book/rev/katex/{name}")
        assert status == 200 and body == data and headers["Content-Type"] == content_type
        assert headers["X-Content-Type-Options"] == "nosniff"
        if content_type == "font/woff2":
            assert headers["Access-Control-Allow-Origin"] == "*"
        else:
            assert "Access-Control-Allow-Origin" not in headers

    for name in ("LICENSE", "other.js", "fonts/Other.woff2", "fonts/KaTeX_Main-Regular.woff"):
        (katex / name).write_bytes(b"private")
        assert send("GET", f"/book/rev/katex/{name}")[0] == 404
    for name in ("fonts/../katex.min.js", "fonts/..%2Fkatex.min.js", "fonts%2FKaTeX_Main-Regular.woff2"):
        assert send("GET", f"/book/rev/katex/{name}")[0] == 404


# ---- 撮り直し・撮り足し（7-2、7-5 の画面） ----

def seed_shot(path, shot, level, label):
    (path / "raw").mkdir(exist_ok=True)
    capture.save_jpeg(frame(level), path / "raw" / f"{shot}.jpg")
    add_page(path, shot, label, TODAY)


def jpeg_level(path):
    return int(round(float(capture_image(path).mean())))


def capture_image(path):
    import cv2
    import numpy as np
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)


def scripted_detector(*decisions):
    # 最初の撮影の判定は、場面に入ったときに開いていたページ。
    return lambda config: app.ArmedDetector(FakeDetector(itertools.chain(
        decisions, itertools.repeat(FakeDecision("ready")))))


@pytest.fixture
def capture_app(tmp_path, fake_process, monkeypatch):
    library = app.App(tmp_path, book="one", record=False, camera_factory=camera_factory(FakeCamera()),
                      process_command=fake_process.command)
    path = tmp_path / "one"
    monkeypatch.setattr(detect, "load_config", lambda p: FakeConfig())
    monkeypatch.setattr(detect, "downscale", downscale)
    monkeypatch.setattr(pagenum, "LlmReader", LocalPageReader)
    yield library, path
    library.quit("test")
    library.shutdown()


class StubDetector:
    def __init__(self, decisions):
        self.decisions = iter(decisions)
        self.undos = 0

    def update(self, t, small):
        return next(self.decisions)

    def undo_last(self):
        self.undos += 1


def test_armed_detector_waits_for_motion():
    inner = StubDetector([
        FakeDecision("stable", capture=True), FakeDecision("stable", capture=True), FakeDecision("moving"),
        FakeDecision("stable", capture=True), FakeDecision("hand"),
    ])
    armed = app.ArmedDetector(inner)
    first = armed.update(0, None)
    assert first.capture is False and first.state == "stable" and not armed.armed
    assert armed.update(0, None).capture is False
    moving = armed.update(0, None)
    assert armed.armed and moving.state == "moving" and moving.capture is False
    assert armed.update(0, None).capture is True
    armed.undo_last()
    assert inner.undos == 1 and armed.decisions is inner.decisions
    with pytest.raises(AttributeError):
        armed.missing_attribute
    # hand でも動きとして数える。元の判定は書き換えない。
    hand = app.ArmedDetector(StubDetector([FakeDecision("hand", capture=True)]))
    assert hand.update(0, None).capture is True and hand.armed


def test_armed_detector_forget_suppressed():
    def decisions():
        return [FakeDecision("stable", capture=True), FakeDecision("stable", capture=True),
                FakeDecision("moving"), FakeDecision("stable", capture=True)]

    inner = StubDetector(decisions())
    armed = app.ArmedDetector(inner, forget_suppressed=True)
    armed.update(0, None)
    armed.update(0, None)
    assert inner.undos == 0  # 取り下げた直後には消さない
    armed.update(0, None)
    assert inner.undos == 2
    assert armed.update(0, None).capture is True and inner.undos == 2
    inner = StubDetector(decisions())
    plain = app.ArmedDetector(inner)
    for _ in range(4):
        plain.update(0, None)
    assert inner.undos == 0


def test_cover_registration_captures_cover_present_from_start():
    config = detect.Config()
    white = (235, 235, 235)
    scenes = [cover_scene(white)] * 20 + [cover_scene(patch=x) for x in (0, 20, 40, 60)] + [cover_scene(white)] * 20
    plain = run_cover(app.ArmedDetector(app.CoverDetector(config)), scenes)
    forget = run_cover(app.ArmedDetector(app.CoverDetector(config), forget_suppressed=True), scenes)
    assert sum(d.capture for d in forget) == 1
    assert sum(d.capture for d in plain) <= sum(d.capture for d in forget)


MAT = (100, 100, 100)
NAVY = (90, 20, 10)


def cover_scene(cover=None, patch=None):
    small = np.full((60, 80, 3), MAT, dtype=np.uint8)
    if cover is not None:
        small[10:50, 15:65] = cover
    if patch is not None:
        small[:, patch:patch + 20] = (20, 20, 20)
    return small


def run_cover(detector, scenes, step=0.1):
    return [detector.update(i * step, scene) for i, scene in enumerate(scenes)]


def placed_cover_scenes(cover=NAVY):
    # 何もない地 → 手が動く → 表紙が置かれて静止。
    return ([cover_scene()] * 5 + [cover_scene(patch=x) for x in (0, 20, 40, 60)]
            + [cover_scene(cover)] * 14)


def test_cover_detector_captures_dark_cover_once():
    config = detect.Config()
    scenes = placed_cover_scenes()
    # 指摘の再現: 白いページの検知器だけでは、色の濃い表紙を撮らない。
    plain = run_cover(detect.Detector(config), scenes)
    assert not any(d.capture for d in plain) and plain[-1].state == "no_book"
    cover = app.CoverDetector(config)
    decisions = run_cover(cover, scenes)
    captures = [i for i, d in enumerate(decisions) if d.capture]
    assert len(captures) == 1
    first_still = next(i for i in range(9, len(scenes)) if decisions[i].features["motion"] <= config.motion_max)
    assert (captures[0] - first_still) * 0.1 >= config.still_s - 1e-9
    assert any(d.state == "moving" for d in decisions[5:9])
    assert decisions[captures[0]].features["cover_change"] > app.COVER_CHANGE_MIN
    # Scanner が求めるキーと、撮影の取り消し・番号付けが内側を壊さない。
    assert {"motion", "hand_frac", "book_fill", "book_sides"} <= set(decisions[captures[0]].features)
    cover.bind_last("0001")
    cover.undo_last()
    # 取り消した後は、動きを見るまで同じ静止で撮り直さない。
    assert not run_cover(cover, [cover_scene(NAVY)] * 10)[-1].capture


def test_cover_detector_through_armed_wrapper_and_red_cover():
    config = detect.Config()
    armed = app.ArmedDetector(app.CoverDetector(config))
    decisions = run_cover(armed, placed_cover_scenes((20, 20, 200)))
    assert sum(d.capture for d in decisions) == 1
    # 場面に入ったときから置かれているものは、動きを見るまで撮らない。
    armed = app.ArmedDetector(app.CoverDetector(config))
    assert not any(d.capture for d in run_cover(armed, [cover_scene(NAVY)] * 20))


def test_cover_detector_ignores_unchanged_scene():
    config = detect.Config()
    scenes = [cover_scene()] * 5 + [cover_scene(patch=x) for x in (0, 20, 40, 60)] + [cover_scene()] * 14
    decisions = run_cover(app.CoverDetector(config), scenes)
    assert not any(d.capture for d in decisions)


def lift_scenes(base_cover, new_cover, small_motion=False):
    # base_cover が最初から置かれている → 持ち上げ・裏返し（大きく変わる）→ new_cover が置かれて静止。
    swing = [cover_scene((250, 250, 250))] * 2 + [cover_scene()] * 2
    if small_motion:
        swing = [cover_scene(base_cover, patch=x) for x in (0, 20)]
    return [cover_scene(base_cover)] * 5 + swing + [cover_scene(new_cover)] * 14


def gray_of(small):
    return cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)


def back_cover_scene(color):
    small = cover_scene(color)
    small[20:24, 20:60] = (color[0] + 8, color[1] + 8, color[2] + 8)  # 模様だけ少し違う
    return small


def test_cover_detector_captures_similar_back_cover_after_lift():
    config = detect.Config()
    scenes = lift_scenes(NAVY, NAVY)
    scenes[-14:] = [back_cover_scene(NAVY)] * 14
    # マットが分かっていれば、一度で裏返して置いた似た色の裏表紙も撮る。
    armed = app.ArmedDetector(app.CoverDetector(config, mat=gray_of(cover_scene())))
    decisions = run_cover(armed, scenes)
    assert sum(d.capture for d in decisions) == 1
    assert decisions[-1].features["cover_change"] < app.COVER_CHANGE_MIN
    # マットが分からないときは、持ち上げのあとの最初の静止を撮らず、候補にする。
    unaware = app.ArmedDetector(app.CoverDetector(config))
    assert not any(d.capture for d in run_cover(unaware, scenes))


def test_cover_detector_ignores_small_motion_on_same_cover():
    config = detect.Config()
    scenes = lift_scenes(NAVY, NAVY, small_motion=True)
    decisions = run_cover(app.ArmedDetector(app.CoverDetector(config)), scenes)
    assert any(d.state == "moving" for d in decisions)
    assert not any(d.capture for d in decisions)


def test_cover_detector_rebases_on_empty_mat_then_captures_next_cover():
    config = detect.Config()
    small_item = cover_scene()
    small_item[0:10, 0:20] = (20, 20, 20)  # 画面の約 4% の小さな物（基準に写っている）
    hand = cover_scene()
    hand[40:50, 40:70] = (20, 20, 20)  # 手が少し触れる
    mat = cover_scene()
    scenes = [small_item] * 5 + [hand, mat, hand] + [mat] * 14  # 物を取り除いてマットで静止
    cover = app.CoverDetector(config)
    decisions = run_cover(cover, scenes)
    assert not any(d.capture for d in decisions)
    # 基準がマットに変わったので、静止の画面との差は 0 になっている。
    assert decisions[-1].features["cover_change"] == 0.0
    assert not np.array_equal(cover._base, cv2.GaussianBlur(cv2.cvtColor(small_item, cv2.COLOR_BGR2GRAY), (5, 5), 0))
    more = [hand, mat, hand] + [cover_scene(NAVY)] * 14
    decisions = [cover.update(10 + i * 0.1, scene) for i, scene in enumerate(more)]
    assert sum(d.capture for d in decisions) == 1


def test_cover_detector_front_finds_empty_mat():
    config = detect.Config()
    cover = app.CoverDetector(config)
    decisions = run_cover(cover, placed_cover_scenes())
    assert sum(d.capture for d in decisions) == 1
    gray = cv2.GaussianBlur(cv2.cvtColor(cover_scene(), cv2.COLOR_BGR2GRAY), (5, 5), 0)
    assert cover.mat_found is not None and np.array_equal(cover.mat_found, gray)
    # 最初から本が置かれていたときは、マットを残さない。
    other = app.CoverDetector(config)
    run_cover(other, lift_scenes(NAVY, NAVY)[:-14] + [back_cover_scene(NAVY)] * 14)
    assert other.mat_found is None


def test_cover_detector_back_does_not_capture_empty_mat():
    config = detect.Config()
    mat = app.CoverDetector(config)
    run_cover(mat, placed_cover_scenes())
    # 表紙が置かれたまま始まり、持ち上げて、空のマットが still_s 以上見える。
    back = [cover_scene(NAVY)] * 5 + [cover_scene((250, 250, 250))] * 2 + [cover_scene()] * 14
    aware = app.ArmedDetector(app.CoverDetector(config, mat=mat.mat_found))
    decisions = run_cover(aware, back)
    assert not any(d.capture for d in decisions)
    # 続けて裏表紙が置かれて静止すれば、1 回撮る。
    more = [aware.update(10 + i * 0.1, scene) for i, scene in enumerate([cover_scene((20, 20, 200))] * 14)]
    assert sum(d.capture for d in more) == 1


def test_cover_detector_without_mat_does_not_capture_empty_mat_after_lift():
    config = detect.Config()
    # 最初から本がある → 持ち上げ → 空のマットで静止 → 撮らない → 表紙を置いて静止 → 撮る。
    start = [cover_scene(NAVY)] * 5 + [cover_scene((250, 250, 250))] * 2
    detector = app.ArmedDetector(app.CoverDetector(config))
    assert not any(d.capture for d in run_cover(detector, start + [cover_scene()] * 14))
    placed = [cover_scene(patch=x) for x in (0, 20, 40, 60)] + [cover_scene((20, 20, 200))] * 14
    more = [detector.update(10 + i * 0.1, scene) for i, scene in enumerate(placed)]
    assert sum(d.capture for d in more) == 1
    assert np.array_equal(detector.mat_found, gray_of(cover_scene()))
    # 空のマットに近い静止は、そのあとも撮らない。
    lifted = [cover_scene((250, 250, 250))] * 2 + [cover_scene()] * 14
    assert not any(d.capture for d in [detector.update(20 + i * 0.1, s) for i, s in enumerate(lifted)])
    # 最初の画面が空のマットなら、置かれた表紙をそのまま撮る。
    first = app.CoverDetector(config)
    assert sum(d.capture for d in run_cover(first, placed_cover_scenes())) == 1


def test_cover_detector_without_mat_does_not_capture_still_empty_mat_after_small_lift():
    config = detect.Config()
    small = cover_scene()
    small[15:45, 30:50] = NAVY  # 画面の約 12% の小さな表紙。持ち上げても差の最大は COVER_LIFT_MIN に届かない
    detector = app.ArmedDetector(app.CoverDetector(config))
    decisions = run_cover(detector, [small] * 5 + [cover_scene()] * 14)
    assert any(d.state == "moving" for d in decisions)
    assert not any(d.capture for d in decisions)
    # 続けて裏表紙が置かれて静止すれば、1 回撮る。
    placed = [cover_scene(patch=x) for x in (0, 20, 40, 60)] + [cover_scene((20, 20, 200))] * 14
    more = [detector.update(10 + i * 0.1, scene) for i, scene in enumerate(placed)]
    assert sum(d.capture for d in more) == 1


def test_register_work_folder_name_has_pid_and_sweep_goes_by_pid(register_app, monkeypatch):
    root, make = register_app
    library = make()
    long_ago = time.time() - 3600
    live, dead, legacy = (root / name for name in (".registering-111-aa", ".registering-222-bb", ".registering-cc"))
    for folder in (live, dead, legacy):
        folder.mkdir()
        os.utime(folder, (long_ago, long_ago))
    monkeypatch.setattr(app, "_pid_alive", lambda pid: pid == 111)
    app.sweep_register_folders(root)
    # 生きている pid は lock がなく古くても残す。死んだ pid は消す。古い形式は mtime で消す。
    assert live.is_dir() and not dead.exists() and not legacy.exists()
    seen = []
    real = capture.book_lock
    monkeypatch.setattr(capture, "book_lock", lambda path: (seen.append(path.name), real(path))[1])
    library.register_start({})
    assert seen and seen[0].startswith(f".registering-{os.getpid()}-")
    library.register_cancel()


def test_trash_owner_mark_is_published_atomically_and_temp_swept(register_app, monkeypatch):
    root, make = register_app
    library = make()
    other = make()
    path = make_book(root, "alpha", "アルファ")
    trash = root / ".trash"
    monkeypatch.setattr(app, "_send_to_trash", lambda p: None)
    real_write = Path.write_text
    seen = []

    def write_text(self, *args, **kwargs):
        result = real_write(self, *args, **kwargs)
        if self.name.endswith(".tmp") and ".owner-" in self.name:
            # 一時ファイルを書いた直後に、別のインスタンスが掃除する。印はまだ公開されておらず、一時ファイルは残る。
            monkeypatch.setattr(app, "_pid_alive", lambda pid: pid == os.getpid())
            other._empty_trash()
            seen.append((self.is_file(), [p.name for p in trash.iterdir() if p.name.endswith(".owner")]))
        return result

    monkeypatch.setattr(Path, "write_text", write_text)
    real_rename = Path.rename

    def rename(self, target):
        if self == path:
            marks = [p for p in trash.iterdir() if p.name.endswith(".owner")]
            assert marks and json.loads(marks[0].read_text(encoding="utf-8"))["pid"] == os.getpid()
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    result = library.book_delete({"book": "alpha", "mode": "trash"})
    monkeypatch.undo()
    assert seen == [(True, [])]
    assert not [p for p in trash.iterdir() if p.name.endswith(".tmp")]
    assert [p for p in trash.iterdir() if p.suffix == ".owner"]
    assert library.book_restore({"undo": result["undo"]}) == {"id": "alpha"}
    live = trash / ".alpha-x.owner-111.tmp"
    dead = trash / ".alpha-y.owner-222.tmp"
    for tmp in (live, dead):
        tmp.write_text("", encoding="utf-8")
    monkeypatch.setattr(app, "_pid_alive", lambda pid: pid == 111)
    monkeypatch.setattr(app, "_send_to_trash", lambda path: None)
    library._empty_trash()
    assert live.is_file() and not dead.exists()


def test_trash_owner_mark_swept_while_temp_is_partially_written(register_app, monkeypatch):
    root, make = register_app
    library = make()
    other = make()
    path = make_book(root, "alpha", "アルファ")
    trash = root / ".trash"
    monkeypatch.setattr(app, "_send_to_trash", lambda p: None)
    real_write = Path.write_text
    seen = []

    def write_text(self, data, *args, **kwargs):
        if self.name.endswith(".tmp") and ".owner-" in self.name:
            # 一時ファイルができたが中身が空の時点で、別のインスタンスが掃除する。
            real_write(self, "", *args, **kwargs)
            monkeypatch.setattr(app, "_pid_alive", lambda pid: pid == os.getpid())
            other._empty_trash()
            seen.append((self.is_file(), [p.name for p in trash.iterdir() if p.name.endswith(".owner")]))
        return real_write(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    result = library.book_delete({"book": "alpha", "mode": "trash"})
    monkeypatch.undo()
    assert seen == [(True, [])]
    assert not [p for p in trash.iterdir() if p.name.endswith(".tmp")]
    assert [p for p in trash.iterdir() if p.suffix == ".owner"]
    assert library.book_restore({"undo": result["undo"]}) == {"id": "alpha"}
    assert path.is_dir()


def test_register_remembers_mat_across_registrations(register_app, monkeypatch):
    root, make = register_app
    library = make()
    mat = gray_of(cover_scene())
    library.known_mat = mat
    seen = []
    real = app.CoverDetector

    class Spy(real):
        def __init__(self, config, inner=None, mat=None):
            seen.append(mat)
            super().__init__(config, inner, mat=mat)

    monkeypatch.setattr(app, "CoverDetector", Spy)
    library.register_start({})
    assert library.registration.mat is mat and seen and seen[-1] is mat
    library.register_cancel()


def test_cover_detector_hand_state_from_printed_skin_tones():
    config = detect.Config()

    def run(inner_states, armed):
        decisions = [FakeDecision(state, features={"motion": motion}) for state, motion in inner_states]
        cover = app.CoverDetector(config, FakeDetector(decisions, small_shape=cover_scene().shape))
        detector = app.ArmedDetector(cover) if armed else cover
        return [detector.update(i * 0.1, cover_scene(NAVY if i > 4 else None)) for i in range(len(decisions))]

    still = config.motion_max / 2
    moving = config.motion_max * 4
    # 動き → 静止 still_s で撮れる。静止中の状態は settling。
    result = run([("hand", moving)] * 3 + [("hand", still)] * 14, armed=True)
    assert sum(d.capture for d in result) == 1
    assert result[2].state == "moving" and result[3].state == "settling"
    # 最初から静止したままの hand は、ArmedDetector では撮らない。
    result = run([("hand", still)] * 20, armed=True)
    assert not any(d.capture or d.state == "moving" for d in result)


def test_cover_detector_defers_to_inner_capture():
    inner = FakeDetector(iter([FakeDecision("captured", capture=True), FakeDecision("ready")]))
    cover = app.CoverDetector(FakeConfig(), inner)
    small = cover_scene()[::8, ::8][:8, :10]
    inner.small_shape = small.shape
    assert cover.update(0, small).capture
    cover.bind_last("0001")
    cover.undo_last()
    assert inner.bindings == ["0001"] and inner.undos == 1


def test_retake_swaps_shot(capture_app, fake_process, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    seed_shot(path, "0002", 60, "24")
    app.write_json(path / "book.json", {"gutter": 0.5031})
    app.write_json(path / "raw" / "guides.json", {"0001": 0.55, "0002": 0.45})
    (path / "review").mkdir()
    app.write_json(path / "review" / "decisions.json", {
        "version": 1, "pages": {"0001": {"decision": "retake"}, "0001R": {"decision": "ok"},
                                 "0002": {"decision": "ok"}}})
    reads = []
    monkeypatch.setattr(pagenum, "_read_capture",
                        lambda book, shot, reader: reads.append((book, shot, reader)) or ([], {}, None))
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("moving"),
        FakeDecision("stable", capture=True)))
    started = library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    assert started["kind"] == "retake" and started["target"] == {"shot": "0001"}
    assert library.reading_status()["kind"] == "retake"
    wait_until(lambda: library.active is None and library.last_capture is not None)
    result = library.last_capture
    assert result["done"] and result["shot"] == "0001" and result["book"] == "one"
    assert result["pages"] == ["0001"] and "error" not in result
    assert app.read_json(path / "raw" / "guides.json", {}) == {"0001": 0.5031, "0002": 0.45}
    # 開いていたページは撮らず、動きのあとの 1 枚だけが残る。
    assert sorted(p.name for p in (path / "raw").glob("*.jpg")) == ["0001.jpg", "0002.jpg"]
    assert jpeg_level(path / "raw" / "0001.jpg") == 120
    assert jpeg_level(path / "raw" / "_retake" / "0001.jpg") == 50
    assert jpeg_level(path / "raw" / "0002.jpg") == 60
    shots = ledger.load(path)["shots"]
    assert set(shots) == {"0001", "0002"} and len(shots["0001"]["retakes"]) == 1 and shots["0001"]["sides"] == {}
    lines = [json.loads(line) for line in (path / "scan_log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["file"] for row in lines[-1]["shots"]] == ["0001.jpg"] and lines[-1]["retaken"] == ["0001.jpg"]
    assert lines[-1]["stopped_by"] == "retake" and lines[-1]["count"] == 1
    decisions = app.read_json(path / "review" / "decisions.json", {})["pages"]
    assert set(decisions) == {"0002"}
    # 最終状態まで待つ: 裏の処理が 0001 を終え、保留が消え、ページ番号の読み取りが終わる。
    processor = library.processor("one")
    wait_idle(processor, done=2, failed=0)
    wait_pending(path, gone=True)
    assert any("0001" in call[call.index("--pages") + 1].split(",") for call in fake_process.calls()
               if "--pages" in call)
    for thread in list(library.pagenum_threads):
        thread.join(5)
    assert len(reads) == 1 and reads[0][:2] == (path, "0001")
    assert library.reading_status()["result"]["done"] and library.reading_status()["phase"] == "shelf"
    # 撮り直しは「今日の」読書の回の中に置き、読み終えの前の本にしない。
    history = library.history(path)
    assert len(history) == 1 and history[0]["ended_at"] and "reading_s" in history[0]
    assert library.sessions[-1]["shots"] == 1
    # 平らな画像はぼけと判定される。警告の撮影番号も差し替えたあとの番号になる。
    assert "0001 の撮影画像にぶれがあります" in library.warnings
    assert not [text for text in library.warnings if "0002 の撮影画像" in text or "撮り直し" in text]
    # 同じ番号をもう一度撮り直すと、前の画像は別のフォルダに残る。
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active is None)
    archived = sorted((path / "raw" / "_retake").rglob("0001.jpg"))
    assert len(archived) == 2
    wait_idle(processor, done=4, failed=0)
    wait_pending(path, gone=True)


def test_retake_without_shot_changes_nothing(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    before = ledger.load(path)["shots"]
    monkeypatch.setattr(detect, "Detector", scripted_detector(FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active.scanner.frames >= 5)
    status = library.reading_status()
    assert status["armed"] is False and status["count"] == 0
    result = library.capture_stop()
    assert result["done"] is False and result["shot"] == "0001"
    assert library.active is None and jpeg_level(path / "raw" / "0001.jpg") == 50
    assert not (path / "raw" / "_retake").exists()
    assert ledger.load(path)["shots"]["0001"]["retakes"] == before["0001"]["retakes"] == []
    # 止まったあとにもう一度止めても、同じ結果が返る。
    assert library.capture_stop()["done"] is False


def test_retake_failure_restores_files(capture_app, fake_process, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    app.write_json(path / "book.json", {"gutter": 0.49})
    app.write_json(path / "raw" / "guides.json", {"0001": 0.57})
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))

    def broken(book, shot):
        library.active.gutter = 0.58
        raise OSError("disk")

    monkeypatch.setattr(ledger, "record_retake", broken)
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active is None and library.last_capture is not None)
    result = library.last_capture
    assert result["done"] is False and "撮り直しを反映できませんでした" in result["error"]
    assert library.warnings and "/" not in library.warnings[0]
    assert jpeg_level(path / "raw" / "0001.jpg") == 50
    assert jpeg_level(path / "raw" / "0002.jpg") == 120
    assert app.read_json(path / "raw" / "guides.json", {}) == {"0001": 0.57, "0002": 0.49}
    assert not list((path / "raw" / "_retake").glob("*.jpg"))
    # 台帳も差し替え前に戻る: 0001 は古いまま、0002 は単独の撮影として残り、処理される。
    shots = ledger.load(path)["shots"]
    assert set(shots) == {"0001", "0002"} and shots["0001"]["retakes"] == [] and shots["0001"]["sides"]
    wait_idle(library.processor("one"), done=1, failed=0)
    wait_pending(path, gone=True)
    assert "0002" in [page for call in fake_process.calls() if "--pages" in call
                      for page in call[call.index("--pages") + 1].split(",")]


def test_fill_places_shots_after_previous(capture_app, fake_process, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "20")
    seed_shot(path, "0002", 60, "26")
    app.write_json(path / "book.json", {"gutter": 0.5031})
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True),
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    started = library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": "0002"})
    assert started["target"] == {"after_shot": "0001", "before_shot": "0002"}
    wait_until(lambda: len(library.reading_status()["result"]["shots"]) == 2)
    assert library.reading_status()["armed"] is True
    result = library.capture_stop()
    assert result["kind"] == "fill" and result["shots"] == ["0003", "0004"] and result["done"]
    assert app.read_json(path / "raw" / "guides.json", {}) == {"0003": 0.5031, "0004": 0.5031}
    assert library.active is None and library.last_capture == result
    shots = ledger.load(path)["shots"]
    assert shots["0003"]["after"] == "0001" and shots["0004"]["after"] == "0003"
    wait_idle(library.processor("one"), failed=0)
    wait_pending(path, gone=True)
    assert shots["0003"]["session"] == shots["0004"]["session"]
    wait_until(lambda: {"0003", "0004"} <= {page for call in fake_process.calls() if "--pages" in call
                                             for page in call[call.index("--pages") + 1].split(",")})
    assert jpeg_level(path / "raw" / "0001.jpg") == 50 and (path / "raw" / "0004.jpg").is_file()
    lines = [json.loads(line) for line in (path / "scan_log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["file"] for row in lines[-1]["shots"]] == ["0003.jpg", "0004.jpg"]


class LedgerAwareDetector(FakeDetector):
    """台帳の候補（set_candidates）に入っているページを見ると same_page にする検知器（reading の経路に近い形）。"""

    def __init__(self, page):
        super().__init__(itertools.repeat(None))
        self.page = page
        self.candidates = []
        self.frame = 0
        self.captured = False

    def set_candidates(self, names):
        super().set_candidates(names)
        self.candidates = list(names)

    def update(self, t, small):
        self.frame += 1
        if self.frame <= 2:
            return FakeDecision("moving")
        if self.page in self.candidates:
            return FakeDecision("same_page", match=self.page)
        if self.captured:
            return FakeDecision("captured")
        self.captured = True
        return FakeDecision("stable", capture=True)


def test_retake_target_in_ledger_candidates_still_captures(capture_app, fake_process, monkeypatch):
    # 撮り直しの対象 S が台帳の照合の候補に入っていても、S と一致したページを撮って確認画面に戻れる。
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    seen = []

    def make(config):
        detector = app.ArmedDetector(LedgerAwareDetector("0001"))
        seen.append(detector)
        return detector

    monkeypatch.setattr(detect, "Detector", make)
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    assert library.active.scanner.mode == "batch"
    wait_until(lambda: library.active is None and library.last_capture is not None)
    result = library.last_capture
    assert result["done"] and result["pages"] == ["0001"] and "error" not in result
    assert seen[0].inner.candidates == []
    assert jpeg_level(path / "raw" / "0001.jpg") == 120
    wait_idle(library.processor("one"), failed=0)


def finalize_calls(library, monkeypatch):
    calls = []
    real = app.Processor.finalize

    def counted(self):
        calls.append(self.book)
        return real(self)

    monkeypatch.setattr(app.Processor, "finalize", counted)
    return calls


def test_retake_and_fill_request_finalize_on_closed_book(capture_app, fake_process, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    calls = finalize_calls(library, monkeypatch)
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    # 何も撮れなかったときは要求しない。
    monkeypatch.setattr(detect, "Detector", scripted_detector(FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active.scanner.frames >= 5)
    assert library.capture_stop()["done"] is False
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": None})
    wait_until(lambda: library.active.scanner.frames >= 5)
    assert library.capture_stop()["shots"] == []
    assert calls == []
    # 撮り直しが反映できたら要求し、保留にも立つ（処理は止めてある）。
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active is None and library.last_capture is not None)
    assert library.last_capture["done"] and calls == ["one"]
    wait_pending(path, finalize=True)
    # 撮り足しは、2 枚撮れても止めたとき 1 回だけ。
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True),
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": None})
    wait_until(lambda: len(library.reading_status()["result"]["shots"]) == 2)
    assert calls == ["one"]
    assert len(library.capture_stop()["shots"]) == 2
    assert calls == ["one", "one"]
    wait_pending(path, finalize=True)
    fake_process.gate.touch()
    wait_idle(library.processor("one"), failed=0)


def test_fill_requeues_improved_shots(capture_app, fake_process, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "20")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": None})
    wait_until(lambda: library.reading_status()["result"]["shots"] == ["0002"])
    processor = library.processor("one")
    wait_idle(processor, done=1, failed=0)
    before = called_pages(fake_process).count("0002")
    # スキャナーが 0002 を置き換えたことにする。撮り足しの最中の確認で入れ直される。
    scanner = library.active.scanner
    with scanner.changed:
        scanner.improved.append({"file": "0002.jpg"})
    wait_until(lambda: called_pages(fake_process).count("0002") == before + 1)
    # 止めるときにも拾う（途中で見落とした分）。
    with scanner.changed:
        scanner.improved.append({"file": "0002.jpg"})
    library.capture_stop()
    wait_idle(processor, failed=0)
    assert called_pages(fake_process).count("0002") >= before + 1


def test_capture_start_validation(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    for data in [
        {"book": "one", "kind": "reading", "shot": "0001"}, {"book": "one", "shot": "0001"},
        {"book": "one", "kind": "retake", "shot": "0009"}, {"book": "one", "kind": "retake", "shot": "1"},
        {"book": "one", "kind": "retake", "shot": "../01"}, {"book": "one", "kind": "retake", "shot": 1},
        {"book": "one", "kind": "retake"}, {"book": "../one", "kind": "retake", "shot": "0001"},
        {"book": "none", "kind": "retake", "shot": "0001"},
        {"book": "one", "kind": "fill", "after_shot": "0009", "before_shot": None},
        {"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": "x"},
        {"book": "one", "kind": "fill", "before_shot": "0001"},
    ]:
        with pytest.raises(ValueError):
            library.start_capture(data)
    assert library.active is None and not (path / "scan.lock").exists()
    with pytest.raises(ValueError):
        library.start("one", "retake")
    with pytest.raises(ValueError, match="最中ではありません"):
        library.capture_stop()
    # 読書中の本があるときは始められない。
    monkeypatch.setattr(detect, "Detector", scripted_detector())
    library.start("one", "reading")
    try:
        with pytest.raises(ValueError, match="読書中"):
            library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
        status = library.reading_status()
        assert status["kind"] == "reading" and status["armed"] is None and status["target"] is None
    finally:
        library.stop()


def test_capture_http(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send
    token = re.search(rb'<meta name="scan-token" content="([^"]+)"', send("GET", "/")[2])[1].decode()
    body = json.dumps({"book": "one", "kind": "retake", "shot": "0001"})
    assert send("POST", "/api/capture/start", body=body, headers={"Content-Type": "application/json"})[0] == 403
    assert send("POST", "/api/capture/stop", body="{}", headers={"Content-Type": "application/json"})[0] == 403
    headers = {"X-Scan-Token": token, "Content-Type": "application/json"}
    assert send("POST", "/api/capture/start", headers=headers, body=json.dumps(
        {"book": "one", "kind": "retake", "shot": "0042"}))[0] == 400
    assert send("POST", "/api/capture/stop", headers=headers, body="{}")[0] == 400
    monkeypatch.setattr(detect, "Detector", scripted_detector())
    status, _, content = send("POST", "/api/capture/start", headers=headers, body=body)
    assert status == 200 and json.loads(content)["kind"] == "retake"
    wait_until(lambda: json.loads(send("GET", "/api/reading")[2])["camera"] == "ready"
               and json.loads(send("GET", "/api/reading")[2])["phase"] == "reading")
    info = json.loads(send("GET", "/api/reading")[2])
    assert info["kind"] == "retake" and info["target"] == {"shot": "0001"} and info["armed"] is False
    assert "scanner" not in info
    assert send("POST", "/api/capture/start", headers=headers, body=body)[0] == 400
    status, _, content = send("POST", "/api/capture/stop", headers=headers, body="{}")
    assert status == 200 and json.loads(content)["done"] is False


@pytest.mark.parametrize("mode", ["reading", "batch"])
def test_reading_gutter_http(capture_app, monkeypatch, mode):
    library, path = capture_app
    metadata = {"title": "一冊目", "gutter": 0.48, "total_pages": 80}
    meta_path = path / "book.json"
    app.write_json(meta_path, metadata)
    monkeypatch.setattr(detect, "Detector", scripted_detector(FakeDecision("stable")))
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send
    token = re.search(rb'<meta name="scan-token" content="([^"]+)"', send("GET", "/")[2])[1].decode()
    headers = {"X-Scan-Token": token, "Content-Type": "application/json"}

    def post(data):
        status, _, body = send("POST", "/api/reading/gutter", headers=headers, body=json.dumps(data))
        return status, json.loads(body)

    def gutter():
        return json.loads(send("GET", "/api/reading")[2])["gutter"]

    assert gutter() is None
    assert post({"x": 0.52})[0] == 400
    started = library.start("one", mode)
    target = {"book": started["book"], "session": started["session"], "reading_id": started["reading_id"]}
    assert isinstance(target["reading_id"], str) and target["reading_id"]
    assert json.loads(send("GET", "/api/reading")[2])["reading_id"] == target["reading_id"]
    assert gutter() == 0.48
    assert library.active.scanner.guide == 0.48
    original = meta_path.read_bytes()
    for data in ({"x": 0.52},
                 {**target, "book": "two", "x": 0.52},
                 {**target, "session": "別の回", "x": 0.52},
                 {**target, "book": 1, "x": 0.52},
                 {**target, "session": None, "x": 0.52},
                 {**target, "reading_id": "別の読書", "x": 0.52},
                 {**target, "reading_id": 1, "x": 0.52},
                 {**target, "reading_id": None, "x": 0.52},
                 {"book": target["book"], "session": target["session"], "x": 0.52}):
        status, body = post(data)
        assert status == 400 and "中央線を保存しませんでした" in body["error"]
        assert meta_path.read_bytes() == original
        assert gutter() == library.active.scanner.guide == 0.48
    for data in ({}, *({"x": value} for value in (0.0499, 0.9501, True, "0.5", [], float("inf"), float("nan")))):
        assert post({**target, **data})[0] == 400
    assert app.read_json(meta_path, {}) == metadata
    for value in (0.05, 0.5031, 0.95, None):
        assert post({**target, "x": value}) == (200, {"gutter": value})
        assert gutter() == value
        assert library.active.scanner.guide == value
        assert app.read_json(meta_path, {}) == {**metadata, "gutter": value}
    library.stop()
    assert gutter() is None
    assert json.loads(send("GET", "/api/reading")[2])["reading_id"] is None

    # 同じ本を読み直すと撮影の回は同じでも、前の読書の要求は保存されない。
    restarted = library.start("one", mode)
    assert restarted["session"] == target["session"] and restarted["reading_id"] != target["reading_id"]
    before = meta_path.read_bytes()
    status, body = post({**target, "x": 0.52})
    assert status == 400 and "中央線を保存しませんでした" in body["error"]
    assert meta_path.read_bytes() == before
    assert post({**target, "reading_id": restarted["reading_id"], "x": 0.52})[0] == 200
    library.stop()

    other = path.parent / "two"
    other.mkdir()
    other_meta = other / "book.json"
    app.write_json(other_meta, {"title": "二冊目", "gutter": 0.61})
    library.start("two", mode)
    other_original = other_meta.read_bytes()
    assert post({**target, "x": 0.52})[0] == 400
    assert other_meta.read_bytes() == other_original
    assert gutter() == library.active.scanner.guide == 0.61
    library.stop()


@pytest.mark.parametrize("contents", [b'{"title": "book",', b'[]'])
def test_reading_gutter_preserves_unreadable_book(tmp_path, contents):
    library = app.App(tmp_path, book="one")
    metadata = tmp_path / "one" / "book.json"
    metadata.write_bytes(contents)
    scanner = SimpleNamespace(session=TODAY)
    library.active = app.Reading("one", "one", "reading", scanner, None, gutter=0.48)

    with pytest.raises(ValueError, match="book.json を読めないため中央線を保存できません"):
        library.set_reading_gutter({"book": "one", "session": scanner.session,
                                    "reading_id": library.active.reading_id, "x": 0.5031})

    assert metadata.read_bytes() == contents
    assert library.active.gutter == 0.48


def test_reading_strip_http(tmp_path, monkeypatch):
    library = app.App(tmp_path, book="one")
    path = tmp_path / "one"
    raw = path / "raw"
    raw.mkdir(exist_ok=True)
    for shot in ("0001", "0002", "0003", "0004"):
        (raw / f"{shot}.jpg").touch()
    scanner = SimpleNamespace(session=TODAY, shots=[{"file": "0003.jpg"}, {"file": "0004.jpg"}])
    reading = app.Reading("one", "one", "reading", scanner, None)
    missing = {"kind": "missing", "label": "p.26–27", "message": "抜け", "cause": "double_turn",
               "after_shot": "0003", "before_shot": "0001"}
    skipped = {"kind": "skipped", "label": "p.41–80", "message": "飛ばした範囲", "cause": None,
               "after_shot": "0003", "before_shot": "0002"}
    derived = {
        "pages": [
            {"shot": "0003", "page": "0003L", "label": "24", "inferred": True},
            {"shot": "0003", "page": "0003R", "label": None, "inferred": False},
            {"shot": "0001", "page": "0001", "label": "28", "inferred": False},
            {"shot": "0002", "page": "0002", "label": "28", "inferred": False},
        ],
        "missing": [missing], "skipped": [skipped],
        "duplicates": [{"shots": ["0001", "0002"]}],
        "sessions": [{"session": TODAY, "shots": ["0003"]}],
    }
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send

    def strip():
        status, _, body = send("GET", "/api/reading/strip")
        assert status == 200
        return json.loads(body)

    assert strip()["items"] == []
    library.active = reading
    with monkeypatch.context() as patch:
        patch.setattr(ledger, "load", lambda book: {"derived": derived})
        result = strip()
    first, gap, second, third, tail, pending = result["items"]
    assert result["latest"] == "0004"
    assert first == {"shot": "0003", "labels": ["24", None], "inferred": True, "session": True,
                     "duplicate": False, "v": (raw / "0003.jpg").stat().st_mtime_ns}
    assert gap == {"gap": True, **{key: missing[key] for key in ("kind", "label", "message", "cause")}}
    assert tail["gap"] and tail["kind"] == "skipped"
    assert [second["shot"], third["shot"]] == ["0001", "0002"]
    assert second["duplicate"] and third["duplicate"] and not second["session"]
    assert pending["shot"] == "0004" and pending["pending"] and pending["session"] and pending["labels"] == []

    (path / "ledger.json").write_text("{", encoding="utf-8")
    fallback = strip()["items"]
    assert [row["shot"] for row in fallback] == ["0001", "0002", "0003", "0004"]
    assert all(row["pending"] for row in fallback)


def test_raw_thumbnail_route(review_app, tmp_path, monkeypatch):
    import cv2
    import numpy as np
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(review_app, 8767).send
    raw = tmp_path / "rev" / "raw"
    raw.mkdir()
    capture.save_jpeg(np.full((900, 1600, 3), 90, dtype=np.uint8), raw / "0001.jpg")
    status, headers, content = send("GET", "/book/rev/raw/0001.jpg")
    assert status == 200 and headers["Content-Type"] == "image/jpeg" and headers["X-Content-Type-Options"] == "nosniff"
    image = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image.shape[1] == 480 and image.shape[0] == 270
    assert review_app.raw_thumbnail("rev", "0001.jpg") is review_app.raw_thumbnail("rev", "0001.jpg")
    # ファイルが変わったら作り直す。
    capture.save_jpeg(np.full((800, 800, 3), 200, dtype=np.uint8), raw / "0001.jpg")
    os.utime(raw / "0001.jpg", ns=(5_000_000_000, 5_000_000_000))
    changed = cv2.imdecode(np.frombuffer(send("GET", "/book/rev/raw/0001.jpg")[2], dtype=np.uint8), cv2.IMREAD_COLOR)
    assert changed.shape[:2] == (480, 480) and int(changed.mean()) > 150
    (raw / "0003.jpg").write_bytes(b"not a jpeg")
    for url in [
        "/book/rev/raw/0002.jpg", "/book/rev/raw/0003.jpg", "/book/rev/raw/1.jpg", "/book/rev/raw/0001.png",
        "/book/rev/raw/..%2F0001.jpg", "/book/rev/raw/../0001.jpg", "/book/rev/raw/0001.jpg/x",
        "/book/rev/raw/_retake", "/book/..%2Frev/raw/0001.jpg", "/book/none/raw/0001.jpg",
        "/book/rev/raw/0001.jpg%00",
    ]:
        assert send("GET", url)[0] == 404, url
    outside = tmp_path / "outside.jpg"
    capture.save_jpeg(np.full((10, 10, 3), 1, dtype=np.uint8), outside)
    try:
        (raw / "0004.jpg").symlink_to(outside)
    except (OSError, NotImplementedError):
        return
    assert send("GET", "/book/rev/raw/0004.jpg")[0] == 404


def test_page_map_gap_shots_and_review_spread(map_app):
    result = map_app.book("map").page_map(TODAY)
    cells = {cell["number"]: cell for band in result["bands"] if band["numbering"] == "arabic" for cell in band["cells"]}
    gap = next(gap for gap in map_app.book("map").derived["missing"])
    assert cells[2]["state"] == "gap" and cells[2]["after_shot"] == gap["after_shot"]
    assert cells[2]["before_shot"] == gap["before_shot"]
    assert cells[1]["after_shot"] is None and cells[5]["before_shot"] is None


def make_orphans(path, name):
    for folder, files in {"pages": [f"{name}L.png", f"{name}R.png", f"{name}.json"], "layout": [f"{name}L.json"],
                          "layout/ndlocr": [f"{name}L.xml"], "html": [f"{name}L.html", f"{name}L.haiku.json"],
                          "figures": [f"{name}L-fig1-abc.jpg"], "refine": [f"{name}L-run-r1.jpg"]}.items():
        (path / folder).mkdir(parents=True, exist_ok=True)
        for file in files:
            (path / folder / file).write_text("x", encoding="utf-8")


def test_purge_orphans(tmp_path):
    raw = tmp_path / "raw"
    (raw / "_retake").mkdir(parents=True)
    (raw / "0001.jpg").touch()
    (raw / "_retake" / "0002.jpg").touch()
    make_orphans(tmp_path, "0001")
    make_orphans(tmp_path, "0002")
    (tmp_path / "pages" / "pages.json").write_text("{}", encoding="utf-8")
    (tmp_path / "review").mkdir()
    (tmp_path / "review" / "decisions.json").write_text(
        json.dumps({"pages": {"0001L": "ok", "0002L": "ok", "0002R": "ok"}}), encoding="utf-8")
    assert app.purge_orphans(tmp_path) == ["0002", "0002L", "0002R"]
    left = sorted(path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_file())
    assert all("0002" not in name or name.startswith("raw/_retake") for name in left)
    assert sum("0001" in name for name in left) == 10 and "pages/pages.json" in left
    assert json.loads((tmp_path / "review" / "decisions.json").read_text(encoding="utf-8")) == {
        "pages": {"0001L": "ok"}}
    assert app.purge_orphans(tmp_path) == []


def test_feed_discards_cancelled_shots(tmp_path):
    library = app.App(tmp_path, book="one")
    path = tmp_path / "one"
    (path / "raw").mkdir(exist_ok=True)
    for name in ("0001", "0002"):
        (path / "raw" / f"{name}.jpg").touch()
        make_orphans(path, name)
    scanner = SimpleNamespace(shots=[{"file": "0001.jpg"}, {"file": "0002.jpg"}])
    reading = app.Reading("one", "one", "reading", scanner, None)
    library.processor("one").enqueue = lambda shots: None
    library.feed(reading)
    # 取り消し: raw から消えた 0002 の成果物がすぐ消える。
    (path / "raw" / "0002.jpg").unlink()
    scanner.shots = [{"file": "0001.jpg"}]
    library.feed(reading)
    assert not (path / "pages" / "0002L.png").exists() and (path / "pages" / "0001L.png").exists()


def test_discard_waits_for_running_batch(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    (tmp_path / "one" / "raw").mkdir(parents=True)
    path = tmp_path / "one"
    (path / "raw" / "0001.jpg").touch()
    make_orphans(path, "0002")
    processor, _ = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001", "0002"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    processor.enqueue(["0003"])
    processor.discard(["0002", "0003"])
    assert processor.status()["queued"] == []
    # 実行中のバッチが出す成果物のため、終わるまで消さない。
    assert (path / "pages" / "0002L.png").exists()
    fake_process.gate.touch()
    wait_until(lambda: not (path / "pages" / "0002L.png").exists())
    assert processor.close(5) == NOTHING_LEFT
    # 実行中でなければすぐ消える。
    make_orphans(path, "0004")
    processor.discard(["0004"])
    assert not (path / "pages" / "0004L.png").exists()


def test_feed_requeues_improved(tmp_path):
    library = app.App(tmp_path, book="one")
    path = tmp_path / "one"
    (path / "raw").mkdir(exist_ok=True)
    for name in ("0001", "0002"):
        (path / "raw" / f"{name}.jpg").touch()
    queued = []
    library.processor("one").enqueue = queued.append
    scanner = SimpleNamespace(shots=[{"file": "0002.jpg"}], improved=[], retaken=[])
    # 0001 は前の回の撮影（今の回の shots にない）。
    reading = app.Reading("one", "one", "reading", scanner, None, fed={"0002.jpg"}, gutter=0.56)
    guides = {"0001": 0.45, "0002": 0.48}
    app.write_json(path / "raw" / "guides.json", guides)
    library.feed(reading)
    assert queued == []
    scanner.improved = [{"file": "0001.jpg"}]
    library.feed(reading)
    library.feed(reading)
    scanner.improved.append({"file": "0002.jpg"})
    library.feed(reading)
    assert queued == [["0001"], ["0002"]]
    assert app.read_json(path / "raw" / "guides.json", {}) == guides


def test_close_counts_unfinished_finalize(tmp_path, fake_process, monkeypatch):
    # 待っている仕上げ。
    monkeypatch.setenv("FAKE_MODE", "sleep")
    processor, _ = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001"])
    wait_until(lambda: processor.status()["step"] == "ocr")
    processor.finalize()
    assert processor.close(0.3) == {"shots": 1, "finalize": True}
    # 実行中の全体のジョブを止めた。
    processor, _ = make_processor(tmp_path, fake_process)
    processor.finalize()
    wait_until(lambda: processor.status()["running"])
    assert processor.close(0.3) == {"shots": 0, "finalize": True}


def test_pending_finalize_lifecycle(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "sleep")
    library = app.App(tmp_path, book="one", process_command=fake_process.command)
    path = tmp_path / "one"
    library.processor("one").finalize()
    wait_until(lambda: library.processing("one")["running"])
    library.close_processors(0.3)
    pending = path / "logs" / "app_pending.json"
    data = json.loads(pending.read_text(encoding="utf-8"))
    assert data["finalize"] is True and data["at"]
    assert any("one の PDF と Markdown の仕上げが終わらないまま終了しました" in row for row in library.warnings)
    assert library.shelf()["books"][0]["finalize_pending"] is True
    assert library.processing_summary()["one"]["finalize_pending"] is True
    # 読書の開始で finalize が入り、成功すると消える。
    monkeypatch.setenv("FAKE_MODE", "ok")
    library = app.App(tmp_path, book="one", record=False, camera_factory=camera_factory(FakeCamera()),
                      process_command=fake_process.command)
    monkeypatch.setattr(detect, "load_config", lambda p: FakeConfig())
    monkeypatch.setattr(detect, "Detector", lambda c: FakeDetector(itertools.repeat(FakeDecision("ready"))))
    monkeypatch.setattr(detect, "downscale", downscale)
    monkeypatch.setattr(pagenum, "LlmReader", LocalPageReader)
    try:
        library.start("one", "reading")
        wait_until(lambda: not pending.exists())
        assert library.processing("one")["done_batches"] == 1
        assert "--pages" not in fake_process.calls()[-1]
    finally:
        library.stop(allow_idle=True)
        library.quit("test")
        library.shutdown()


def test_purge_orphans_keeps_everything_without_raw(tmp_path):
    make_orphans(tmp_path, "0001")
    before = sorted(path for path in tmp_path.rglob("*") if path.is_file())
    assert app.purge_orphans(tmp_path) == []
    (tmp_path / "raw").mkdir()
    assert app.purge_orphans(tmp_path) == []
    (tmp_path / "raw" / "_retake").mkdir()
    (tmp_path / "raw" / "notes.txt").touch()
    assert app.purge_orphans(tmp_path) == []
    assert sorted(path for path in tmp_path.rglob("*") if path.is_file()) == sorted(
        before + [tmp_path / "raw" / "notes.txt"])


def test_build_command_hyphen_book_id(tmp_path):
    import process

    command = REAL_BUILD_COMMAND("-example", tmp_path, ["0001", "0002"])
    assert "--book=-example" in command and f"--books-dir={tmp_path}" in command
    assert "--pages=0001,0002" in command and "--book" not in command
    args = process.parse_args(command[command.index("--book=-example"):])
    assert args.book == "-example" and args.pages and args.no_export
    whole = REAL_BUILD_COMMAND("-example", tmp_path)
    assert process.parse_args(whole[whole.index("--book=-example"):]).book == "-example"


def make_raw(path, *names):
    (path / "raw").mkdir(parents=True, exist_ok=True)
    for name in names:
        (path / "raw" / f"{name}.jpg").write_bytes(scan.jpeg_bytes(np.zeros((8, 8, 3), np.uint8), 90))


def read_pending_file(path):
    return json.loads((path / "logs" / "app_pending.json").read_text(encoding="utf-8"))


def test_pending_shots_after_late_failure(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "fail_late")
    path = tmp_path / "one"
    make_raw(path, "0001", "0002")
    processor, warnings = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001", "0002", "0003"])
    wait_idle(processor, failed=1)
    wait_until(lambda: (path / "logs" / "app_pending.json").exists())
    data = read_pending_file(path)
    # raw にない 0003 は入れない。
    assert data["shots"] == ["0001", "0002"] and data["finalize"] is False and data["at"]
    processor.close(5)
    # 成功したバッチの撮影は外れ、空になればファイルが消える。
    monkeypatch.setenv("FAKE_MODE", "ok")
    processor, _ = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001"])
    wait_idle(processor, done=1)
    wait_until(lambda: read_pending_file(path)["shots"] == ["0002"])
    processor.enqueue(["0002"])
    wait_until(lambda: not (path / "logs" / "app_pending.json").exists())
    processor.close(5)


def test_pending_shots_kept_on_terminate_and_resumed(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "sleep_late")
    library = app.App(tmp_path, book="one", process_command=fake_process.command)
    path = tmp_path / "one"
    make_raw(path, "0001", "0002", "0003")
    processor = library.processor("one")
    processor.enqueue(["0001", "0002"])
    wait_until(lambda: processor.status()["step"] == "ledger")
    processor.enqueue(["0003"])
    library.close_processors(0.3)
    pending = path / "logs" / "app_pending.json"
    assert read_pending_file(path)["shots"] == ["0001", "0002", "0003"]
    assert any("3 枚分残りました" in row for row in library.warnings)
    item = library.shelf()["books"][0]
    assert item["pending_shots"] == 3 and item["finalize_pending"] is False
    # 新しい App の読書の開始で enqueue され、成功で外れる。
    monkeypatch.setenv("FAKE_MODE", "ok")
    library = app.App(tmp_path, book="one", record=False, camera_factory=camera_factory(FakeCamera()),
                      process_command=fake_process.command)
    monkeypatch.setattr(detect, "load_config", lambda p: FakeConfig())
    monkeypatch.setattr(detect, "Detector", lambda c: FakeDetector(itertools.repeat(FakeDecision("ready"))))
    monkeypatch.setattr(detect, "downscale", downscale)
    monkeypatch.setattr(pagenum, "LlmReader", LocalPageReader)
    try:
        library.start("one", "reading")
        wait_until(lambda: not pending.exists())
        assert library.processing("one")["done_batches"] >= 1
        assert fake_process.calls()[-1][-3:] == ["--pages", "0001,0002,0003", "--no-export"]
    finally:
        library.quit("test")
        library.shutdown()


def test_pending_reads_old_form(tmp_path):
    path = tmp_path / "one"
    (path / "logs").mkdir(parents=True)
    (path / "logs" / "app_pending.json").write_text(
        json.dumps({"finalize": True, "at": "2026-01-01T00:00:00+09:00"}), encoding="utf-8")
    assert app.read_pending(path) == {"finalize": True, "shots": []}
    library = app.App(tmp_path, book="one")
    assert library.finalize_pending("one") is True and library.pending_shots("one") == []


def pending_now(path):
    file = path / "logs" / "app_pending.json"
    return read_pending_file(path) if file.exists() else None


def test_pending_written_before_start_for_batch_and_finalize(tmp_path, fake_process, monkeypatch):
    # 始める前に書く: 実行中（プロセスごと落ちても）に shots と finalize が残っている。
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    path = tmp_path / "one"
    make_raw(path, "0001", "0002")
    processor, _ = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    assert pending_now(path)["shots"] == ["0001"] and pending_now(path)["finalize"] is False
    processor.finalize()
    assert pending_now(path)["finalize"] is True
    fake_process.gate.touch()
    wait_idle(processor, done=2)
    wait_until(lambda: pending_now(path) is None)
    processor.close(5)


def test_pending_finalize_kept_on_failure_and_cleared_on_success(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "fail")
    path = tmp_path / "one"
    make_raw(path, "0005")
    processor, _ = make_processor(tmp_path, fake_process)
    processor.finalize()
    wait_idle(processor, failed=1)
    assert pending_now(path)["finalize"] is True and pending_now(path)["shots"] == []
    assert processor.close(5) == NOTHING_LEFT
    assert read_pending_file(path)["finalize"] is True
    # 成功すると finalize だけ外れ、待っている撮影は残る。
    monkeypatch.setenv("FAKE_MODE", "ok")
    app.Processor("one", tmp_path).update_pending(add=["0005"])
    processor, _ = make_processor(tmp_path, fake_process)
    processor.finalize()
    wait_idle(processor, done=1)
    wait_until(lambda: pending_now(path) == {**read_pending_file(path), "finalize": False, "shots": ["0005"]})
    processor.close(5)


def test_pending_finalize_kept_on_oserror_and_no_summary(tmp_path):
    path = tmp_path / "one"
    path.mkdir()
    for name, command in (
            ("oserror", lambda book, books_dir, pages=None: ["/nonexistent/definitely-missing"]),
            ("nosummary", lambda book, books_dir, pages=None: [sys.executable, "-c", "print('x')"])):
        warnings = []
        processor = app.Processor("one", tmp_path, command=command, warn=warnings.append)
        processor.finalize()
        wait_idle(processor, failed=1)
        assert pending_now(path)["finalize"] is True, name
        assert len(warnings) == 1
        processor.close(5)
        assert read_pending_file(path)["finalize"] is True


def test_pending_finalize_kept_when_terminated_or_waiting(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "sleep")
    path = tmp_path / "one"
    path.mkdir()
    processor, _ = make_processor(tmp_path, fake_process)
    processor.finalize()
    wait_until(lambda: processor.status()["running"])
    assert processor.close(0.3) == {"shots": 0, "finalize": True}
    assert read_pending_file(path)["finalize"] is True


def test_pending_batch_oserror_and_no_summary_keep_shots(tmp_path):
    path = tmp_path / "one"
    make_raw(path, "0001", "0002")
    for command in (lambda book, books_dir, pages=None: ["/nonexistent/definitely-missing"],
                    lambda book, books_dir, pages=None: [sys.executable, "-c", "print('x')"]):
        processor = app.Processor("one", tmp_path, command=command, warn=lambda message: None)
        processor.enqueue(["0001", "0002"])
        wait_idle(processor, failed=1)
        assert read_pending_file(path)["shots"] == ["0001", "0002"]
        processor.close(5)


def test_pending_batch_success_removes_only_its_shots(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    path = tmp_path / "one"
    make_raw(path, "0001", "0002", "0003")
    processor, _ = make_processor(tmp_path, fake_process)
    processor.update_pending(add=["0003"], finalize=True)
    processor.enqueue(["0001"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    processor.enqueue(["0002"])
    fake_process.gate.touch()
    wait_idle(processor, done=2)
    # 別に待っていた 0003 と finalize は残る。
    wait_pending(path, shots=["0003"], finalize=True)
    processor.close(5)


def test_pending_discard_removes_shot(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    monkeypatch.setenv("FAKE_MODE", "fail_late")
    path = tmp_path / "one"
    make_raw(path, "0001", "0002")
    processor, _ = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001", "0002"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    assert read_pending_file(path)["shots"] == ["0001", "0002"]
    (path / "raw" / "0002.jpg").unlink()
    processor.discard(["0002"])
    assert read_pending_file(path)["shots"] == ["0001"]
    fake_process.gate.touch()
    wait_idle(processor, failed=1)
    assert read_pending_file(path)["shots"] == ["0001"]
    processor.close(5)
    # 待ち行列の撮影の取り消しは、新しい記録に入らない。
    processor = app.Processor("one", tmp_path, command=fake_process.command)
    processor.update_pending(add=["0001"])
    processor.discard(["0001"])
    assert pending_now(path) is None


def test_finalize_requested_during_run_survives_success(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    path = tmp_path / "one"
    path.mkdir()
    processor, _ = make_processor(tmp_path, fake_process)
    processor.finalize()
    wait_until(lambda: processor.status()["running"] and len(fake_process.calls()) == 1)
    processor.finalize()  # A の実行中に B を要求
    assert processor.finalize_requested == 2
    fake_process.gate.touch()
    wait_idle(processor, done=2)
    assert len(fake_process.calls()) == 2 and processor.finalize_done == 2
    wait_pending(path, gone=True)
    processor.close(5)


def test_finalize_pending_stays_after_first_success_until_second_runs(tmp_path, fake_process, monkeypatch):
    # A が成功した直後（B はまだ走っていない）の記録を、B の開始を止めて確かめる。
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    path = tmp_path / "one"
    path.mkdir()
    processor, _ = make_processor(tmp_path, fake_process)
    processor.finalize()
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    processor.finalize()
    seen = []
    original = processor.update_pending

    def spy(*args, **kwargs):
        original(*args, **kwargs)
        if kwargs.get("finalize") is not None or args:
            seen.append((kwargs.get("finalize"), read_pending_file(path)["finalize"]
                         if (path / "logs" / "app_pending.json").exists() else None))

    processor.update_pending = spy
    fake_process.gate.touch()
    wait_idle(processor, done=2)
    # A の成功の書き込みは finalize=True のまま、B の成功で消える。
    assert (True, True) in seen and seen[-1] == (False, None)
    processor.close(5)


def test_finalize_and_worker_completion_interleaved(tmp_path, fake_process, monkeypatch):
    # finalize() の公開（full=True）と記録の間にワーカーが仕上げを取り、完了しても、成功済みが保留に戻らない。
    monkeypatch.setenv("FAKE_MODE", "ok")
    path = tmp_path / "one"
    path.mkdir()
    processor, _ = make_processor(tmp_path, fake_process)
    original = processor.update_pending
    inside = threading.Event()
    release = threading.Event()

    def slow(*args, **kwargs):
        if kwargs.get("finalize") is True and not inside.is_set():
            inside.set()
            release.wait(5)  # 記録の途中で止める（ロックを持ったまま）
        return original(*args, **kwargs)

    processor.update_pending = slow
    caller = threading.Thread(target=processor.finalize)
    caller.start()
    assert inside.wait(5)
    # ワーカーは full を見るはずだが、ロックが解けるまで取れない。
    time.sleep(0.2)
    assert not fake_process.calls()
    release.set()
    caller.join(5)
    wait_idle(processor, done=1)
    wait_pending(path, gone=True)
    assert processor.finalize_done == processor.finalize_requested == 1
    processor.close(5)


def test_shelf_pending_shots_excludes_running_and_queued(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    library = app.App(tmp_path, book="one", process_command=fake_process.command)
    path = tmp_path / "one"
    make_raw(path, "0001", "0002", "0003", "0004")
    processor = library.processor("one")
    processor.update_pending(add=["0004"])  # 中断で残った分
    processor.enqueue(["0001", "0002"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    processor.enqueue(["0003"])
    assert library.pending_shots("one") == ["0001", "0002", "0004"]  # 待ち行列の分は始めるまで記録されない
    assert library.interrupted_shots("one") == ["0004"]
    assert library.shelf()["books"][0]["pending_shots"] == 1
    fake_process.gate.touch()
    wait_idle(processor, done=2)
    assert library.shelf()["books"][0]["pending_shots"] == 1
    processor.close(5)


def test_update_pending_oserror_warns_and_keeps_going(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "ok")
    make_raw(tmp_path / "one", "0001")

    def broken(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(app, "write_json", broken)
    processor, warnings = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001"])
    wait_idle(processor, done=1)
    assert processor.status()["failed_batches"] == 0 and len(warnings) >= 1
    assert all(w.startswith(("app_pending.json に書けませんでした", "app_issues.json に書けませんでした"))
               for w in warnings)
    processor.close(5)


# ---- 撮り直し・撮り足し・保留の見直し（失敗・中断・鍵・終了） ----

def called_pages(fake_process):
    return [page for call in fake_process.calls() if "--pages" in call
            for page in call[call.index("--pages") + 1].split(",")]


def test_retake_ledger_restored_when_remove_shot_fails(capture_app, fake_process, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))

    def broken(book, shot):
        raise OSError("disk")

    # record_retake のあとの台帳の失敗でも、S の履歴・読み取りは差し替え前に戻る。
    monkeypatch.setattr(ledger, "remove_shot", broken)
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active is None and library.last_capture is not None)
    assert library.last_capture["done"] is False
    assert jpeg_level(path / "raw" / "0001.jpg") == 50 and jpeg_level(path / "raw" / "0002.jpg") == 120
    shots = ledger.load(path)["shots"]
    assert shots["0001"]["retakes"] == [] and shots["0001"]["sides"] and "0002" in shots
    wait_idle(library.processor("one"), failed=0)
    wait_pending(path, gone=True)
    assert "0002" in called_pages(fake_process)


def test_retake_new_shot_is_held_before_swap(capture_app, monkeypatch):
    # 差し替えの前にアプリが終わった場合: N は単独の撮影として台帳と保留に残り、S は古いまま。
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    monkeypatch.setattr(app.App, "_finish_retake", lambda self, reading: None)
    library.processors["one"] = app.Processor("one", path.parent, command=lambda *a: ["false"], warn=lambda m: None)
    library.processors["one"].closing = True  # 裏の処理は動かさない（保留だけ見る）
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active is None and library.last_capture is not None)
    assert jpeg_level(path / "raw" / "0001.jpg") == 50 and jpeg_level(path / "raw" / "0002.jpg") == 120
    shots = ledger.load(path)["shots"]
    assert set(shots) == {"0001", "0002"} and shots["0001"]["retakes"] == []
    assert read_pending_file(path)["shots"] == ["0002"]
    # 次に開いたアプリは、N を中断で残った撮影として見つける。
    second = app.App(path.parent, book="one")
    assert second.pending_shots("one") == ["0002"] and second.interrupted_shots("one") == ["0002"]


def test_retake_success_drops_new_shot_from_pending(capture_app, fake_process, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active is None and library.last_capture is not None)
    assert library.last_capture["done"]
    # 処理を止めている間: 保留は S だけ（N は S になった）。
    wait_pending(path, shots=["0001"])
    assert "0002" not in ledger.load(path)["shots"]
    fake_process.gate.touch()
    wait_idle(library.processor("one"), done=2, failed=0)
    wait_pending(path, gone=True)


def test_fill_set_after_failure_is_retried_at_stop(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "20")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))
    real = ledger.set_afters
    calls = []

    def flaky(book, afters):
        calls.append(sorted(afters))
        if len(calls) == 1:
            raise OSError("disk")
        return real(book, afters)

    monkeypatch.setattr(ledger, "set_afters", flaky)
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": None})
    wait_until(lambda: library.reading_status()["result"]["shots"] == ["0002"])
    result = library.capture_stop()
    assert result["done"] and result["shots"] == ["0002"]
    assert calls == [["0002"], ["0002"]] and ledger.load(path)["shots"]["0002"]["after"] == "0001"
    assert not [text for text in library.warnings if "並んでいない" in text]
    wait_idle(library.processor("one"), failed=0)


def test_fill_set_after_keeps_failing_warns_and_continues(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "20")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))

    def broken(book, afters):
        raise RuntimeError("台帳が壊れています")

    monkeypatch.setattr(ledger, "set_afters", broken)
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": None})
    wait_until(lambda: library.reading_status()["result"]["shots"] == ["0002"])
    result = library.capture_stop()
    assert result["done"] and library.active is None
    assert any("0002 は本の順に並んでいない可能性" in text for text in library.warnings)
    wait_idle(library.processor("one"), failed=0)


def test_capture_stop_races_with_auto_stop_stops_once(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    stopped = []
    original = library._stop_locked

    def counted(reason, allow_idle, timeout):
        result = original(reason, allow_idle, timeout)
        stopped.append(reason)
        return result

    library._stop_locked = counted
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    results = []
    workers = [threading.Thread(target=lambda: results.append(library.capture_stop()), daemon=True)
               for _ in range(3)]
    wait_until(lambda: library.active is not None and library.active.finishing)
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(15)
        assert not worker.is_alive()
    wait_until(lambda: library.active is None)
    assert len(stopped) == 1 and len(results) == 3 and all(row["done"] for row in results)
    lines = (path / "scan_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and jpeg_level(path / "raw" / "0001.jpg") == 120


def test_wait_pagenum_is_bounded_and_warns(tmp_path):
    library = app.App(tmp_path, book="one")
    release = threading.Event()
    thread = threading.Thread(target=lambda: release.wait(10), daemon=True)
    thread.start()
    library.pagenum_threads.append(thread)
    started = time.monotonic()
    library._wait_pagenum(0.2)
    assert time.monotonic() - started < 3
    assert library.warnings == ["撮り直した見開きのページ番号の読み取りが終わっていません。"
                                "処理のあとで確かめられます（process.py の後処理で台帳を確かめ直します）"]
    release.set()
    thread.join(5)
    library._wait_pagenum(0.2)
    assert len(library.warnings) == 1 and library.pagenum_threads == []


def test_shutdown_waits_for_retake_page_number_reading(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    started, release = threading.Event(), threading.Event()

    def slow(book, shot, reader):
        started.set()
        release.wait(10)
        return [], {}, None

    monkeypatch.setattr(pagenum, "_read_capture", slow)
    monkeypatch.setattr(app, "PAGENUM_JOIN_TIMEOUT", 0.3)
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active is None and library.last_capture is not None)
    assert started.wait(5)
    library.quit("test")
    began = time.monotonic()
    library.shutdown()
    assert time.monotonic() - began < 5
    assert any("ページ番号の読み取りが終わっていません" in text for text in library.warnings)
    release.set()
    for thread in list(library.pagenum_threads):
        thread.join(5)


def test_shutdown_warns_when_capture_stop_unfinished(tmp_path):
    library = app.App(tmp_path, book="one")
    library.active = SimpleNamespace(kind="retake")

    def stop(reason, *, allow_idle=False, timeout=None):
        raise RuntimeError(app._SAVE_UNFINISHED)

    library.stop = stop
    library.quit("interrupt")
    library.shutdown()
    assert any("撮り直し・撮り足しの途中で終了しました" in text for text in library.warnings)


def test_purge_orphans_and_forget_decisions_share_the_decisions_lock(tmp_path):
    path = tmp_path / "one"
    make_raw(path, "0001")
    make_orphans(path, "0002")
    (path / "review").mkdir()
    app.write_json(path / "review" / "decisions.json",
                   {"version": 1, "pages": {"0002L": {"decision": "ok"}, "0001L": {"decision": "ok"}}})
    library = app.App(tmp_path, book="one")
    processor = library.processor("one")
    assert processor.decisions_lock is library.decisions_lock
    done = threading.Event()
    with library.decisions_lock:
        worker = threading.Thread(target=lambda: (processor._purge(), done.set()), daemon=True)
        worker.start()
        assert not done.wait(0.3)
        assert set(app.read_json(path / "review" / "decisions.json", {})["pages"]) == {"0002L", "0001L"}
    assert done.wait(5)
    assert set(app.read_json(path / "review" / "decisions.json", {})["pages"]) == {"0001L"}
    forgot = threading.Event()
    with library.decisions_lock:
        worker = threading.Thread(target=lambda: (library._forget_decisions(path, "0001"), forgot.set()), daemon=True)
        worker.start()
        assert not forgot.wait(0.3)
    assert forgot.wait(5)
    assert app.read_json(path / "review" / "decisions.json", {})["pages"] == {}


def test_review_processing_uses_in_flight(review_app):
    library = review_app
    before = {page["page"]: page["processing"] for page in library.review("rev")["pages"]}
    assert before["0003"] is False
    seen = []

    class Fake:
        def in_flight(self):
            seen.append(True)
            return {"0003"}

    library.processors["rev"] = Fake()
    after = {page["page"]: page["processing"] for page in library.review("rev")["pages"]}
    assert seen and after["0003"] is True and after["0001"] is before["0001"]


def test_interrupted_shots_reads_in_flight_and_pending_under_one_lock(tmp_path, fake_process):
    # 取得の途中で別スレッドがバッチを始めようとしても、鍵で待たされ、結果に入らない。
    library = app.App(tmp_path, book="one", process_command=fake_process.command)
    path = tmp_path / "one"
    make_raw(path, "0001", "0002")
    processor = library.processor("one")
    started = threading.Event()
    blocked = []

    def start_batch():
        started.set()
        with processor.changed:
            processor.batch = ["0001"]
            processor.running = True
            processor.update_pending(add=["0001"])

    worker = threading.Thread(target=start_batch, daemon=True)
    real = app.read_pending

    def hooked(book_dir):
        if not worker.is_alive() and not started.is_set():
            worker.start()
            assert started.wait(5)
            worker.join(0.3)
            blocked.append(worker.is_alive())
        return real(book_dir)

    app.read_pending, original = hooked, app.read_pending
    try:
        assert library.interrupted_shots("one") == []
    finally:
        app.read_pending = original
    worker.join(5)
    assert blocked == [True]
    # バッチが始まったあとは、保留にあっても中断には数えない。
    assert read_pending_file(path)["shots"] == ["0001"] and library.interrupted_shots("one") == []
    processor.running = False
    processor.batch = []
    assert library.interrupted_shots("one") == ["0001"]


def test_stale_page_number_reading_is_discarded(tmp_path, monkeypatch):
    library = app.App(tmp_path, book="one")
    path = tmp_path / "one"
    gate, started = threading.Event(), threading.Event()
    recorded = []

    def read(book, shot, reader):
        if not recorded and not started.is_set():
            started.set()
            gate.wait(10)
            return ["L"], {"L": "old"}, None
        return ["R"], {"R": "new"}, None

    monkeypatch.setattr(pagenum, "LlmReader", lambda **kwargs: None)
    monkeypatch.setattr(pagenum, "_read_capture", read)
    monkeypatch.setattr(pagenum, "_record_capture",
                        lambda book, shot, sides, readings, session=None: recorded.append(readings))
    library.retake_generation[("one", "0001")] = 1
    first = threading.Thread(target=library._read_page_numbers, args=(path, "0001", 1))
    first.start()
    assert started.wait(5)
    library.retake_generation[("one", "0001")] = 2
    library._read_page_numbers(path, "0001", 2)
    gate.set()
    first.join(5)
    assert recorded == [{"R": "new"}]
    # 世代が同じなら書かれる。
    library._read_page_numbers(path, "0001", 2)
    assert recorded == [{"R": "new"}, {"R": "new"}]


# ---- レビュー指摘の見直し（撮り足しの置き場所、判定の版、裏の処理をしない起動など） ----

def fill_two(library, path, monkeypatch, *, before="0002"):
    """0001 と 0002 のあいだに 2 枚（0003、0004）を撮り足して止める。"""
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True),
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": before})
    wait_until(lambda: len(library.reading_status()["result"]["shots"]) == 2)
    return library.capture_stop()


def book_shot_order(path):
    order = [row["shot"] for row in ledger.load(path)["derived"]["pages"]]
    return [shot for index, shot in enumerate(order) if shot not in order[:index]]


@pytest.mark.parametrize("explicit", [False, True])
def test_fill_between_two_shots_keeps_book_order(capture_app, monkeypatch, explicit):
    # 次の見開き 0002 が 0001 の後ろと明示されていても、撮り足し 0003、0004 は 0002 の前に並ぶ。
    library, path = capture_app
    seed_shot(path, "0001", 50, "20")
    seed_shot(path, "0002", 60, "26")
    if explicit:
        ledger.set_after(path, "0002", "0001")
    result = fill_two(library, path, monkeypatch)
    assert result["shots"] == ["0003", "0004"]
    for shot in result["shots"]:
        add_page(path, shot, None, TODAY)
    shots = ledger.load(path)["shots"]
    assert shots["0003"]["after"] == "0001" and shots["0004"]["after"] == "0003"
    assert shots["0002"]["after"] == ("0004" if explicit else None)
    assert book_shot_order(path) == ["0001", "0003", "0004", "0002"]
    wait_idle(library.processor("one"), failed=0)


def test_fill_anchor_failure_writes_nothing_and_is_retried(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "20")
    seed_shot(path, "0002", 60, "26")
    ledger.set_after(path, "0002", "0001")
    real = ledger.set_afters
    calls = []

    def flaky(book, afters):
        calls.append(dict(afters))
        # 0003 の置き場所と 0002 の付け替えは 1 回の更新。1 回目は丸ごと失敗する。
        if len(calls) == 1:
            raise OSError("disk")
        return real(book, afters)

    monkeypatch.setattr(ledger, "set_afters", flaky)
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": "0002"})
    wait_until(lambda: library.reading_status()["result"]["shots"] == ["0003"])
    # 失敗した更新は何も書かない: 0003 は置かれず、0002 は 0001 の後ろのまま（同じ after が並ばない）。
    assert calls == [{"0003": "0001", "0002": "0003"}]
    shots = ledger.load(path)["shots"]
    assert shots["0003"]["after"] is None and shots["0002"]["after"] == "0001"
    result = library.capture_stop()
    assert result["done"]
    shots = ledger.load(path)["shots"]
    assert shots["0003"]["after"] == "0001" and shots["0002"]["after"] == "0003"
    assert not [text for text in library.warnings if "並んでいない" in text]
    wait_idle(library.processor("one"), failed=0)


def test_fill_ensure_shot_failure_is_retried_at_stop(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "20")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))
    real = ledger.ensure_shot
    state = {"failed": False}

    def flaky(book, shot, sides, *, session=None):
        # アプリの登録（_register_and_place）の 1 回目だけ失敗させる（ページ番号の記録などは通す）。
        if (shot == "0002" and not state["failed"]
                and any(info.function == "_register_and_place" for info in inspect.stack())):
            state["failed"] = True
            raise OSError("disk")
        return real(book, shot, sides, session=session)

    monkeypatch.setattr(ledger, "ensure_shot", flaky)
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": None})
    wait_until(lambda: library.reading_status()["result"]["shots"] == ["0002"])
    # 初回の登録に失敗した（スキャナーの登録とは別に、アプリの登録）。止めるときの再試行で置き場所が付く。
    assert any("0002 を台帳に置けませんでした" in text for text in library.warnings)
    assert ledger.load(path)["shots"].get("0002", {}).get("after") is None
    result = library.capture_stop()
    assert result["done"] and result["shots"] == ["0002"]
    shots = ledger.load(path)["shots"]
    assert shots["0002"]["after"] == "0001" and shots["0002"]["session"]
    assert not [text for text in library.warnings if "並んでいない" in text]
    wait_idle(library.processor("one"), failed=0)


def test_stop_expected_skips_a_newer_reading(capture_app, monkeypatch):
    # 撮り直し A が自動で止まり終わったあとに撮り足し B が始まっていたら、B は止めず A の結果を返す。
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    first = library.active
    wait_until(lambda: library.active is None and first.final is not None)
    monkeypatch.setattr(detect, "Detector", scripted_detector())
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": None})
    second = library.active
    assert second is not first
    assert library.stop("button", timeout=5, expected=first) is None
    assert library.active is second
    result = library._capture_stop(first)
    assert library.active is second and result["kind"] == "retake" and result["done"] and result["book"] == "one"
    assert library.capture_stop()["kind"] == "fill" and library.active is None


def test_no_process_never_builds_a_processor(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "Processor", lambda *a, **k: pytest.fail("Processor を作ってはいけません"))
    library = app.App(tmp_path, book="one", record=False, camera_factory=camera_factory(FakeCamera()),
                      no_process=True)
    path = tmp_path / "one"
    monkeypatch.setattr(detect, "load_config", lambda p: FakeConfig())
    monkeypatch.setattr(detect, "downscale", downscale)
    monkeypatch.setattr(detect, "Detector", lambda config: FakeDetector(itertools.chain(
        [FakeDecision("stable", capture=True)], itertools.repeat(FakeDecision("ready")))))
    library.start("one", "reading")
    wait_until(lambda: (path / "raw" / "0001.jpg").is_file())
    result = library.stop("button", timeout=30)
    # 保留も作らず、本を閉じても仕上げを頼まない。
    assert not (path / "logs" / "app_pending.json").exists()
    library.close_done("one", result["session"])
    assert library.processors == {} and library.processing("one") is None
    assert library.processing_summary() == {} and library.finalize_pending("one") is False
    assert library.shelf()["books"][0]["processing"] is None
    library.quit("test")
    library.shutdown()


def test_no_process_option_is_parsed():
    assert app.parse_args(["--no-process"]).no_process is True
    assert app.parse_args([]).no_process is False


def test_update_pending_returns_whether_it_wrote(tmp_path, monkeypatch):
    make_raw(tmp_path / "one", "0001")
    processor = app.Processor("one", tmp_path, command=lambda *a: ["false"], warn=lambda m: None)
    assert processor.update_pending(add=["0001"]) is True
    assert read_pending_file(tmp_path / "one")["shots"] == ["0001"]
    assert processor.update_pending(remove=["0001"]) is True

    def broken(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(app, "write_json", broken)
    assert processor.update_pending(add=["0001"]) is False


def test_retake_pending_write_failure_keeps_old_image(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.processors["one"] = app.Processor("one", path.parent, command=lambda *a: ["false"],
                                              warn=library.warnings.append)
    library.processors["one"].closing = True
    monkeypatch.setattr(app.Processor, "update_pending", lambda self, **kw: False)
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    wait_until(lambda: library.active is None and library.last_capture is not None)
    result = library.last_capture
    assert result["done"] is False and "raw/0002.jpg" in result["error"] and "保留" in result["error"]
    assert jpeg_level(path / "raw" / "0001.jpg") == 50 and jpeg_level(path / "raw" / "0002.jpg") == 120
    assert not (path / "raw" / "_retake").exists()
    assert ledger.load(path)["shots"]["0001"]["retakes"] == []
    assert any("raw/0002.jpg" in text for text in library.warnings)


def retake_review_book(tmp_path):
    library = app.App(tmp_path)
    library.create({"title": "撮り直しの本", "id": "rt", "total_pages": 10})
    path = tmp_path / "rt"
    for index, label in enumerate(("1", "2"), 1):
        add_page(path, f"{index:04d}", label, TODAY)
        rendered(path, f"{index:04d}")
    (path / "review").mkdir()
    app.write_json(path / "review" / "issues.json", {"pages": [
        {"page": "0001", "reasons": {"blur": 1}, "items": [{"kind": "blur", "box": None}]},
        {"page": "0002", "reasons": {"blur": 1}, "items": [{"kind": "blur", "box": None}]},
    ]})
    return library, path


def mark_issued(path, shot, at):
    """確認一覧までの処理が成功した記録（Processor が書くもの）を置く。"""
    app.write_json(path / "logs" / "app_issues.json", {"shots": {shot: at}})


def test_review_blocks_retaken_page_until_new_outputs(tmp_path):
    library, path = retake_review_book(tmp_path)
    (path / "logs").mkdir(exist_ok=True)
    assert {row["page"]: row["can_decide"] for row in library.review("rt")["pages"]} == {"0001": True, "0002": True}
    ledger.record_retake(path, "0001")
    # 撮り直しより古い成果物しかない: 0001 だけ判定できない（ほかのページは続けられる）。
    now = time.time()
    for name in ("0001", "0002"):
        os.utime(path / "pages" / f"{name}.png", (now - 100, now - 100))
        os.utime(path / "html" / f"{name}.html", (now - 100, now - 100))
    assert {row["page"]: row["can_decide"] for row in library.review("rt")["pages"]} == {"0001": False, "0002": True}
    with pytest.raises(app.Conflict, match="撮り直したページ"):
        library.review_decide({"book": "rt", "page": "0001", "decision": "ok"})
    assert not (path / "review" / "decisions.json").exists()
    assert library.review_decide({"book": "rt", "page": "0002", "decision": "ok"})["decision"] == "ok"
    # png だけ新しくても、html が古ければ待つ。
    os.utime(path / "pages" / "0001.png", (now + 100, now + 100))
    assert library.review("rt")["pages"][0]["can_decide"] is False
    os.utime(path / "html" / "0001.html", (now + 100, now + 100))
    # 成果物が新しくても、確認一覧までの処理が撮り直しのあとに成功した記録がなければ待つ。
    assert library.review("rt")["pages"][0]["can_decide"] is False
    mark_issued(path, "0001", "2000-01-01T00:00:00+00:00")
    assert library.review("rt")["pages"][0]["can_decide"] is False
    mark_issued(path, "0001", app.timestamp())
    assert library.review("rt")["pages"][0]["can_decide"] is True
    assert library.review_decide({"book": "rt", "page": "0001", "decision": "later"})["decision"] == "later"


def test_review_retaken_page_needs_issues_step_to_succeed(tmp_path, fake_process, monkeypatch):
    library, path = retake_review_book(tmp_path)
    ledger.record_retake(path, "0001")
    now = time.time()
    # 新しい png と html はできているが、確認一覧（issues）の前で処理が止まった。
    for name in ("0001", "0002"):
        os.utime(path / "pages" / f"{name}.png", (now + 100, now + 100))
        os.utime(path / "html" / f"{name}.html", (now + 100, now + 100))
    (path / "raw").mkdir(exist_ok=True)
    (path / "raw" / "0001.jpg").write_bytes(b"x")
    processor = app.Processor("rt", tmp_path, command=fake_process.command)
    library.processors["rt"] = processor
    monkeypatch.setenv("FAKE_MODE", "fail_late")
    processor.enqueue(["0001"])
    wait_idle(processor, done=0, failed=1)
    assert {row["page"]: row["can_decide"] for row in library.review("rt")["pages"]} == {"0001": False, "0002": True}
    with pytest.raises(app.Conflict, match="撮り直したページ"):
        library.review_decide({"book": "rt", "page": "0001", "decision": "ok"})
    assert not (path / "review" / "decisions.json").exists()
    # 処理をやり直して成功したら判定できる。
    monkeypatch.setenv("FAKE_MODE", "ok")
    processor.enqueue(["0001"])
    wait_idle(processor, done=1, failed=1)
    assert library.review("rt")["pages"][0]["can_decide"] is True
    assert library.review_decide({"book": "rt", "page": "0001", "decision": "ok"})["decision"] == "ok"
    processor.close(5)


def test_review_resumes_after_full_job_following_failed_batch(tmp_path, fake_process, monkeypatch):
    library, path = retake_review_book(tmp_path)
    ledger.record_retake(path, "0001")
    now = time.time()
    for name in ("0001", "0002"):
        os.utime(path / "pages" / f"{name}.png", (now + 100, now + 100))
        os.utime(path / "html" / f"{name}.html", (now + 100, now + 100))
    (path / "raw").mkdir(exist_ok=True)
    (path / "raw" / "0001.jpg").write_bytes(b"x")
    processor = app.Processor("rt", tmp_path, command=fake_process.command)
    library.processors["rt"] = processor
    monkeypatch.setenv("FAKE_MODE", "fail_late")
    processor.enqueue(["0001"])
    wait_idle(processor, done=0, failed=1)
    with pytest.raises(app.Conflict, match="撮り直したページ"):
        library.review_decide({"book": "rt", "page": "0001", "decision": "ok"})
    monkeypatch.setenv("FAKE_MODE", "ok")
    processor.finalize()
    wait_idle(processor, done=1, failed=1)
    assert library.review("rt")["pages"][0]["can_decide"] is True
    assert library.review_decide({"book": "rt", "page": "0001", "decision": "ok"})["decision"] == "ok"
    processor.close(5)


def test_review_decide_does_not_save_stale_decision_across_retake_swap(capture_app, monkeypatch):
    library, path = capture_app
    seed_shot(path, "0001", 50, "22")
    (path / "review").mkdir()
    app.write_json(path / "review" / "issues.json", {"pages": [
        {"page": "0001", "reasons": {"blur": 1}, "items": [{"kind": "blur", "box": None}]}]})
    monkeypatch.setattr(pagenum, "_read_capture", lambda book, shot, reader: ([], {}, None))
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("moving"),
        FakeDecision("stable", capture=True)))
    checked, go = threading.Event(), threading.Event()
    real = app.App._decidable

    def paused(*args, **kwargs):
        result = real(*args, **kwargs)
        checked.set()
        go.wait(10)
        return result

    monkeypatch.setattr(app.App, "_decidable", staticmethod(paused))
    outcome = []

    def decide():
        try:
            outcome.append(library.review_decide({"book": "one", "page": "0001", "decision": "ok"}))
        except Exception as exc:
            outcome.append(exc)

    worker = threading.Thread(target=decide, daemon=True)
    worker.start()
    assert checked.wait(5)
    # 判定の確認と保存のあいだに撮り直しの差し替えが来る。差し替えは判定の保存が終わるまで待たされる。
    library.start_capture({"book": "one", "kind": "retake", "shot": "0001"})
    time.sleep(0.5)
    assert library.last_capture is None and not ledger.load(path)["shots"]["0001"]["retakes"]
    go.set()
    worker.join(10)
    wait_until(lambda: library.active is None and library.last_capture is not None)
    assert library.last_capture["done"] and len(ledger.load(path)["shots"]["0001"]["retakes"]) == 1
    assert isinstance(outcome[0], dict)
    # 古い判定は差し替えのあとに消えている。
    assert app.read_json(path / "review" / "decisions.json", {}).get("pages", {}) == {}
    wait_idle(library.processor("one"), failed=0)


def test_review_blocks_page_in_flight(tmp_path):
    library, path = retake_review_book(tmp_path)

    class Fake:
        def in_flight(self):
            return {"0001"}

    library.processors["rt"] = Fake()
    assert {row["page"]: row["can_decide"] for row in library.review("rt")["pages"]} == {"0001": False, "0002": True}
    with pytest.raises(app.Conflict):
        library.review_decide({"book": "rt", "page": "0001", "decision": "ok"})


def test_review_decide_rejects_changed_items(review_app, tmp_path):
    library = review_app
    path = tmp_path / "rev"
    page = next(row for row in library.review("rev")["pages"] if row["page"] == "0001")
    assert page["items_sig"] == app.items_signature(page["items"])
    # 画面が見ている間に、裏の処理が指摘を入れ替えた。
    report = app.read_json(path / "review" / "issues.json", {})
    report["pages"][1]["items"] = [{"kind": "equation_latex", "box": [1, 2, 3, 4]}]
    app.write_json(path / "review" / "issues.json", report)
    with pytest.raises(app.Conflict, match="確認の内容が変わりました。再読み込みします"):
        library.review_decide({"book": "rev", "page": "0001", "decision": "ok", "items_sig": page["items_sig"]})
    assert not (path / "review" / "decisions.json").exists()
    fresh = next(row for row in library.review("rev")["pages"] if row["page"] == "0001")
    assert fresh["items_sig"] != page["items_sig"]
    library.review_decide({"book": "rev", "page": "0001", "decision": "ok", "items_sig": fresh["items_sig"]})
    assert app.read_json(path / "review" / "decisions.json", {})["pages"]["0001"]["items_sig"] == fresh["items_sig"]


def test_review_conflicts_are_409_over_http(review_app, monkeypatch):
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    server = app.make_server(review_app, 8767)
    token = re.search(rb'<meta name="scan-token" content="([^"]+)"', server.send("GET", "/")[2])[1].decode()
    headers = {"X-Scan-Token": token, "Content-Type": "application/json"}
    body = json.dumps({"book": "rev", "page": "0001", "decision": "ok", "items_sig": "old"})
    status, _, data = server.send("POST", "/api/review/decide", headers=headers, body=body)
    assert status == 409 and "確認の内容が変わりました" in json.loads(data)["error"]
    pages = json.loads(server.send("GET", "/api/review?book=rev")[2])["pages"]
    assert all("items_sig" in row and row["can_decide"] is True for row in pages)
    # 検証の誤りは今までどおり 400。
    bad = json.dumps({"book": "rev", "page": "x", "decision": "ok"})
    assert server.send("POST", "/api/review/decide", headers=headers, body=bad)[0] == 400


def test_app_js_guards():
    # 画面の部品は JS なので、サーバーと取り決めた要所だけ文字列で確かめる。
    source = (Path(app.__file__).parent / "app_ui" / "app.js").read_text(encoding="utf-8")
    assert "items_sig: page.items_sig" in source and "error.status === 409" in source
    assert "page.can_decide === false" in source
    assert "here.extra?.kind === status.kind" in source and "here.extra.shot === target.shot" in source
    assert "await stopCapture();" in source
    assert source.count('request("/api/capture/stop"') == 1


def test_no_process_sends_no_page_bands(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(pagenum, "LlmReader", lambda *a, **k: calls.append("LlmReader") or pytest.fail("LlmReader"))
    try:
        import llm
        monkeypatch.setattr(llm, "call_json", lambda *a, **k: calls.append("call_json") or pytest.fail("call_json"))
    except ImportError:
        pass
    reads = []
    real = pagenum._read_capture
    monkeypatch.setattr(pagenum, "_read_capture", lambda book, shot, reader: reads.append(reader) or real(book, shot, reader))
    library = app.App(tmp_path, book="one", record=False, camera_factory=camera_factory(FakeCamera()),
                      no_process=True)
    path = tmp_path / "one"
    monkeypatch.setattr(detect, "load_config", lambda p: FakeConfig())
    monkeypatch.setattr(detect, "downscale", downscale)
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start("one", "reading")
    wait_until(lambda: (path / "raw" / "0001.jpg").is_file())
    result = library.stop("button", timeout=30)
    library.close_done("one", result["session"])
    assert "0001" in ledger.load(path)["shots"]
    # 撮り直しと撮り足し
    seed_shot(path, "0002", 60, "24")
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "retake", "shot": "0002"})
    wait_until(lambda: library.active is None and library.last_capture is not None)
    # 撮り足し（fill）も、何も送らない読み取り役で撮る。
    monkeypatch.setattr(detect, "Detector", scripted_detector(
        FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True)))
    library.start_capture({"book": "one", "kind": "fill", "after_shot": "0001", "before_shot": None})
    fill_reader = library.active.scanner.pagenum_reader
    wait_until(lambda: len(library.reading_status()["result"]["shots"]) == 1)
    fill = library.capture_stop()
    assert isinstance(fill_reader, app.NoSendReader)
    assert fill["kind"] == "fill" and len(fill["shots"]) == 1 and fill["shots"][0] in ledger.load(path)["shots"]
    library.shutdown()
    assert calls == [] and all(isinstance(r, app.NoSendReader) for r in reads)
    assert reads and not any(w == app.SCANNER_UNAVAILABLE_WARNING for w in library.warnings)
    library.quit("test")


# ---- 表紙で本を登録する、本の詳細、削除 ----

import bookinfo  # noqa: E402

ISBN_FOR_TEST = "9784297130596"
NDL_BOOK = {"title": "入門 Python", "author": "山田 太郎", "publisher": "技術出版", "total_pages": 245,
            "isbn": ISBN_FOR_TEST, "source": "ndl"}
COVER_SCRIPT = (FakeDecision("stable", capture=True), FakeDecision("moving"), FakeDecision("stable", capture=True))


def plain_detector(*decisions):
    # 登録の撮影は、この検知器を ArmedDetector で包んで使う。
    return lambda config: FakeDetector(itertools.chain(decisions, itertools.repeat(FakeDecision("ready"))))


def gated_back_detector(gate):
    """表紙の段は普通に撮り、裏表紙の段の検知器は gate が開くまで最初の判定を返さない。"""
    made = []

    def factory(config):
        made.append(1)
        number = len(made)

        def decisions():
            if number >= 2:
                gate.wait(30)
            yield from COVER_SCRIPT
            while True:
                yield FakeDecision("ready")
        return FakeDetector(decisions())
    return factory


def fail_call(name):
    raise AssertionError(f"{name} を呼ぶはずがない")


@pytest.fixture
def register_app(tmp_path, monkeypatch):
    monkeypatch.setattr(detect, "load_config", lambda p: FakeConfig())
    monkeypatch.setattr(detect, "downscale", downscale)
    monkeypatch.setattr(detect, "Detector", plain_detector(*COVER_SCRIPT))
    monkeypatch.setattr(bookinfo, "read_isbn", lambda image: None)
    monkeypatch.setattr(bookinfo, "lookup_ndl", lambda isbn, **kw: fail_call("NDL"))
    monkeypatch.setattr(bookinfo, "read_cover", lambda *a, **kw: fail_call("Haiku"))
    # 実際の OS のごみ箱は使わない（ごみ箱を確かめるテストは自分で差し替える）。
    monkeypatch.setattr(app, "_send_to_trash", lambda path: shutil_rmtree(path))
    libraries = []

    def make(known_mat=True, **kwargs):
        library = app.App(tmp_path, record=False, camera_factory=camera_factory(FakeCamera()), **kwargs)
        if known_mat:
            # 空のマットは覚えてある（登録は front から始まる）。覚える段は、known_mat=False で通す。
            library.known_mat = np.full((8, 10), 100, dtype=np.uint8)
        libraries.append(library)
        return library

    yield tmp_path, make
    for library in libraries:
        library.quit("test")
        library.shutdown()


def stage(library):
    return library.register_status()["stage"]


def wait_stage(library, name):
    wait_until(lambda: stage(library) == name)
    return library.register_status()


def cover_photo(size=(400, 565), angle=0, center=(500, 355)):
    image = np.full((750, 1000, 3), 24, dtype=np.uint8)
    w, h = size
    x, y = center[0] - w // 2, center[1] - h // 2
    cv2.rectangle(image, (x, y), (x + w - 1, y + h - 1), (236, 236, 236), -1)
    for offset in (h // 10, h // 4, h // 3, h // 2):
        cv2.rectangle(image, (x + w // 4, y + offset), (x + 3 * w // 4, y + offset + 12), (45, 45, 45), -1)
    if angle:
        rotation = cv2.getRotationMatrix2D(center, angle, 1)
        image = cv2.warpAffine(image, rotation, (1000, 750), borderValue=(24, 24, 24))
    image[-45:, :] = 110
    return image


@pytest.mark.parametrize(("size", "angle"), [
    ((400, 565), 6),
    ((280, 400), 60),
    ((280, 400), -60),
    ((320, 400), 60),
    ((320, 400), -60),
])
def test_crop_cover_straightens_rotated_cover(size, angle):
    image = cv2.resize(cover_photo(size=size, angle=angle), (1600, 1200))
    cropped, method = app._crop_cover_with_method(image)
    assert method == "quad"
    h, w = cropped.shape[:2]
    assert w / h == pytest.approx(size[0] / size[1], rel=0.03)
    marker_row = round(h * 0.11)
    assert cropped[marker_row, w // 2].mean() < 70
    assert cropped[h - 1 - marker_row, w // 2].mean() >= 225
    for y in (0, h - 10):
        for x in (0, w - 10):
            assert cropped[y:y + 10, x:x + 10].mean() >= 225


def test_crop_cover_turns_landscape_cover_to_portrait():
    image = cv2.resize(cover_photo(size=(420, 350)), (1600, 1200))
    cropped, method = app._crop_cover_with_method(image)
    assert method == "quad"
    h, w = cropped.shape[:2]
    assert w <= h and w / h == pytest.approx(350 / 420, rel=0.03)
    # 上側にあった帯は、90° 回ると左か右に移る。
    marker_col = round(w * 0.11)
    dark, light = sorted((cropped[h // 2, marker_col].mean(), cropped[h // 2, w - 1 - marker_col].mean()))
    assert dark < 70 and light >= 225
    for y in (0, h - 10):
        for x in (0, w - 10):
            assert cropped[y:y + 10, x:x + 10].mean() >= 225


def test_crop_cover_accepts_cover_that_fills_fifteen_percent():
    cropped, method = app._crop_cover_with_method(cover_photo(size=(280, 400)))
    assert method == "quad"
    assert cropped.shape[0] == pytest.approx(400, abs=10)
    assert cropped.shape[1] == pytest.approx(280, abs=10)


def test_crop_cover_falls_back_to_box_when_cover_reaches_edge():
    image = cover_photo(size=(280, 400), center=(75, 355))
    cropped, method = app._crop_cover_with_method(image)
    assert method == "box"
    assert cropped.shape[0] < image.shape[0] and cropped.shape[1] < image.shape[1]


def test_crop_cover_keeps_empty_mat():
    image = np.full((750, 1000, 3), 24, dtype=np.uint8)
    cropped, method = app._crop_cover_with_method(image)
    assert method == "full" and cropped is image


def test_recrop_cover_keeps_first_original(tmp_path):
    cover = tmp_path / "cover"
    cover.mkdir()
    front = cover / "front.jpg"
    original = cover / "original" / front.name
    original_bytes = scan.jpeg_bytes(cover_photo(angle=6), 92)
    front.write_bytes(original_bytes)

    assert app.recrop_cover(tmp_path) == {"front": "quad"}
    assert original.read_bytes() == original_bytes
    assert capture_image(front).shape[0] < 750
    cropped = front.read_bytes()
    assert app.recrop_cover(tmp_path) == {"front": "quad"}
    assert front.read_bytes() == cropped and original.read_bytes() == original_bytes


@pytest.mark.parametrize("retry_original", [False, True])
def test_register_with_barcode_and_ndl(register_app, monkeypatch, retry_original):
    root, make = register_app
    library = make()
    gate = threading.Event()  # 裏表紙の撮影を止めて、表紙だけが取れた状態を確かめる
    monkeypatch.setattr(detect, "Detector", gated_back_detector(gate))
    full_shape = frame(120).shape
    if retry_original:
        monkeypatch.setattr(library, "_crop_cover", lambda image: image[4:-4, 4:-4])
    barcode_shapes = []

    def read_isbn(image):
        barcode_shapes.append(image.shape)
        return ISBN_FOR_TEST if image.shape == full_shape else None

    monkeypatch.setattr(bookinfo, "read_isbn", read_isbn)
    looked = []
    monkeypatch.setattr(bookinfo, "lookup_ndl", lambda isbn, **kw: looked.append(isbn) or dict(NDL_BOOK))
    started = library.register_start({})
    assert started["stage"] == "front" and started["mode"] == "new"
    work = next(root.glob(".register-*"))
    assert (work / "scan.lock").exists()
    # 撮影中は、読書も 2 つ目の登録も始められず、映像は /preview.jpg の元（scanner.preview）にある。
    with pytest.raises(ValueError, match="読書中|登録"):
        library.register_start({})
    wait_stage(library, "back")
    assert library.register_image("front") and library.register_image("back") is None
    assert capture_image(work / "cover" / "original" / "front.jpg").shape == full_shape
    gate.set()
    status = wait_stage(library, "done")
    assert status["result"]["id"] == date_id_today() and not list(root.glob(".register-*"))
    assert looked == [ISBN_FOR_TEST]
    assert barcode_shapes == ([(56, 72, 3), full_shape] if retry_original else [full_shape])
    path = root / status["result"]["id"]
    meta = app.read_json(path / "book.json", {})
    assert meta["title"] == "入門 Python" and meta["isbn"] == ISBN_FOR_TEST and meta["total_pages"] == 245
    assert meta["metadata_source"] == "ndl" and meta["uncertain"] == [] and meta["cover"]["front"] == "cover/front.jpg"
    assert capture_image(path / "cover" / "front.jpg") is not None and (path / "cover" / "back.jpg").is_file()
    for side in ("front", "back"):
        assert capture_image(path / "cover" / "original" / f"{side}.jpg").shape == full_shape
    assert library.active is None and not (path / "scan.lock").exists()
    item = library.shelf()["books"][0]
    assert item["id"] == path.name and item["author"] == "山田 太郎" and item["isbn"] == ISBN_FOR_TEST
    assert item["cover"].startswith(f"/api/cover?book={path.name}&side=front")
    assert library.book(path.name).total == 245
    assert library.cover_image(path.name, "front") and library.cover_image(path.name, "back", 32)
    # 同じ日にもう 1 冊登録すると -2 になる。
    library.register_start({})
    assert wait_stage(library, "done")["result"]["id"] == date_id_today() + "-2"


def date_id_today():
    return app.date_id()


def test_register_keeps_mat_found_in_front_stage(register_app, monkeypatch):
    # 表紙の段の検知器が、撮れた時点で分かったマットを返したら、次の登録のために覚える。
    root, make = register_app
    library = make()
    marker = np.zeros((4, 5), dtype=np.uint8)
    gate = threading.Event()  # 裏表紙の撮影を止めて、back の状態でマットを確かめる
    monkeypatch.setattr(detect, "Detector", gated_back_detector(gate))

    class MatSpy(app.CoverDetector):
        def update(self, t, small):
            decision = super().update(t, small)
            if decision.capture:
                self.mat_found = marker
            return decision

    monkeypatch.setattr(app, "CoverDetector", MatSpy)
    library.register_start({})
    try:
        wait_stage(library, "back")
        assert library.known_mat is marker
    finally:
        gate.set()
    library.register_cancel()


def mat_scenes(still=20):
    return [cover_scene(patch=x) for x in (0, 20, 40)] + [cover_scene()] * still


def test_mat_detector_captures_still_mat_once():
    config = detect.Config()
    detector = app.MatDetector(config)
    decisions = run_cover(detector, mat_scenes())
    assert not any(d.capture for d in decisions[:4])
    assert any(d.state == "moving" for d in decisions[:3])
    captures = [i for i, d in enumerate(decisions) if d.capture]
    assert len(captures) == 1 and decisions[captures[0]].state == "captured"
    assert (captures[0] - 3) * 0.1 >= config.still_s - 1e-9
    assert detector.mat_found is not None and detector.mat_found.shape == cover_scene().shape[:2]
    assert np.array_equal(detector.mat_found, gray_of(cover_scene()))
    detector.bind_last("0001")
    detector.undo_last()
    assert detector.mat_found is not None


def test_mat_detector_waits_while_moving_and_when_dark():
    config = detect.Config()
    moving = run_cover(app.MatDetector(config), [cover_scene(patch=x) for x in (0, 20, 40, 60) * 8])
    assert not any(d.capture for d in moving)
    detector = app.MatDetector(config)
    dark = run_cover(detector, [np.zeros((60, 80, 3), dtype=np.uint8)] * 30)
    assert all(d.state == "dark" for d in dark) or not any(d.capture for d in dark)
    assert not any(d.capture for d in dark) and detector.mat_found is None


def test_mat_detector_does_not_remember_book_placed_from_start():
    config = detect.Config()
    # 模様のある（一様でない）最初の画面が静止していても撮らない。
    detector = app.MatDetector(config)
    decisions = run_cover(detector, [cover_scene(NAVY)] * 40)
    assert not any(d.capture for d in decisions) and detector.mat_found is None
    # 動いて止まったら撮る（本をどけた空のマット）。
    scenes = [cover_scene(NAVY)] * 5 + [cover_scene(patch=x) for x in (0, 20, 40)] + [cover_scene()] * 20
    decisions = run_cover(detector, scenes)
    assert sum(d.capture for d in decisions) == 1
    assert np.array_equal(detector.mat_found, gray_of(cover_scene()))


def test_mat_detector_captures_uniform_first_screen_by_stillness():
    config = detect.Config()
    detector = app.MatDetector(config)
    decisions = run_cover(detector, [cover_scene()] * 20)
    assert sum(d.capture for d in decisions) == 1
    assert np.array_equal(detector.mat_found, gray_of(cover_scene()))


def test_mat_detector_ignores_inner_capture():
    inner = FakeDetector(itertools.repeat(FakeDecision("captured", capture=True)), small_shape=cover_scene().shape)
    detector = app.MatDetector(FakeConfig(), inner)
    assert not detector.update(0, cover_scene()).capture


def test_manual_trigger_captures_once_on_request():
    inner = FakeDetector(itertools.repeat(FakeDecision("ready")), small_shape=cover_scene().shape)
    trigger = app.ManualTrigger(inner)
    assert not trigger.update(0, cover_scene()).capture
    trigger.request()
    shot = trigger.update(0.1, cover_scene())
    assert shot.capture and shot.state == "captured"
    assert not trigger.update(0.2, cover_scene()).capture
    # 手で撮った撮影は、内側に知らせず、取り消しも内側へ渡さない。
    trigger.bind_last("0001")
    trigger.undo_last()
    assert inner.bindings == [] and inner.undos == 0
    # 内側が撮ったときは内側のもの。
    inner.decisions = iter([FakeDecision("stable", capture=True)])
    assert trigger.update(0.3, cover_scene()).capture
    trigger.bind_last("0002")
    trigger.undo_last()
    assert inner.bindings == ["0002"] and inner.undos == 1


def test_manual_trigger_passes_before_armed_and_notes_mat():
    config = detect.Config()
    armed = app.ArmedDetector(app.CoverDetector(config), forget_suppressed=True)
    trigger = app.ManualTrigger(armed)
    run_cover(trigger, [cover_scene()] * 3)
    assert armed.armed is False and trigger.armed is False
    trigger.request()
    assert trigger.update(0.5, cover_scene(NAVY)).capture
    # マットの段なら、手で撮った画面が mat_found になる。
    mat = app.ManualTrigger(app.MatDetector(config))
    run_cover(mat, [cover_scene(patch=0)] * 2)
    assert mat.mat_found is None
    mat.request()
    assert mat.update(0.3, cover_scene()).capture
    assert np.array_equal(mat.mat_found, gray_of(cover_scene()))


def test_register_starts_with_mat_stage_then_front(register_app, monkeypatch):
    root, make = register_app
    library = make(known_mat=False)
    gate = threading.Event()  # 表紙の撮影を止めて、front の段を確かめる
    made = []

    def factory(config):
        made.append(1)
        decisions = itertools.repeat(FakeDecision("ready")) if len(made) == 1 else gate_decisions(gate)
        return FakeDetector(decisions, small_shape=(8, 10, 3))

    monkeypatch.setattr(detect, "Detector", factory)
    started = library.register_start({})
    assert started["stage"] == "mat" and started["armed"] is True and not started["images"]["front"]
    assert isinstance(library.active.detector, app.ManualTrigger)
    assert isinstance(library.active.detector.inner, app.MatDetector)
    status = wait_stage(library, "front")
    reg = library.registration
    assert reg.mat is not None and library.known_mat is reg.mat
    assert library.register_image("front") is None and not (reg.work / "shot-mat").exists()
    assert not (reg.work / "cover" / "mat.jpg").exists()
    gate.set()
    library.register_cancel()


def gate_decisions(gate):
    gate.wait(30)
    while True:
        yield FakeDecision("ready")


def test_register_starts_at_front_when_mat_is_known(register_app):
    root, make = register_app
    library = make()
    started = library.register_start({})
    assert started["stage"] == "front"
    assert library.registration.mat is library.known_mat
    library.register_cancel()


def test_register_shoot_takes_front_by_hand(register_app, monkeypatch):
    root, make = register_app
    library = make()
    # 内側は撮らない。手で撮ると表紙が撮れて back へ進む。
    monkeypatch.setattr(detect, "Detector", lambda config: FakeDetector(
        itertools.repeat(FakeDecision("ready")), small_shape=(8, 10, 3)))
    library.register_start({})
    time.sleep(.2)
    assert library.registration.stage == "front" and library.register_image("front") is None
    assert library.register_shoot()["stage"] == "front"
    wait_stage(library, "back")
    assert library.register_image("front")
    library.register_cancel()


def unsure_cover(monkeypatch):
    monkeypatch.setattr(bookinfo, "read_cover", lambda *a, **kw: {
        "title": "あやしい題", "author": "", "publisher": "", "isbn": "",
        "confident": {"title": False, "author": False, "publisher": False}})


def test_register_shoot_rejected_outside_camera_stage(register_app, monkeypatch):
    root, make = register_app
    library = make()
    unsure_cover(monkeypatch)
    with pytest.raises(ValueError, match="登録"):
        library.register_shoot()
    library.register_start({})
    wait_stage(library, "needs_input")
    with pytest.raises(ValueError, match="撮れません"):
        library.register_shoot()


def test_register_retake_mat_relearns_and_goes_to_missing_side(register_app, monkeypatch):
    root, make = register_app
    library = make()
    gate = threading.Event()  # 裏表紙の撮影を止める
    monkeypatch.setattr(detect, "Detector", gated_back_detector(gate))
    old = library.known_mat
    library.register_start({})
    wait_stage(library, "back")
    assert library.registration.mat is old
    monkeypatch.setattr(detect, "Detector", lambda config: FakeDetector(
        itertools.repeat(FakeDecision("ready")), small_shape=(8, 10, 3)))
    status = library.register_retake({"side": "mat"})
    assert status["stage"] == "mat" and library.known_mat is None and library.registration.mat is None
    assert (library.registration.work / "cover" / "front.jpg").is_file()
    gate.set()
    wait_until(lambda: stage(library) == "back" and library.known_mat is not None)
    assert library.registration.mat is library.known_mat and library.known_mat is not old
    assert library.register_image("front")
    library.register_cancel()


def test_register_retake_mat_rejected_after_lookup(register_app, monkeypatch):
    root, make = register_app
    library = make()
    unsure_cover(monkeypatch)
    library.register_start({})
    wait_stage(library, "needs_input")
    with pytest.raises(ValueError):
        library.register_retake({"side": "mat"})


def test_register_keeps_rejected_replies(register_app, monkeypatch):
    root, make = register_app
    library = make()

    def read_cover(front, back, **kwargs):
        folder = kwargs["usage_path"].parent / "rejected"
        folder.mkdir(exist_ok=True)
        (folder / "a.json").write_text("{}", encoding="utf-8")
        return {"title": "あやしい題", "author": "", "publisher": "", "isbn": "",
                "confident": {"title": False, "author": False, "publisher": False}}

    monkeypatch.setattr(bookinfo, "read_cover", read_cover)
    library.register_start({})
    wait_stage(library, "needs_input")
    done = library.register_confirm({"title": "確かめた題"})
    assert done["stage"] == "done"
    assert (root / done["result"]["id"] / "rejected" / "a.json").read_text(encoding="utf-8") == "{}"


def test_register_haiku_needs_input_and_confirm(register_app, monkeypatch):
    root, make = register_app
    library = make()
    calls = []
    monkeypatch.setattr(library, "_crop_cover", lambda image: image[4:-4, 4:-4])

    def read_cover(front, back, **kwargs):
        assert bookinfo.decode_image(front).shape == bookinfo.decode_image(back).shape == (56, 72, 3)
        calls.append((front[:2], back[:2], kwargs["usage_path"].name))
        return {"title": "あやしい題", "author": "", "publisher": "", "isbn": "",
                "confident": {"title": False, "author": False, "publisher": False}}

    monkeypatch.setattr(bookinfo, "read_cover", read_cover)
    library.register_start({})
    status = wait_stage(library, "needs_input")
    assert calls == [(b"\xff\xd8", b"\xff\xd8", "usage.jsonl")] and status["meta"]["title"] == "あやしい題"
    assert "title" in status["uncertain"] and status["source"] == "haiku"
    # 裏表紙を撮り直すと、書誌をもう一度調べる。
    capture_next = library._register_capture

    def capture_back(reg, side):
        cover = reg.work / "cover"
        assert side == "back"
        assert not (cover / "back.jpg").exists() and not (cover / "original" / "back.jpg").exists()
        assert (cover / "front.jpg").is_file() and (cover / "original" / "front.jpg").is_file()
        return capture_next(reg, side)

    monkeypatch.setattr(library, "_register_capture", capture_back)
    library.register_retake({"side": "back"})
    wait_until(lambda: library.registration.version["back"] == 3 and stage(library) == "needs_input")
    assert len(calls) == 2
    assert (library.registration.work / "cover" / "original" / "back.jpg").is_file()
    with pytest.raises(ValueError, match="書名"):
        library.register_confirm({"title": "  "})
    done = library.register_confirm({"title": " 確かめた題 ", "author": "著者", "total_pages": 100})
    assert done["stage"] == "done"
    meta = app.read_json(root / done["result"]["id"] / "book.json", {})
    assert meta["title"] == "確かめた題" and meta["metadata_source"] == "manual" and meta["total_pages"] == 100
    assert not list(root.glob(".register-*"))


@pytest.mark.parametrize("sent, expected", [("読んだ出版社", ["publisher"]), ("直した出版社", [])])
def test_register_confirm_keeps_unchecked_uncertain(register_app, monkeypatch, sent, expected):
    root, make = register_app
    library = make()
    monkeypatch.setattr(bookinfo, "read_cover", lambda *a, **kw: {
        "title": "あやしい題", "author": "", "publisher": "読んだ出版社", "isbn": "",
        "confident": {"title": False, "author": True, "publisher": False}})
    library.register_start({})
    status = wait_stage(library, "needs_input")
    assert {"title", "publisher"} <= set(status["uncertain"])
    done = library.register_confirm({"title": "確かめた題", "author": "著者", "publisher": sent})
    meta = app.read_json(root / done["result"]["id"] / "book.json", {})
    assert meta["uncertain"] == expected and meta["metadata_source"] == "manual"


def test_register_haiku_confident_title_registers_with_uncertain(register_app, monkeypatch):
    root, make = register_app
    library = make()
    monkeypatch.setattr(bookinfo, "read_cover", lambda *a, **kw: {
        "title": "読めた題", "author": "著者？", "publisher": "", "isbn": "",
        "confident": {"title": True, "author": False, "publisher": False}})
    library.register_start({})
    status = wait_stage(library, "done")
    meta = app.read_json(root / status["result"]["id"] / "book.json", {})
    assert meta["metadata_source"] == "haiku" and meta["uncertain"] == ["author", "publisher"]


def test_register_ndl_miss_falls_back_to_haiku(register_app, monkeypatch):
    root, make = register_app
    library = make()
    monkeypatch.setattr(bookinfo, "read_isbn", lambda image: ISBN_FOR_TEST)
    monkeypatch.setattr(bookinfo, "lookup_ndl", lambda isbn, **kw: None)
    monkeypatch.setattr(bookinfo, "read_cover", lambda *a, **kw: {
        "title": "", "author": "", "publisher": "", "isbn": "",
        "confident": {"title": False, "author": False, "publisher": False}})
    library.register_start({})
    status = wait_stage(library, "needs_input")
    # 読めたバーコードの ISBN は、書名が空でも残る。
    assert status["isbn"] == ISBN_FOR_TEST and status["source"] == "manual"
    done = library.register_confirm({"title": "手で入れた"})
    assert app.read_json(root / done["result"]["id"] / "book.json", {})["isbn"] == ISBN_FOR_TEST


def test_register_no_process_never_calls_haiku(register_app):
    root, make = register_app
    library = make(no_process=True)
    library.register_start({})
    status = wait_stage(library, "needs_input")
    assert "--no-process" in status["error"] and status["no_process"]
    assert library.register_confirm({"title": "手で入れた"})["stage"] == "done"


def test_register_cancel_removes_work(register_app, monkeypatch):
    root, make = register_app
    library = make()
    library.register_start({})
    work = next(root.glob(".register-*"))
    assert library.register_cancel() == {"active": False, "stage": None}
    assert not work.exists() and library.active is None and library.registration is None
    with pytest.raises(ValueError, match="途中ではありません"):
        library.register_cancel()
    # 裏表紙の段でも取り消せる（裏表紙の撮影は止めてある）。
    gate = threading.Event()
    monkeypatch.setattr(detect, "Detector", gated_back_detector(gate))
    library.register_start({})
    wait_stage(library, "back")
    assert library.register_image("front") and library.register_image("back") is None
    gate.set()
    library.register_cancel()
    assert not list(root.glob(".register-*")) and library.active is None
    assert library.register_status() == {"active": False, "stage": None}
    # 取り消したあとは、また始められる。
    library.register_start({})
    wait_stage(library, "back")


def test_register_cancel_keeps_state_when_scanner_does_not_stop(register_app, monkeypatch):
    root, make = register_app
    library = make()
    real_halt = library._register_halt
    blocked = [True]

    def halt(reading):
        if blocked[0]:
            raise RuntimeError(app._SAVE_UNFINISHED)
        return real_halt(reading)

    monkeypatch.setattr(library, "_register_halt", halt)
    library.register_start({})
    work = next(root.glob(".register-*"))
    reg = library.registration
    with pytest.raises(RuntimeError, match=app._SAVE_UNFINISHED):
        library.register_cancel()
    # 止まらなかったので、登録の状態も作業フォルダもロックも残る。
    assert library.registration is reg and work.exists() and (work / "scan.lock").exists()
    assert library.active is not None and library.active.kind == "register"
    with pytest.raises(RuntimeError):
        library.register_cancel()
    assert library.registration is reg and work.exists()
    # 止まる状態に戻して取り消せば、片付いて、また始められる。
    blocked[0] = False
    assert library.register_cancel() == {"active": False, "stage": None}
    assert not work.exists() and library.registration is None and library.active is None
    library.register_start({})
    wait_stage(library, "back")


@pytest.mark.parametrize("how", ["cancel", "retake"])
def test_register_lookup_skips_haiku_after_cancel_or_retake(register_app, monkeypatch, how):
    root, make = register_app
    library = make()
    monkeypatch.setattr(bookinfo, "read_isbn", lambda image: ISBN_FOR_TEST)

    def lookup(isbn, **kw):
        reg = library.registration
        with reg.lock:
            reg.generation += 1
        if how == "cancel":
            library.registration = None
        return None

    monkeypatch.setattr(bookinfo, "lookup_ndl", lookup)
    haiku = []
    monkeypatch.setattr(bookinfo, "read_cover", lambda *a, **kw: haiku.append(1) or fail_call("Haiku"))
    reg_seen = []
    real = library._register_current
    monkeypatch.setattr(library, "_register_current", lambda r, g: reg_seen.append(real(r, g)) or reg_seen[-1])
    library.register_start({})
    wait_until(lambda: len(reg_seen) >= 2)
    time.sleep(0.3)
    assert reg_seen == [True, False] and haiku == []
    reg = library.registration or None
    if reg is not None:
        # 取り消されていない撮り直しでは、状態が書き換わらない（lookup のまま）。
        assert reg.stage == "lookup" and reg.error is None


def test_register_result_follows_book_rename_and_delete(register_app, monkeypatch):
    root, make = register_app
    library = make()
    monkeypatch.setattr(bookinfo, "read_isbn", lambda image: ISBN_FOR_TEST)
    monkeypatch.setattr(bookinfo, "lookup_ndl", lambda isbn, **kw: dict(NDL_BOOK))
    library.register_start({})
    first = wait_stage(library, "done")["result"]["id"]
    assert library.book_rename({"book": first, "new_id": "renamed"}) == {"id": "renamed"}
    assert library.register_status()["result"]["id"] == "renamed"
    # 削除したら、存在しない本を指す完了画面を残さない。
    library.book_delete({"book": "renamed", "mode": "trash"})
    assert library.register_status() == {"active": False, "stage": None}


def test_register_cover_result_follows_book_rename(register_app):
    root, make = register_app
    library = make()
    library.create({"title": "既存の本", "id": "old"})
    (root / "old" / "cover").mkdir()
    capture.save_jpeg(frame(30), root / "old" / "cover" / "front.jpg")
    library.register_start({"book": "old"})
    assert wait_stage(library, "done")["result"] == {"id": "old"}
    library.book_rename({"book": "old", "new_id": "new"})
    status = library.register_status()
    assert status["book"] == "new" and status["result"] == {"id": "new"}


def test_register_cover_retake_for_existing_book(register_app):
    root, make = register_app
    library = make()
    library.create({"title": "既存の本", "id": "old"})
    path = root / "old"
    (path / "cover").mkdir()
    capture.save_jpeg(frame(30), path / "cover" / "front.jpg")
    original = path / "cover" / "original" / "front.jpg"
    original.parent.mkdir()
    capture.save_jpeg(frame(40), original)
    app.write_json(path / "book.json", {**app.read_json(path / "book.json", {}), "author": "元の著者"})
    library.register_start({"book": "old"})
    assert (path / "scan.lock").exists()
    with pytest.raises(ValueError, match="表紙だけ"):
        library.register_retake({"side": "back"})
    status = wait_stage(library, "done")
    assert status["result"] == {"id": "old"} and status["mode"] == "cover"
    assert jpeg_level(path / "cover" / "front.jpg") == 120
    assert jpeg_level(original) == 120
    old = list((path / "cover" / "_replaced").glob("front-*.jpg"))
    assert len(old) == 1 and jpeg_level(old[0]) == 30
    assert jpeg_level(old[0].parent / "original" / old[0].name) == 40
    meta = app.read_json(path / "book.json", {})
    assert meta["title"] == "既存の本" and meta["author"] == "元の著者" and meta["cover"]["front"] == "cover/front.jpg"
    assert not (path / "scan.lock").exists() and not list(root.glob(".register-*"))
    # 読書中の本があるときは始められない。
    library.start("old", "batch")
    with pytest.raises(ValueError, match="読書中"):
        library.register_start({})
    library.stop()
    # 登録の途中は読書を始められない。
    library.register_start({})
    with pytest.raises(ValueError, match="読書中|登録"):
        library.start("old", "batch")
    library.register_cancel()


def make_book(root, id, title="本"):
    path = root / id
    path.mkdir()
    app.write_json(path / "book.json", {"title": title, "total_pages": None, "created_at": TODAY,
                                        "uncertain": ["author", "publisher"]})
    return path


def test_book_info_update_and_rename(register_app):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    info = library.book_info("alpha")
    assert info["title"] == "アルファ" and info["covers"] == {"front": None, "back": None}
    assert info["deletable"] and info["delete_reason"] is None and info["renamable"]
    assert info["shot_count"] == 0 and info["size_bytes"] > 0 and not info["has_pdf"] and not info["has_markdown"]
    assert info["uncertain"] == ["author", "publisher"] and info["id"] == "alpha"
    updated = library.book_update({"book": "alpha", "title": " 新題 ", "author": "著者", "total_pages": 120})
    assert updated["uncertain"] == ["publisher"] and updated["title"] == "新題"
    meta = app.read_json(path / "book.json", {})
    assert meta["title"] == "新題" and meta["author"] == "著者" and meta["total_pages"] == 120
    assert meta["created_at"] == TODAY
    for bad in ({"title": ""}, {"total_pages": 0}, {"total_pages": True}, {"author": "あ" * 201}, {"book": "../x"}):
        with pytest.raises(ValueError):
            library.book_update({"book": "alpha", **bad} if "book" not in bad else bad)
    library.book_update({"book": "alpha", "total_pages": None})
    assert library.book("alpha").total is None
    # 改名: 撮影画像がなければできる。重複と不正な ID は拒む。
    make_book(root, "beta")
    with pytest.raises(ValueError, match="既に"):
        library.book_rename({"book": "alpha", "new_id": "beta"})
    with pytest.raises(ValueError):
        library.book_rename({"book": "alpha", "new_id": "../gamma"})
    assert library.book_rename({"book": "alpha", "new_id": "gamma"}) == {"id": "gamma"}
    assert (root / "gamma").is_dir() and not path.exists()
    seed_shot(root / "beta", "0001", 50, "1")
    assert not library.book_info("beta")["renamable"] and library.book_info("beta")["shot_count"] == 1
    with pytest.raises(ValueError, match="撮影画像"):
        library.book_rename({"book": "beta", "new_id": "delta"})


def test_book_info_paper(register_app):
    root, make = register_app
    path = make_book(root, "alpha")
    library = make()
    info = library.book_info("alpha")
    assert info["paper"] == "A4" and tuple(info["papers"]) == ("A4", "A5", "B5", "Letter")
    meta = app.read_json(path / "book.json", {})
    for value, expected in (("B5", "B5"), ("A3", "A4"), (["A5"], "A4")):
        app.write_json(path / "book.json", {**meta, "paper": value})
        assert library.book_info("alpha")["paper"] == expected


def test_book_update_paper_requests_finalize(register_app, monkeypatch):
    root, make = register_app
    path = make_book(root, "alpha")
    make_book(root, "empty")
    seed_shot(path, "0001", 50, "1")
    library = make()
    calls = []

    def finalize(processor):
        calls.append((processor.book, app.read_json(path / "book.json", {})["paper"]))

    monkeypatch.setattr(app.Processor, "finalize", finalize)
    assert not library.book_update({"book": "alpha", "paper": "A4"})["finalize_requested"]
    result = library.book_update({"book": "alpha", "paper": "A5"})
    assert result["paper"] == "A5" and result["finalize_requested"] is True
    assert app.read_json(path / "book.json", {})["paper"] == "A5"
    assert not library.book_update({"book": "alpha", "paper": "A5"})["finalize_requested"]
    assert not library.book_update({"book": "empty", "paper": "A5"})["finalize_requested"]
    assert not make(no_process=True).book_update({"book": "alpha", "paper": "Letter"})["finalize_requested"]
    assert app.read_json(path / "book.json", {})["paper"] == "Letter"
    assert calls == [("alpha", "A5")]


def test_book_update_paper_refuses_other_instance_and_lock(register_app, monkeypatch):
    root, make = register_app
    path = make_book(root, "alpha")
    seed_shot(path, "0001", 50, "1")
    library = make()
    calls = []
    monkeypatch.setattr(app.Processor, "finalize", lambda processor: calls.append(processor.book))
    before = (path / "book.json").read_bytes()
    # 別のアプリのインスタンスが裏の処理をしている印（生きている別の pid）。
    other = os.getpid() + 1
    mark = path / f"processing-{other}.lock"
    mark.write_text(json.dumps({"pid": other, "started_at": "x"}), encoding="utf-8")
    monkeypatch.setattr(app, "_pid_alive", lambda pid: True)
    with pytest.raises(app.Conflict, match="別のアプリで裏の処理"):
        library.book_update({"book": "alpha", "paper": "A5"})
    assert (path / "book.json").read_bytes() == before and calls == []
    assert not (path / "scan.lock").exists()
    # 死んだ pid の印は無視する。
    monkeypatch.setattr(app, "_pid_alive", lambda pid: False)
    mark.unlink()
    # scan.lock がある（撮影中など）と、用紙を変えられない。
    (path / "scan.lock").touch()
    with pytest.raises(ValueError, match="scan.lock"):
        library.book_update({"book": "alpha", "paper": "A5"})
    assert (path / "book.json").read_bytes() == before and calls == []
    assert (path / "scan.lock").exists()
    (path / "scan.lock").unlink()
    # 用紙が変わらない更新と書誌だけの更新は lock を取らない。
    (path / "scan.lock").touch()
    assert not library.book_update({"book": "alpha", "paper": "A4"})["finalize_requested"]
    assert not library.book_update({"book": "alpha", "title": "新しい書名"})["finalize_requested"]
    (path / "scan.lock").unlink()
    assert library.book_update({"book": "alpha", "paper": "A5"})["finalize_requested"] is True
    assert calls == ["alpha"]
    assert not (path / "scan.lock").exists() and not list(path.glob("processing-*.lock"))


def test_book_paper_names_match_flow():
    try:
        import flow
    except ImportError as exc:
        pytest.skip(f"flow を読み込めません: {exc}")
    assert app.PAPER_NAMES == tuple(flow.PAPER_SIZES)


def test_book_info_pending_and_exported_files(register_app, monkeypatch):
    root, make = register_app
    path = make_book(root, "alpha", "アルファ")
    library = make(book="alpha")
    info = library.book_info("alpha")
    assert info["finalize_pending"] in (True, False) and info["pending_shots"] == 0
    assert library.shelf()["preferred"] == "alpha"
    # 書き出したファイルは、決まった名前のものだけ返す。
    assert library.book_file("alpha", "pdf", "book.pdf") is None
    (path / "pdf").mkdir()
    (path / "pdf" / "book.pdf").write_bytes(b"%PDF-1.4")
    (path / "md").mkdir()
    (path / "md" / "book.md").write_text("# 本", encoding="utf-8")
    assert library.book_file("alpha", "pdf", "book.pdf") == (b"%PDF-1.4", "application/pdf")
    assert library.book_file("alpha", "md", "book.md")[1] == "text/plain; charset=utf-8"
    assert library.book_file("alpha", "pdf", "other.pdf") is None
    assert app.BOOK_FILE_ROUTE.fullmatch("/book/alpha/pdf/book.pdf")


def test_book_delete_trash_restore_and_permanent(register_app, monkeypatch):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    seed_shot(path, "0001", 50, "1")
    library.preferred = "alpha"
    library.current_sessions["alpha"] = TODAY
    with pytest.raises(ValueError, match="mode"):
        library.book_delete({"book": "alpha", "mode": "x"})
    # 書名が違えば完全には消さない。
    with pytest.raises(ValueError, match="書名が一致"):
        library.book_delete({"book": "alpha", "mode": "permanent", "confirm_title": "アルフ"})
    with pytest.raises(ValueError, match="書名が一致"):
        library.book_delete({"book": "alpha", "mode": "permanent"})
    assert path.is_dir()
    # 撮影のロックが取れない本は消さない。
    with capture.book_lock(path):
        assert "scan.lock" in library.book_info("alpha")["delete_reason"]
        with pytest.raises(ValueError, match="scan.lock"):
            library.book_delete({"book": "alpha", "mode": "trash"})
    result = library.book_delete({"book": "alpha", "mode": "trash"})
    assert not path.exists() and result["undo"] and library.preferred is None
    assert "alpha" not in library.current_sessions and library.shelf()["books"] == []
    trashed = [p for p in (root / ".trash").iterdir() if p.is_dir()]
    assert len(trashed) == 1 and trashed[0].name.startswith("alpha-") and (trashed[0] / "raw" / "0001.jpg").is_file()
    assert not (trashed[0] / "scan.lock").exists()
    with pytest.raises(ValueError, match="元に戻せる"):
        library.book_restore({"undo": "nope"})
    make_book(root, "alpha", "同じ ID")
    with pytest.raises(ValueError, match="既にある"):
        library.book_restore({"undo": result["undo"]})
    shutil_rmtree(root / "alpha")
    assert library.book_restore({"undo": result["undo"]}) == {"id": "alpha"}
    assert (root / "alpha" / "raw" / "0001.jpg").is_file() and not any(p.is_dir() for p in (root / ".trash").iterdir())
    with pytest.raises(ValueError, match="元に戻せる"):
        library.book_restore({"undo": result["undo"]})
    # 書名が合えば完全に削除する。
    assert library.book_delete({"book": "alpha", "mode": "permanent", "confirm_title": "アルファ"})["undo"] is None
    assert not (root / "alpha").exists()


def shutil_rmtree(path):
    import shutil
    shutil.rmtree(path)


def test_book_delete_refuses_busy_books(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    monkeypatch.setattr(detect, "Detector", plain_detector(FakeDecision("ready")))
    library.start("alpha", "batch")
    assert "読書中" in library.book_info("alpha")["delete_reason"]
    with pytest.raises(ValueError, match="読書中"):
        library.book_delete({"book": "alpha", "mode": "trash"})
    library.stop()
    # 裏の処理が待っている本。
    processor = library.processor("alpha")
    processor.queue.append("0001")
    with pytest.raises(ValueError, match="裏の処理"):
        library.book_delete({"book": "alpha", "mode": "trash"})
    processor.queue.clear()
    # --book で先頭に出す本でも削除できる。
    library.preferred = "alpha"
    library.book_delete({"book": "alpha", "mode": "trash"})
    assert library.preferred is None and "alpha" not in library.processors


def test_book_delete_refuses_book_marked_by_another_instance(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    other = os.getpid() + 1
    mark = root / "alpha" / f"processing-{other}.lock"
    mark.write_text(json.dumps({"pid": other, "started_at": "x"}), encoding="utf-8")
    monkeypatch.setattr(app, "_pid_alive", lambda pid: True)
    assert library.book_info("alpha")["deletable"] is False
    with pytest.raises(ValueError, match="別のアプリで裏の処理"):
        library.book_delete({"book": "alpha", "mode": "trash"})
    # 死んだ pid の印（異常終了の残り）と、読めない印は無視する。
    monkeypatch.setattr(app, "_pid_alive", lambda pid: False)
    assert library.book_info("alpha")["deletable"] is True
    mark.write_text("not json", encoding="utf-8")
    monkeypatch.setattr(app, "_pid_alive", lambda pid: True)
    assert library.book_info("alpha")["deletable"] is True
    mark.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    assert library.book_info("alpha")["deletable"] is True
    # 古い名前の印（processing.lock）も、生きている別の pid なら断る。
    mark.unlink()
    legacy = root / "alpha" / "processing.lock"
    legacy.write_text(json.dumps({"pid": other}), encoding="utf-8")
    assert library.book_info("alpha")["deletable"] is False
    monkeypatch.setattr(app, "_pid_alive", lambda pid: False)
    assert library.book_info("alpha")["deletable"] is True
    library.book_delete({"book": "alpha", "mode": "trash"})


def test_book_delete_refuses_when_any_owner_mark_is_alive(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    dead, alive = os.getpid() + 1, os.getpid() + 2
    for pid in (dead, alive):
        (root / "alpha" / f"processing-{pid}.lock").write_text(json.dumps({"pid": pid}), encoding="utf-8")
    monkeypatch.setattr(app, "_pid_alive", lambda pid: pid == alive)
    assert library.book_info("alpha")["deletable"] is False
    # 自分の印を消しても、別のインスタンスの印は残る。
    (root / "alpha" / f"processing-{alive}.lock").unlink()
    assert library.book_info("alpha")["deletable"] is True


def test_processors_of_two_instances_keep_separate_marks(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    path = tmp_path / "one"
    make_raw(path, "0001")
    foreign = path / f"processing-{os.getpid() + 1}.lock"
    foreign.write_text(json.dumps({"pid": os.getpid() + 1}), encoding="utf-8")
    processor, _ = make_processor(tmp_path, fake_process)
    processor.enqueue(["0001"])
    fake_process.gate.touch()
    wait_idle(processor, done=1)
    wait_until(lambda: not (path / f"processing-{os.getpid()}.lock").exists())
    assert foreign.exists()
    processor.close(5)


def test_processor_places_processing_lock_while_working(tmp_path, fake_process, monkeypatch):
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    path = tmp_path / "one"
    make_raw(path, "0001", "0002")
    mark = path / f"processing-{os.getpid()}.lock"
    processor, _ = make_processor(tmp_path, fake_process)
    assert not mark.exists()
    processor.enqueue(["0001"])
    assert json.loads(mark.read_text(encoding="utf-8"))["pid"] == os.getpid()
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    processor.enqueue(["0002"])
    fake_process.gate.touch()
    wait_idle(processor, done=2)
    wait_until(lambda: not mark.exists())
    processor.finalize()
    wait_idle(processor, done=3)
    wait_until(lambda: not mark.exists())
    # 閉じるときも消える。
    processor.enqueue(["0001"])
    processor.close(5)
    assert not mark.exists()


def _start_pagenum_reader(library, path, monkeypatch, generation=1):
    """_finish_retake と同じ手順で、ページ番号の読み取りのスレッドを始める（読み取りは止めてある）。"""
    started, release = threading.Event(), threading.Event()

    def slow(book, shot, reader):
        started.set()
        release.wait(10)
        return [], {}, None

    monkeypatch.setattr(pagenum, "_read_capture", slow)
    library.retake_generation[(path.name, "0001")] = generation
    library.pagenum_active[path.name] = 1
    thread = threading.Thread(target=library._read_page_numbers, args=(path, "0001", generation), daemon=True)
    library.pagenum_threads.append(thread)
    thread.start()
    assert started.wait(5)
    return release, thread


def test_book_delete_refuses_while_page_numbers_are_read(register_app, monkeypatch):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    release, thread = _start_pagenum_reader(library, Path(path), monkeypatch)
    reason = "撮り直した見開きのページ番号を読んでいる本は変えられません"
    assert library.book_info("alpha")["delete_reason"] == reason
    assert not library.book_info("alpha")["deletable"]
    with pytest.raises(ValueError, match="ページ番号を読んでいる"):
        library.book_delete({"book": "alpha", "mode": "trash"})
    release.set()
    thread.join(5)
    assert "alpha" not in library.pagenum_active
    assert library.book_info("alpha")["deletable"]
    library.book_delete({"book": "alpha", "mode": "trash"})


def test_book_delete_invalidates_pending_page_number_result(register_app, monkeypatch):
    root, make = register_app
    library = make()
    path = Path(make_book(root, "alpha", "アルファ"))
    release, thread = _start_pagenum_reader(library, path, monkeypatch)
    # 件数の判定を通した状態にして削除し、そのあとで読み取りを進める。
    library.pagenum_active.clear()
    recorded = []
    monkeypatch.setattr(pagenum, "_record_capture", lambda *args, **kwargs: recorded.append(args))
    library.book_delete({"book": "alpha", "mode": "permanent", "confirm_title": "アルファ"})
    assert not path.exists()
    release.set()
    thread.join(5)
    assert not thread.is_alive() and recorded == [] and not path.exists()


def test_shutdown_sends_trash_to_os(register_app, monkeypatch):
    root, make = register_app
    sent = []
    def send(path):
        sent.append(Path(path).name)
        shutil_rmtree(path)

    monkeypatch.setattr(app, "_send_to_trash", send)
    library = make()
    make_book(root, "alpha", "アルファ")
    library.book_delete({"book": "alpha", "mode": "trash"})
    library.quit("test")
    library.shutdown()
    assert len(sent) == 1 and sent[0].startswith("alpha-")
    # 失敗したら .trash に残り、警告に出る。次の起動のときに送り直す。
    def broken(path):
        raise OSError("busy")

    monkeypatch.setattr(app, "_send_to_trash", broken)
    again = make()
    make_book(root, "beta", "ベータ")
    again.book_delete({"book": "beta", "mode": "trash"})
    again.quit("test")
    again.shutdown()
    assert any("ごみ箱に送れませんでした" in text for text in again.warnings)
    assert len([p for p in (root / ".trash").iterdir() if p.is_dir()]) == 1
    monkeypatch.setattr(app, "_send_to_trash", send)
    make()
    assert len(sent) == 2 and sent[1].startswith("beta-") and not (root / ".trash").exists()


def test_empty_trash_leaves_books_trashed_by_a_live_other_instance(register_app, monkeypatch):
    root, make = register_app
    sent = []

    def send(path):
        sent.append(Path(path).name)
        shutil_rmtree(path)

    monkeypatch.setattr(app, "_send_to_trash", send)
    library = make()
    make_book(root, "alpha", "アルファ")
    result = library.book_delete({"book": "alpha", "mode": "trash"})
    folder = next(p for p in (root / ".trash").iterdir() if p.is_dir())
    owner = folder.with_name(folder.name + ".owner")
    assert json.loads(owner.read_text(encoding="utf-8")) == {"pid": os.getpid()}
    # 持ち主が生きている別のプロセスなら送らない。
    owner.write_text(json.dumps({"pid": os.getpid() + 1}), encoding="utf-8")
    monkeypatch.setattr(app, "_pid_alive", lambda pid: True)
    library._empty_trash()
    assert sent == [] and folder.is_dir() and owner.is_file()
    assert library.book_restore({"undo": result["undo"]}) == {"id": "alpha"}
    assert not owner.exists()
    # 持ち主が死んでいれば送り、印も消す。
    library.book_delete({"book": "alpha", "mode": "trash"})
    folder = next(p for p in (root / ".trash").iterdir() if p.is_dir())
    owner = folder.with_name(folder.name + ".owner")
    owner.write_text(json.dumps({"pid": os.getpid() + 1}), encoding="utf-8")
    monkeypatch.setattr(app, "_pid_alive", lambda pid: False)
    library._empty_trash()
    assert len(sent) == 1 and not owner.exists() and not (root / ".trash").exists()
    # 自分の pid のものは、持ち主が生きていても送る。
    make_book(root, "beta", "ベータ")
    library.book_delete({"book": "beta", "mode": "trash"})
    monkeypatch.setattr(app, "_pid_alive", lambda pid: True)
    library._empty_trash()
    assert len(sent) == 2 and sent[1].startswith("beta-") and not (root / ".trash").exists()


def test_cover_route_and_path_checks(register_app, monkeypatch, tmp_path):
    import cv2
    root, make = register_app
    library = make()
    path = make_book(root, "alpha")
    (path / "cover").mkdir()
    capture.save_jpeg(np.full((900, 600, 3), 90, dtype=np.uint8), path / "cover" / "front.jpg")
    jpeg = library.cover_image("alpha", "front")
    assert cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR).shape[1] == app.COVER_THUMB_WIDTH
    wide = cv2.imdecode(np.frombuffer(library.cover_image("alpha", "front", 1200), dtype=np.uint8), cv2.IMREAD_COLOR)
    assert wide.shape[1] == 600
    assert library.cover_image("alpha", "front") is library.cover_image("alpha", "front")
    for id, side in [("alpha", "back"), ("alpha", "../front"), ("alpha", "front.jpg"), ("../alpha", "front"),
                     ("none", "front"), (None, "front"), ("alpha", None), (".trash", "front")]:
        assert library.cover_image(id, side) is None, (id, side)
    (path / "cover" / "back.jpg").write_bytes(b"broken")
    assert library.cover_image("alpha", "back") is None
    outside = tmp_path / "outside"
    outside.mkdir()
    capture.save_jpeg(np.full((10, 10, 3), 1, dtype=np.uint8), outside / "front.jpg")
    make_book(root, "linked")
    try:
        (root / "linked" / "cover").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pass
    else:
        assert library.cover_image("linked", "front") is None
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send
    status, headers, body = send("GET", "/api/cover?book=alpha&side=front&size=100")
    assert status == 200 and headers["Content-Type"] == "image/jpeg" and headers["X-Content-Type-Options"] == "nosniff"
    for url in ("/api/cover?book=alpha&side=front&size=0", "/api/cover?book=alpha&side=front&size=x",
                "/api/cover?book=alpha&side=front&size=99999"):
        assert send("GET", url)[0] == 400, url
    for url in ("/api/cover?book=alpha&side=back", "/api/cover?book=../alpha&side=front",
                "/api/cover?book=alpha&side=x", "/api/cover", "/api/register/image?side=front"):
        assert send("GET", url)[0] in (400, 404), url
    assert json.loads(send("GET", "/api/book/info?book=alpha")[2])["covers"]["front"].startswith("/api/cover?")
    assert json.loads(send("GET", "/api/register")[2]) == {"active": False, "stage": None}
    assert library.shelf()["books"][0]["cover"].startswith("/api/cover?book=alpha")


def test_register_and_delete_http(register_app, monkeypatch):
    root, make = register_app
    library = make()
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send
    token = re.search(rb'<meta name="scan-token" content="([^"]+)"', send("GET", "/")[2])[1].decode()
    headers = {"X-Scan-Token": token, "Content-Type": "application/json"}

    def post(path, **body):
        status, _, content = send("POST", path, headers=headers, body=json.dumps(body))
        return status, json.loads(content)

    assert send("POST", "/api/register/start", body="{}", headers={"Content-Type": "application/json"})[0] == 403
    assert post("/api/register/cancel")[0] == 400
    assert post("/api/register/start")[0] == 200
    assert post("/api/register/retake", side="x")[0] == 400
    wait_until(lambda: json.loads(send("GET", "/api/register")[2])["stage"] in ("back", "lookup", "needs_input"))
    status, headers_out, body = send("GET", "/api/register/image?side=front")
    assert status == 200 and headers_out["Content-Type"] == "image/jpeg"
    assert post("/api/register/cancel") == (200, {"active": False, "stage": None})
    path = make_book(root, "alpha", "アルファ")
    assert post("/api/book/update", book="alpha", title="ベータ")[0] == 200
    status, result = post("/api/book/update", book="alpha", paper="A5")
    assert status == 200 and result["paper"] == "A5" and result["finalize_requested"] is False
    info = json.loads(send("GET", "/api/book/info?book=alpha")[2])
    assert info["paper"] == "A5" and info["papers"] == ["A4", "A5", "B5", "Letter"]
    before = (path / "book.json").read_bytes()
    for paper in ("A3", None, ["A5"]):
        status, result = post("/api/book/update", book="alpha", paper=paper, title="変更しない")
        assert status == 400 and "PDF の用紙" in result["error"]
        assert (path / "book.json").read_bytes() == before
    assert post("/api/book/delete", book="alpha", mode="permanent", confirm_title="アルファ")[0] == 400
    status, result = post("/api/book/delete", book="alpha", mode="trash")
    assert status == 200 and post("/api/book/restore", undo=result["undo"]) == (200, {"id": "alpha"})
    assert post("/api/book/rename", book="alpha", new_id="gamma") == (200, {"id": "gamma"})


def test_sweep_stale_register_folders(tmp_path):
    import subprocess
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    cases = {
        ".register-nolock": None,
        ".register-dead": json.dumps({"pid": dead.pid}),
        ".register-alive": json.dumps({"pid": os.getpid()}),
        ".register-broken": "not json",
    }
    for name, lock in cases.items():
        folder = tmp_path / name
        (folder / "cover").mkdir(parents=True)
        if lock is not None:
            (folder / "scan.lock").write_text(lock, encoding="utf-8")
    app.App(tmp_path, record=False, camera_factory=camera_factory(FakeCamera()))
    left = sorted(path.name for path in tmp_path.glob(".register-*"))
    assert left == [".register-alive", ".register-broken"]


def test_cover_retake_work_folder_survives_sweep(register_app, monkeypatch):
    root, make = register_app
    library = make()
    library.create({"title": "既存の本", "id": "old"})
    path = root / "old"
    # 撮り終えても先へ進めず、撮り直しの途中のままにする。
    monkeypatch.setattr(library, "_register_ready", lambda reading: None)
    library.register_start({"book": "old"})
    work = next(root.glob(".register-*"))
    assert (work / "scan.lock").exists() and (path / "scan.lock").exists()
    # 別のインスタンスの起動時の片付けでも、撮り直し中の作業フォルダは消えない。
    app.sweep_register_folders(root)
    assert work.is_dir()
    library.register_cancel()
    assert not work.exists() and not (path / "scan.lock").exists()
    # 終えた場合も、どちらの scan.lock も残らない。
    library.register_start({"book": "old"})
    work = next(root.glob(".register-*"))
    reg = library.registration
    (work / "cover").mkdir(exist_ok=True)
    capture.save_jpeg(frame(120), work / "cover" / "front.jpg")
    (work / "cover" / "original").mkdir()
    capture.save_jpeg(frame(120), work / "cover" / "original" / "front.jpg")
    with library.mutations:
        library._register_replace_cover(reg)
    assert not work.exists() and not (path / "scan.lock").exists()
    assert not list(root.glob(".register-*"))


# ---- PR #23 のレビュー指摘（複数のインスタンスの排他、登録の流れ） ----


def test_register_work_folder_is_published_with_lock_and_temp_is_swept(register_app, monkeypatch):
    root, make = register_app
    library = make()
    library.register_start({})
    work = next(root.glob(".register-*"))
    assert (work / "scan.lock").is_file() and not list(root.glob(".registering-*"))
    assert json.loads((work / "scan.lock").read_text(encoding="utf-8"))["pid"] == os.getpid()
    library.register_cancel()
    assert not list(root.glob(".register-*")) and not list(root.glob(".registering-*"))
    # 起動時の掃除は、一時名のフォルダのうち、持ち主が死んでいるものと、lock のない古いものだけ消す。
    dead, alive, fresh, old = (root / f".registering-{name}" for name in ("dead", "alive", "fresh", "old"))
    for folder in (dead, alive, fresh, old):
        folder.mkdir()
    dead_pid, live_pid = os.getpid() + 1, os.getpid() + 2
    (dead / "scan.lock").write_text(json.dumps({"pid": dead_pid}), encoding="utf-8")
    (alive / "scan.lock").write_text(json.dumps({"pid": live_pid}), encoding="utf-8")
    long_ago = time.time() - 3600
    os.utime(old, (long_ago, long_ago))
    monkeypatch.setattr(app, "_pid_alive", lambda pid: pid == live_pid)
    app.sweep_register_folders(root)
    assert not dead.exists() and not old.exists() and alive.is_dir() and fresh.is_dir()


def test_register_temp_folder_survives_sweep_between_mkdir_and_lock(register_app, monkeypatch):
    root, make = register_app
    library = make()
    real = capture.book_lock
    seen = []

    def lock(path):
        if path.name.startswith(".registering-"):
            # 一時フォルダを作ったあと、scan.lock を取る前に、別のインスタンスの掃除が走る。
            path.mkdir(parents=True, exist_ok=True)
            long_ago = time.time() - 3600
            os.utime(path, (long_ago, long_ago))
            app.sweep_register_folders(root)
            seen.append(path.is_dir())
        return real(path)

    monkeypatch.setattr(capture, "book_lock", lock)
    library.register_start({})
    assert seen == [True]
    work = next(root.glob(".register-*"))
    assert (work / "scan.lock").is_file() and not list(root.glob(".registering-*"))
    assert library.registration is not None
    library.register_cancel()
    assert not list(root.glob(".register-*")) and not list(root.glob(".registering-*"))


def test_register_start_failure_leaves_no_work_folder(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    (root / "alpha" / "scan.lock").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="使用中"):
        library.register_start({"book": "alpha"})
    assert not list(root.glob(".register*")) and (root / "alpha" / "scan.lock").exists()


def test_book_delete_writes_owner_mark_before_moving(register_app, monkeypatch):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    order = []
    real_rename = Path.rename

    def rename(self, target):
        if self == path:
            owner = Path(str(target) + ".owner")
            order.append(("rename", owner.is_file()))
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    result = library.book_delete({"book": "alpha", "mode": "trash"})
    assert order == [("rename", True)] and result["undo"]
    monkeypatch.undo()
    library.book_restore({"undo": result["undo"]})
    # 印を書けなければ、本は動かさずに中止する。
    monkeypatch.setattr(app, "_trash_owner_path", lambda folder: folder.parent / "no-such-dir" / "x.owner")
    with pytest.raises(ValueError, match="印を書けなかった"):
        library.book_delete({"book": "alpha", "mode": "trash"})
    assert path.is_dir() and not list((root / ".trash").glob("alpha-*"))
    monkeypatch.undo()
    # rename が失敗したら、印を消す。
    def broken(self, target):
        if self == path:
            raise OSError("busy")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", broken)
    with pytest.raises(OSError):
        library.book_delete({"book": "alpha", "mode": "trash"})
    assert not list((root / ".trash").glob("*.owner")) and path.is_dir() and not (path / "scan.lock").exists()


def test_empty_trash_keeps_owner_mark_of_live_instance_without_folder(register_app, monkeypatch):
    root, make = register_app
    library = make()
    trash = root / ".trash"
    trash.mkdir()
    mark = trash / "alpha-1.owner"
    mark.write_text(json.dumps({"pid": os.getpid() + 1}), encoding="utf-8")
    monkeypatch.setattr(app, "_pid_alive", lambda pid: True)
    library._empty_trash()
    assert mark.is_file()
    monkeypatch.setattr(app, "_pid_alive", lambda pid: False)
    library._empty_trash()
    assert not mark.exists()


def test_book_delete_survives_scan_lock_unlink_failure(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    real_unlink = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name == "scan.lock" and ".trash" in self.parts:
            raise PermissionError("sharing violation")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    result = library.book_delete({"book": "alpha", "mode": "trash"})
    assert result["undo"] and result["undo"] in library.trashed and "alpha" not in library.processors
    monkeypatch.undo()
    # 戻すときに古い scan.lock が残っていれば消す。
    folder = library.trashed[result["undo"]][1]
    (folder / "scan.lock").write_text("{}", encoding="utf-8")
    assert library.book_restore({"undo": result["undo"]}) == {"id": "alpha"}
    assert not (root / "alpha" / "scan.lock").exists()


def test_book_rename_takes_scan_lock_and_does_not_carry_it(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    seen = []
    real_rename = Path.rename

    def rename(self, target):
        if self == root / "alpha":
            seen.append((self / "scan.lock").is_file())
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    assert library.book_rename({"book": "alpha", "new_id": "beta"}) == {"id": "beta"}
    assert seen == [True] and not (root / "beta" / "scan.lock").exists() and not (root / "alpha").exists()
    monkeypatch.undo()
    # 確かめたあとで別のインスタンスが撮影を始めたら、改名しない。
    real_busy = library._busy_reason

    def busy(id, **kw):
        reason = real_busy(id, **kw)
        (root / id / "scan.lock").write_text("{}", encoding="utf-8")
        return reason

    monkeypatch.setattr(library, "_busy_reason", busy)
    with pytest.raises(ValueError, match="使用中"):
        library.book_rename({"book": "beta", "new_id": "gamma"})
    assert (root / "beta").is_dir() and not (root / "gamma").exists()


def test_book_rename_does_not_remove_lock_made_at_old_path_after_rename(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    real_rename = Path.rename

    def rename(self, target):
        result = real_rename(self, target)
        if self == root / "alpha":
            # 改名の直後に、別のインスタンスが元のパスを作り直して lock を取る。
            self.mkdir()
            (self / "scan.lock").write_text("{}", encoding="utf-8")
        return result

    monkeypatch.setattr(Path, "rename", rename)
    assert library.book_rename({"book": "alpha", "new_id": "beta"}) == {"id": "beta"}
    assert (root / "alpha" / "scan.lock").is_file() and not (root / "beta" / "scan.lock").exists()


def test_begin_refuses_book_renamed_before_lock_and_leaves_no_empty_folder(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    real = capture.book_lock

    def lock(path):
        # lock を取る直前に、別のインスタンスが改名する。
        (root / "alpha").rename(root / "beta")
        return real(path)

    monkeypatch.setattr(capture, "book_lock", lock)
    with pytest.raises(ValueError, match="見つかりません"):
        library.start("alpha", "reading")
    assert not (root / "alpha").exists() and library.active is None


def test_register_retake_refuses_book_renamed_before_lock_and_leaves_no_folders(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    real = capture.book_lock

    def lock(path):
        if path.name == "alpha":
            # 本のフォルダへの lock の直前に、別のインスタンスが改名する。
            (root / "alpha").rename(root / "beta")
        return real(path)

    monkeypatch.setattr(capture, "book_lock", lock)
    with pytest.raises(ValueError, match="見つかりません"):
        library.register_start({"book": "alpha"})
    assert not (root / "alpha").exists() and library.registration is None
    assert not [p for p in root.iterdir() if p.name.startswith((".register-", ".registering-"))]


def session_row(book, session=TODAY):
    return {"book": book, "session": session, "pages": 1, "first_label": "1", "last_label": "1", "skipped": 0,
            "closed": False, "processing_left": 0, "shots": 1, "attention_counts": {}, "improvements": 0,
            "missing": []}


def test_sessions_follow_book_rename_delete_and_restore(register_app):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    make_book(root, "other", "他の本")
    library.sessions.extend([session_row("alpha"), session_row("other")])
    library.book_rename({"book": "alpha", "new_id": "renamed"})
    assert [row["book"] for row in library.sessions] == ["renamed", "other"]
    result = library.book_delete({"book": "renamed", "mode": "trash"})
    assert [row["book"] for row in library.sessions] == ["other"]
    assert library.book_restore({"undo": result["undo"]}) == {"id": "renamed"}
    assert sorted(row["book"] for row in library.sessions) == ["other", "renamed"]
    assert library.trashed_sessions == {}
    # 完全に削除すると、行は消えて戻らない。
    assert library.book_delete({"book": "renamed", "mode": "permanent", "confirm_title": "アルファ"})["undo"] is None
    assert [row["book"] for row in library.sessions] == ["other"] and library.trashed_sessions == {}


def test_processor_busy_reads_running_queue_and_full_together(tmp_path, fake_process):
    processor, _ = make_processor(tmp_path, fake_process)
    assert processor.busy() is False
    processor.queue.append("0001")
    assert processor.busy() is True
    processor.queue.clear()
    processor.full = True
    assert processor.busy() is True
    processor.full, processor.running = False, True
    assert processor.busy() is True


def test_register_current_records_call_and_refuses_after_generation_moves(register_app):
    root, make = register_app
    library = make()
    library.register_start({})
    reg = library.registration
    assert reg.calling is None
    generation = reg.generation
    assert library._register_current(reg, generation) is True and reg.calling == generation
    with reg.lock:
        reg.generation += 1
    reg.calling = None
    assert library._register_current(reg, generation) is False and reg.calling is None
    assert library._register_current(reg, reg.generation) is True
    library.register_cancel()
    # 取り消したあとは、同じ世代でも始まらない。
    assert library._register_current(reg, reg.generation) is False


def test_register_replace_cover_keeps_old_cover_when_copy_fails(register_app, monkeypatch):
    root, make = register_app
    library = make()
    library.create({"title": "既存の本", "id": "old"})
    path = root / "old"
    (path / "cover").mkdir()
    capture.save_jpeg(frame(30), path / "cover" / "front.jpg")
    monkeypatch.setattr(library, "_register_ready", lambda reading: None)
    library.register_start({"book": "old"})
    work = next(root.glob(".register-*"))
    reg = library.registration
    (work / "cover").mkdir(exist_ok=True)
    capture.save_jpeg(frame(120), work / "cover" / "front.jpg")
    (work / "cover" / "original").mkdir()
    capture.save_jpeg(frame(120), work / "cover" / "original" / "front.jpg")
    real_copy = app.shutil.copyfile

    def copyfile(src, dst, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(app.shutil, "copyfile", copyfile)
    with library.mutations, pytest.raises(OSError):
        library._register_replace_cover(reg)
    monkeypatch.setattr(app.shutil, "copyfile", real_copy)
    assert jpeg_level(path / "cover" / "front.jpg") == 30
    assert not list((path / "cover").glob("*.tmp"))
    library.register_cancel()


def test_total_pages_has_an_upper_limit(register_app):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    assert library.book_update({"book": "alpha", "total_pages": app.MAX_TOTAL_PAGES})["total_pages"] == 5000
    for bad in (5001, 10000000):
        with pytest.raises(ValueError, match="5000 までにしてください"):
            library.book_update({"book": "alpha", "total_pages": bad})
    # 保存済みの値が大きくても、ページの一覧は上限までしか作らない。
    app.write_json(root / "alpha" / "book.json", {"title": "アルファ", "total_pages": 10000000, "created_at": TODAY})
    cells = sum(len(band["cells"]) for band in library.book("alpha").page_map(TODAY)["bands"])
    assert cells == app.MAX_TOTAL_PAGES


def test_cover_detector_does_not_remember_placed_cover_as_mat():
    config = detect.Config()
    # 最初から表紙が置かれた画面で始まり、別の表紙が撮れても、最初の画面は空のマットではないので覚えない。
    cover = app.CoverDetector(config)
    cover.update(0, cover_scene(NAVY, patch=30))
    cover._note_capture(gray_of(cover_scene((20, 20, 200))))
    assert cover.mat_found is None
    # 最初の画面が空のマットなら、別の表紙が撮れたときに覚える。
    empty = app.CoverDetector(config)
    empty.update(0, cover_scene())
    empty._note_capture(gray_of(cover_scene(NAVY)))
    assert empty.mat_found is not None


def test_page_map_keeps_shot_pages_above_total_limit(register_app):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    app.write_json(path / "book.json", {"title": "アルファ", "total_pages": 10000000, "created_at": TODAY})
    seed_shot(path, "0001", 50, "5001")
    cells = [cell["number"] for band in library.book("alpha").page_map(TODAY)["bands"] for cell in band["cells"]]
    assert max(cells) == 5001 and len(cells) == 5001


def test_book_delete_does_not_touch_lock_made_at_old_path_after_move(register_app, monkeypatch):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    real_rename = Path.rename

    def rename(self, target):
        result = real_rename(self, target)
        if self == path:
            self.mkdir()
            (self / "scan.lock").write_text("{}", encoding="utf-8")
        return result

    monkeypatch.setattr(Path, "rename", rename)
    result = library.book_delete({"book": "alpha", "mode": "trash"})
    assert result["undo"] and (root / "alpha" / "scan.lock").is_file()
    monkeypatch.undo()
    shutil_rmtree(root / "alpha")
    library.book_restore({"undo": result["undo"]})
    # 完全に削除したあとも、元のパスに別のインスタンスが作った lock には触らない。
    real_rmtree = app.shutil.rmtree

    def rmtree(target, *args, **kwargs):
        real_rmtree(target, *args, **kwargs)
        if Path(target) == path:
            path.mkdir()
            (path / "scan.lock").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(app.shutil, "rmtree", rmtree)
    library.book_delete({"book": "alpha", "mode": "permanent", "confirm_title": "アルファ"})
    assert (path / "scan.lock").is_file()


def test_book_delete_rechecks_busy_after_taking_lock_and_frees_lock(register_app, monkeypatch):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    real_busy = library._busy_reason
    monkeypatch.setattr(library, "_busy_reason",
                        lambda id, own_lock=False: "裏の処理が動いている" if own_lock else real_busy(id, own_lock=own_lock))
    with pytest.raises(ValueError, match="裏の処理"):
        library.book_delete({"book": "alpha", "mode": "trash"})
    assert path.is_dir() and not (path / "scan.lock").exists() and not list((root / ".trash").glob("alpha-*"))


def test_scan_lock_is_removed_when_initialising_it_fails(register_app, monkeypatch):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    monkeypatch.setattr(app.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        library.book_rename({"book": "alpha", "new_id": "beta"})
    with pytest.raises(OSError):
        library.book_delete({"book": "alpha", "mode": "trash"})
    assert path.is_dir() and not (path / "scan.lock").exists()


def test_close_done_takes_scan_lock_and_marks_processing_before_returning(register_app, fake_process, monkeypatch):
    root, make = register_app
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    library = make(process_command=fake_process.command)
    path = make_book(root, "alpha", "アルファ")
    app.write_json(path / "reading.json", {"sessions": [{"session": TODAY, "closed": False}]})
    # 別のインスタンスが lock を持っていれば、閉じない。
    (path / "scan.lock").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="使用中"):
        library.close_done("alpha", TODAY)
    assert app.read_json(path / "reading.json", {})["sessions"][0]["closed"] is False
    (path / "scan.lock").unlink()
    real_processor = library.processor
    seen = []

    def processor(id):
        inner = real_processor(id)

        class Spy:
            def finalize(self):
                seen.append((path / "scan.lock").is_file())
                inner.finalize()

            def __getattr__(self, name):
                return getattr(inner, name)

        return Spy()

    monkeypatch.setattr(library, "processor", processor)
    assert library.close_done("alpha", TODAY) == {"closed": True}
    assert seen == [True] and not (path / "scan.lock").exists()
    # 戻ったときには処理中の印があり、削除は止まる。
    assert list(path.glob("processing-*.lock"))
    with pytest.raises(ValueError, match="裏の処理"):
        library.book_delete({"book": "alpha", "mode": "trash"})
    fake_process.gate.touch()


def test_close_done_does_not_start_when_processing_mark_cannot_be_written(register_app, fake_process, monkeypatch):
    root, make = register_app
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    library = make(process_command=fake_process.command)
    path = make_book(root, "alpha", "アルファ")
    app.write_json(path / "reading.json", {"sessions": [{"session": TODAY, "closed": False}]})
    real_write = Path.write_text

    def write_text(self, *args, **kwargs):
        if self.name.startswith("processing-"):
            raise OSError("disk full")
        return real_write(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    with pytest.raises(ValueError, match="処理中の印"):
        library.close_done("alpha", TODAY)
    assert app.read_json(path / "reading.json", {})["sessions"][0]["closed"] is False
    assert not (path / "scan.lock").exists() and not list(path.glob("processing-*.lock"))
    processor = library.processor("alpha")
    assert not processor.full and not processor.running and processor.thread is None
    monkeypatch.undo()
    # 仕上げは始まっていないので、削除は印がないことで通ってしまう状態ではなく、閉じ直せる。
    assert library._busy_reason("alpha") is None
    assert library.close_done("alpha", TODAY) == {"closed": True}
    assert list(path.glob("processing-*.lock"))
    fake_process.gate.touch()


def test_book_restore_removes_stale_lock_before_publishing(register_app, monkeypatch):
    root, make = register_app
    library = make()
    make_book(root, "alpha", "アルファ")
    result = library.book_delete({"book": "alpha", "mode": "trash"})
    folder = library.trashed[result["undo"]][1]
    (folder / "scan.lock").write_text("{}", encoding="utf-8")
    real_unlink = Path.unlink
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: (_ for _ in ()).throw(PermissionError("busy"))
                        if self.name == "scan.lock" else real_unlink(self, missing_ok=missing_ok))
    with pytest.raises(ValueError, match="もう一度"):
        library.book_restore({"undo": result["undo"]})
    assert result["undo"] in library.trashed and folder.is_dir() and not (root / "alpha").exists()
    monkeypatch.undo()
    real_rename = Path.rename
    seen = []

    def rename(self, target):
        seen.append((self / "scan.lock").exists())
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    assert library.book_restore({"undo": result["undo"]}) == {"id": "alpha"}
    assert seen == [False]


def test_register_cleanup_failure_after_saving_book_completes_registration(register_app, monkeypatch):
    root, make = register_app
    library = make()
    library.register_start({})
    wait_stage(library, "needs_input")
    real_release = library._register_release

    def release(reg):
        real_release(reg)
        raise OSError("sharing violation")

    monkeypatch.setattr(library, "_register_release", release)
    first = library.register_confirm({"title": "手で入れた"})
    assert first["stage"] == "done" and library.warnings
    books = [p for p in root.iterdir() if (p / "book.json").is_file()]
    assert len(books) == 1 and first["result"]["id"] == books[0].name


def test_register_cleanup_warns_when_work_folder_remains(register_app, monkeypatch):
    root, make = register_app
    library = make()
    library.register_start({})
    wait_stage(library, "needs_input")
    reg = library.registration
    monkeypatch.setattr(app.shutil, "rmtree", lambda *a, **k: None)
    library._register_cleanup(reg)
    assert reg.work.exists()
    assert library.warnings.count("登録の作業フォルダを片付けられませんでした") == 1
    monkeypatch.undo()
    library.register_cancel()


def test_register_finish_resend_returns_recorded_book(register_app, monkeypatch):
    root, make = register_app
    library = make()
    library.register_start({})
    wait_stage(library, "needs_input")
    reg = library.registration
    library._register_finish(reg, {"title": "一冊目"}, "manual", [])
    first = reg.result["id"]
    # 後片付けのやり直しの再送では、新しい本を作らない。
    reg.stage = "needs_input"
    library._register_finish(reg, {"title": "一冊目"}, "manual", [])
    assert reg.result == {"id": first} and reg.stage == "done"
    assert len([p for p in root.iterdir() if (p / "book.json").is_file()]) == 1


def test_register_replace_cover_restores_cover_when_book_json_fails(register_app, monkeypatch):
    root, make = register_app
    library = make()
    path = make_book(root, "alpha", "アルファ")
    (path / "cover").mkdir()
    old_bytes = b"old-front"
    (path / "cover" / "front.jpg").write_bytes(old_bytes)
    original = path / "cover" / "original" / "front.jpg"
    original.parent.mkdir()
    original.write_bytes(b"old-original")
    real_write = app.write_json

    def write_json(target, data):
        if Path(target).name == "book.json":
            raise OSError("disk full")
        return real_write(target, data)

    monkeypatch.setattr(app, "write_json", write_json)
    library.register_start({"book": "alpha"})
    reg = library.registration
    wait_until(lambda: reg.error is not None)
    assert (path / "cover" / "front.jpg").read_bytes() == old_bytes
    assert original.read_bytes() == b"old-original"
    assert not list((path / "cover").rglob("*.tmp")) and reg.stage != "done"
    library.register_cancel()
    # 前の表紙がなかったときは、新しく置いた画像を消す。
    (path / "cover" / "front.jpg").unlink()
    original.unlink()
    library.register_start({"book": "alpha"})
    reg = library.registration
    wait_until(lambda: reg.error is not None)
    assert not (path / "cover" / "front.jpg").exists()
    assert not original.exists()
    library.register_cancel()


def test_register_ndl_outage_does_not_send_images_to_haiku(register_app, monkeypatch):
    root, make = register_app
    library = make()
    monkeypatch.setattr(bookinfo, "read_isbn", lambda image: ISBN_FOR_TEST)

    def down(isbn, **kw):
        raise bookinfo.LookupFailed("OSError")

    monkeypatch.setattr(bookinfo, "lookup_ndl", down)
    library.register_start({})
    status = wait_stage(library, "needs_input")
    assert "国立国会図書館サーチにつながらなかった" in status["error"]
    assert status["isbn"] == ISBN_FOR_TEST and status["source"] == "manual"
    done = library.register_confirm({"title": "手で入れた"})
    assert app.read_json(root / done["result"]["id"] / "book.json", {})["isbn"] == ISBN_FOR_TEST


# ---- 処理の進み具合（/api/book/progress）----

PROGRESS_BASE = 1_700_000_000  # Windows は 1970 年ごろの時刻をローカル時刻に直せないことがある


def progress_book(tmp_path, fake=None, **options):
    library = app.App(tmp_path, book="one", process_command=None if fake is None else fake.command, **options)
    path = tmp_path / "one"
    for shot, label in (("0001", "1"), ("0002", "2"), ("0003", "3"), ("0004", "4")):
        add_page(path, shot, label, TODAY)
    make_raw(path, "0001", "0002", "0003", "0004")
    for shot in ("0001", "0002", "0003", "0004"):
        os.utime(path / "raw" / f"{shot}.jpg", (PROGRESS_BASE + 100, PROGRESS_BASE + 100))
    return library, path


def put(path, kind, name, when, ext="png"):
    folder = path / kind
    folder.mkdir(exist_ok=True)
    file = folder / f"{name}.{ext}"
    file.write_text("x", encoding="utf-8")
    os.utime(file, (PROGRESS_BASE + when, PROGRESS_BASE + when))


def stages_of(info, shot):
    (spread,) = [row for row in info["spreads"] if row["shot"] == shot]
    return spread["pages"][0]["stages"]


def finish_progress_pages(path, shots=("0001", "0002", "0003", "0004")):
    for shot in shots:
        put(path, "pages", shot, 200)
        put(path, "layout", shot, 210, "json")
        put(path, "html", shot, 250, "html")
    log = path / "logs" / "process.jsonl"
    log.parent.mkdir(exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        stream.write(process_issues_line(260, shots) + "\n")


def progress_page_inputs(path, *, html_at=230):
    finish_progress_pages(path)
    png = path / "pages" / "0001.png"
    png.write_bytes(cv2.imencode(".png", np.zeros((8, 8, 3), np.uint8))[1].tobytes())
    os.utime(png, (PROGRESS_BASE + 200, PROGRESS_BASE + 200))
    sha256 = app.page_input.page_sha256(png)
    lines = [{"id": "l0", "text": "text", "box": [0, 0, 8, 4], "confidence": 1, "vertical": False}]
    layout = path / "layout" / "0001.json"
    app.write_json(layout, {"source": {"bytes": png.stat().st_size, "sha256": sha256}, "lines": lines})
    os.utime(layout, (PROGRESS_BASE + 220, PROGRESS_BASE + 220))
    html = path / "html" / "0001.html"
    html.write_text(f"<meta content='{app.page_input.html_input(sha256, lines)}' name='rebuild-input'>", encoding="utf-8")
    os.utime(html, (PROGRESS_BASE + html_at, PROGRESS_BASE + html_at))
    put(path, "html", "0001.refine", html_at - 1, "json")
    return png


def test_shelf_json_stays_stable_during_progress(tmp_path, fake_process, monkeypatch):
    library, _ = progress_book(tmp_path, fake_process)
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send
    processor = library.processor("one")
    try:
        processor.enqueue(["0001"])
        wait_until(lambda: bool(fake_process.calls()))
        status, _, first = send("GET", "/api/shelf")
        assert status == 200
        before = library.book_progress("one")["now"]
        with processor.changed:
            processor.started_at -= 5
            processor.step_started -= 5
        after = library.book_progress("one")["now"]
        assert after["elapsed_s"] > before["elapsed_s"]
        assert after["step_elapsed_s"] > before["step_elapsed_s"]
        status, _, second = send("GET", "/api/shelf")
        assert status == 200 and second == first
        processing = json.loads(second)["books"][0]["processing"]
        assert processing["running"]
        assert "elapsed_s" not in processing and "step_elapsed_s" not in processing
    finally:
        fake_process.gate.touch()
        processor.close(5)


def test_progress_page_states_follow_files(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    # 0001: 補正から再現まで済み。refine の記録と確認一覧もある。
    put(path, "pages", "0001", 200)
    put(path, "layout", "0001", 210, "json")
    put(path, "html", "0001", 220, "html")
    put(path, "html", "0001.refine", 219, "json")
    app.write_json(path / "logs" / "app_issues.json", {"shots": {"0001": datetime.fromtimestamp(PROGRESS_BASE + 230, timezone.utc).isoformat()}}) \
        if (path / "logs").mkdir(exist_ok=True) is None else None
    # 0002: 補正だけ済み。
    put(path, "pages", "0002", 200)
    # 0003: 撮り直し後で、補正の出力が raw より古い。
    put(path, "pages", "0003", 50)
    put(path, "layout", "0003", 210, "json")
    # 0004: layout が png より古い。
    put(path, "pages", "0004", 200)
    put(path, "layout", "0004", 150, "json")
    info = library.book_progress("one")
    assert stages_of(info, "0001") == {"correct": "done", "ocr": "done", "rebuild": "done", "refine": "done",
                                       "issues": "done"}
    assert stages_of(info, "0002") == {"correct": "done", "ocr": "waiting", "rebuild": "waiting",
                                       "refine": "waiting", "issues": "waiting"}
    third = stages_of(info, "0003")
    assert third["correct"] == "stale" and third["ocr"] == "stale" and third["rebuild"] == "waiting"
    assert stages_of(info, "0004")["ocr"] == "stale"
    assert info["counts"] == {"correct": 3, "ocr": 1, "rebuild": 1, "refine": 1, "issues": 1}
    assert info["total_pages"] == 4 and info["state"] == "off" and info["no_process"] is True
    first = info["spreads"][0]
    assert first["label"] == "p.1" and first["pages"][0]["updated"]["correct"] is not None
    assert first["pages"][0]["updated"]["issues"] is not None
    assert info["spreads"][1]["pages"][0]["updated"]["ocr"] is None
    assert [stage["key"] for stage in info["stages"]] == ["correct", "ocr", "rebuild", "refine", "issues"]


def test_progress_issues_do_not_hide_old_refine_sidecar(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    put(path, "pages", "0001", 200)
    put(path, "layout", "0001", 210, "json")
    put(path, "html", "0001", 240, "html")
    (path / "logs").mkdir(exist_ok=True)
    checked = datetime.fromtimestamp(PROGRESS_BASE + 250, timezone.utc).isoformat()
    app.write_json(path / "logs" / "app_issues.json", {"shots": {"0001": checked}})
    assert stages_of(library.book_progress("one"), "0001")["refine"] == "done"

    put(path, "html", "0001.refine", 220, "json")
    html = path / "html" / "0001.html"
    html.write_text("<meta name='rebuild' content='haiku'>", encoding="utf-8")
    os.utime(html, (PROGRESS_BASE + 240, PROGRESS_BASE + 240))
    stages = stages_of(library.book_progress("one"), "0001")
    assert stages["rebuild"] == "done" and stages["refine"] == "stale"


@pytest.mark.parametrize("html_at", (215, 230))
def test_progress_reuses_ocr_and_html_after_identical_correction(tmp_path, html_at):
    library, path = progress_book(tmp_path)
    png = progress_page_inputs(path, html_at=html_at)
    png.write_bytes(png.read_bytes())
    os.utime(png, (PROGRESS_BASE + 280, PROGRESS_BASE + 280))

    info = library.book_progress("one")
    assert set(stages_of(info, "0001").values()) == {"done"}
    assert info["state"] == "done" and info["can_retry"] is False
    with pytest.raises(app.Conflict):
        library.progress_retry({"book": "one"})


def test_progress_retries_ocr_and_html_when_corrected_image_changes(tmp_path, monkeypatch):
    library, path = progress_book(tmp_path)
    png = progress_page_inputs(path)
    os.utime(png, (PROGRESS_BASE + 280, PROGRESS_BASE + 280))
    assert stages_of(library.book_progress("one"), "0001")["ocr"] == "done"
    png.write_bytes(cv2.imencode(".png", np.full((8, 8, 3), 255, np.uint8))[1].tobytes())
    os.utime(png, (PROGRESS_BASE + 300, PROGRESS_BASE + 300))
    enqueued = []
    monkeypatch.setattr(library.processor("one"), "enqueue", enqueued.extend)

    info = library.book_progress("one")
    assert stages_of(info, "0001") == {"correct": "done", "ocr": "stale", "rebuild": "stale",
                                       "refine": "stale", "issues": "stale"}
    assert info["state"] == "waiting" and info["can_retry"] is True
    assert library.progress_retry({"book": "one"})["shots"] == enqueued == ["0001"]


def test_progress_only_hashes_older_outputs_and_reuses_hashes(tmp_path, monkeypatch):
    library, path = progress_book(tmp_path)
    png = progress_page_inputs(path)
    fingerprint = app.ocr.source_fingerprint
    html_input = app.page_input.html_input
    hashed = []
    hashed_layouts = []

    def record_hash(image):
        hashed.append(image)
        return fingerprint(image)

    def record_layout_hash(sha256, lines):
        hashed_layouts.append(sha256)
        return html_input(sha256, lines)

    monkeypatch.setattr(app.ocr, "source_fingerprint", record_hash)
    monkeypatch.setattr(app.page_input, "html_input", record_layout_hash)
    assert library.book_progress("one")["state"] == "done"
    assert hashed == [] and hashed_layouts == []

    os.utime(png, (PROGRESS_BASE + 280, PROGRESS_BASE + 280))
    html = path / "html" / "0001.html"
    os.utime(html, (PROGRESS_BASE + 215, PROGRESS_BASE + 215))
    assert library.book_progress("one")["state"] == "done" and hashed == [png]
    assert library.book_progress("one")["state"] == "done" and hashed == [png]
    assert hashed_layouts == [app.page_input.page_sha256(png)]

    raw = path / "raw" / "0001.jpg"
    os.utime(raw, (PROGRESS_BASE + 300, PROGRESS_BASE + 300))
    assert stages_of(library.book_progress("one"), "0001")["ocr"] == "stale"
    # raw が新しい補正だけ、raw の中身を確かめる（補正が再利用されるか）。OCR 側の確認は増えない。
    assert hashed == [png, raw]
    assert len(hashed_layouts) == 1


def test_progress_rejects_mismatched_html_and_malformed_layout(tmp_path):
    library, path = progress_book(tmp_path)
    png = progress_page_inputs(path)
    layout_path = path / "layout" / "0001.json"
    layout = app.read_json(layout_path, {})
    layout["lines"][0]["text"] = "different text"
    app.write_json(layout_path, layout)
    os.utime(layout_path, (PROGRESS_BASE + 240, PROGRESS_BASE + 240))
    stages = stages_of(library.book_progress("one"), "0001")
    assert stages["ocr"] == "done" and stages["rebuild"] == "stale"

    del layout["lines"][0]["box"]
    app.write_json(layout_path, layout)
    os.utime(layout_path, (PROGRESS_BASE + 240, PROGRESS_BASE + 240))
    os.utime(png, (PROGRESS_BASE + 280, PROGRESS_BASE + 280))
    assert stages_of(library.book_progress("one"), "0001")["ocr"] == "stale"


@pytest.mark.parametrize("changed", ("raw", "html"))
def test_progress_direct_process_issues_require_fresh_log_entry(tmp_path, changed):
    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    assert not (path / "logs" / "app_issues.json").exists()
    info = library.book_progress("one")
    assert stages_of(info, "0001")["issues"] == "done"
    assert stages_of(info, "0002")["issues"] == "waiting"

    extension = "jpg" if changed == "raw" else "html"
    put(path, changed, "0001", 300, extension)
    assert stages_of(library.book_progress("one"), "0001")["issues"] != "done"


def test_progress_uses_newer_of_app_record_and_direct_process_record(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001", "0002"))
    log = path / "logs" / "process.jsonl"
    log.write_text(process_issues_line(260, ("0002",)) + "\n", encoding="utf-8")
    old = datetime.fromtimestamp(PROGRESS_BASE + 50, timezone.utc).isoformat()
    app.write_json(path / "logs" / "app_issues.json", {"shots": {"0001": old}})
    info = library.book_progress("one")
    # 古い形式の記録は html より前なら使えるが、raw より前なので古い。
    assert stages_of(info, "0001")["issues"] in ("stale", "waiting")
    log.write_text(process_issues_line(260, ("0001",)) + "\n", encoding="utf-8")
    info = library.book_progress("one")
    assert stages_of(info, "0001")["issues"] == "done" and stages_of(info, "0001")["refine"] == "done"
    assert stages_of(info, "0002")["issues"] == "waiting"


def test_progress_direct_process_issues_compare_html_with_end_time(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    log = path / "logs" / "process.jsonl"
    log.write_text(process_issues_line(260, ("0001",), elapsed=40) + "\n", encoding="utf-8")
    put(path, "html", "0001", 280, "html")
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"
    put(path, "html", "0001", 310, "html")
    assert stages_of(library.book_progress("one"), "0001")["issues"] != "done"
    put(path, "raw", "0001", 270, "jpg")
    put(path, "html", "0001", 280, "html")
    assert stages_of(library.book_progress("one"), "0001")["issues"] != "done"


def progress_with_direct_log(tmp_path, line):
    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    (path / "logs" / "process.jsonl").write_text(line + "\n", encoding="utf-8")
    return library, path


def set_time(path, kind, name, when, ext):
    file = path / kind / f"{name}.{ext}"
    os.utime(file, (PROGRESS_BASE + when, PROGRESS_BASE + when))


def set_chain(path, raw, png, layout, html):
    for kind, name, when, ext in (("raw", "0001", raw, "jpg"), ("pages", "0001", png, "png"),
                                  ("layout", "0001", layout, "json"), ("html", "0001", html, "html")):
        set_time(path, kind, name, when, ext)


def test_progress_direct_process_subsecond_start_compares_with_raw(tmp_path):
    line = process_issues_line(260.5, ("0001",), elapsed=0.3, finished=260.9)
    library, path = progress_with_direct_log(tmp_path, line)
    set_chain(path, 260.1, 260.2, 260.3, 260.4)
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"
    set_chain(path, 260.8, 260.85, 260.86, 260.87)
    stages = stages_of(library.book_progress("one"), "0001")
    assert stages["rebuild"] == "done" and stages["issues"] != "done"


def test_progress_direct_process_finished_time_covers_html_written_in_same_run(tmp_path):
    # time + elapsed_s は 260.5 + 0.2 = 260.7 だが、実際の終わり（finished）は 260.9。
    line = process_issues_line(260.5, ("0001",), elapsed=0.2, finished=260.9)
    library, path = progress_with_direct_log(tmp_path, line)
    set_time(path, "html", "0001", 260.85, "html")
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"
    set_time(path, "html", "0001", 261.5, "html")
    assert stages_of(library.book_progress("one"), "0001")["issues"] != "done"


def test_progress_direct_process_old_second_format_does_not_accept_same_second_raw(tmp_path):
    line = process_issues_line(260, ("0001",), elapsed=0.3)
    library, path = progress_with_direct_log(tmp_path, line)
    set_chain(path, 260.05, 260.1, 260.15, 260.2)
    stages = stages_of(library.book_progress("one"), "0001")
    assert stages["rebuild"] == "done" and stages["issues"] != "done"
    set_chain(path, 259.9, 260.0, 260.1, 260.2)
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"


def test_progress_app_record_with_end_time_is_compared_with_html(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    (path / "logs" / "process.jsonl").unlink()
    zone = timezone.utc

    def record(start, end):
        stamp = lambda when: datetime.fromtimestamp(PROGRESS_BASE + when, zone).isoformat()
        app.write_json(path / "logs" / "app_issues.json", {"shots": {"0001": {"start": stamp(start), "end": stamp(end)}}})

    record(200, 270)
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"
    assert app.read_issued(path) == {"0001": PROGRESS_BASE + 200}
    # 記録の終わりより後に html が作り直された（確認一覧の前で失敗した直接実行）。
    set_time(path, "html", "0001", 300, "html")
    assert stages_of(library.book_progress("one"), "0001")["issues"] != "done"
    # 古い形式（開始時刻だけ）は終わりを持たず、同じバッチの html と区別できない。
    app.write_json(path / "logs" / "app_issues.json",
                   {"shots": {"0001": datetime.fromtimestamp(PROGRESS_BASE + 200, zone).isoformat()}})
    # html が記録の開始より後で、処理ログもない: 済みにしない。
    assert stages_of(library.book_progress("one"), "0001")["issues"] != "done"
    # 処理ログにそのページの issues の成功の記録（開始が raw 以降、終わりが html 以降）がある: 済み。
    (path / "logs" / "process.jsonl").write_text(
        process_issues_line(280, ("0001",), elapsed=30, finished=310) + "\n", encoding="utf-8")
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"
    # html が記録の開始以前: 処理ログがなくても済み。
    (path / "logs" / "process.jsonl").unlink()
    app.write_json(path / "logs" / "app_issues.json",
                   {"shots": {"0001": datetime.fromtimestamp(PROGRESS_BASE + 320, zone).isoformat()}})
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"


def test_record_issued_writes_start_and_end(tmp_path, fake_process):
    library, path = progress_book(tmp_path, fake_process)
    (path / "logs").mkdir(exist_ok=True)
    started = datetime.fromtimestamp(PROGRESS_BASE + 200, timezone.utc).isoformat()
    app.write_json(path / "logs" / "app_issues.json", {"shots": {"0002": started}})
    with library.processor("one").changed:
        library.processor("one")._record_issued(["0001", "0002"], datetime.fromtimestamp(PROGRESS_BASE + 300, timezone.utc).isoformat())
    rows = app.read_json(path / "logs" / "app_issues.json", {})["shots"]
    assert set(rows["0001"]) == {"start", "end"} and rows["0002"]["start"].startswith(rows["0001"]["start"][:10])
    assert app.session_time(rows["0001"]["end"]) >= app.session_time(rows["0001"]["start"])
    assert app.read_issued(path)["0001"] == PROGRESS_BASE + 300


def test_progress_refine_sidecar_matches_content_hash(tmp_path):
    import hashlib

    import refine

    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    html = path / "html" / "0001.html"
    html.write_text("<meta name='rebuild' content='haiku'><p>本文</p>", encoding="utf-8")
    os.utime(html, (PROGRESS_BASE + 250, PROGRESS_BASE + 250))
    base = hashlib.sha256(refine.strip_refine(html.read_text(encoding="utf-8")).encode("utf-8")).hexdigest()
    sidecar = path / "html" / "0001.refine.json"
    app.write_json(sidecar, {"base_sha256": base})
    os.utime(sidecar, (PROGRESS_BASE + 100, PROGRESS_BASE + 100))
    info = library.book_progress("one")
    stages = stages_of(info, "0001")
    assert stages["refine"] == "done" and stages["issues"] == "done"
    assert info["can_retry"] is False

    app.write_json(sidecar, {"base_sha256": "0" * 64})
    os.utime(sidecar, (PROGRESS_BASE + 101, PROGRESS_BASE + 101))
    stages = stages_of(library.book_progress("one"), "0001")
    assert stages["refine"] == "stale" and stages["issues"] == "stale"


@pytest.mark.parametrize("haiku", (False, True))
def test_progress_ignores_old_refine_sidecar_for_non_haiku_html(tmp_path, haiku):
    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    put(path, "html", "0001.refine", 100, "json")
    html = path / "html" / "0001.html"
    html.write_text("<meta name='rebuild' content='haiku'>" if haiku else "<p>画像のページ</p>", encoding="utf-8")
    os.utime(html, (PROGRESS_BASE + 250, PROGRESS_BASE + 250))
    stages = stages_of(library.book_progress("one"), "0001")
    if haiku:
        assert stages["refine"] == "stale" and stages["issues"] == "stale"
    else:
        assert stages["refine"] == "done" and stages["issues"] == "done"
        assert library.book_progress("one")["spreads"][0]["pages"][0]["stages"]["issues"] == "done"


def test_book_pages_keep_reproduction_when_identical_png_is_rewritten(tmp_path, monkeypatch):
    library, path = progress_book(tmp_path, no_process=True)
    png = progress_page_inputs(path)
    os.utime(png, (PROGRESS_BASE + 280, PROGRESS_BASE + 280))
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send

    def first_page():
        entries = json.loads(send("GET", "/api/book/pages?book=one")[2])["entries"]
        return next(row for row in entries if row["type"] == "page" and row["page"] == "0001")

    row = first_page()
    assert not row["processing"] and row["html"].startswith("/book/one/html/0001.html?")
    png.write_bytes(cv2.imencode(".png", np.full((8, 8, 3), 255, np.uint8))[1].tobytes())
    os.utime(png, (PROGRESS_BASE + 300, PROGRESS_BASE + 300))
    assert first_page()["processing"]


def issues_line_with_hash(path, when, shots_pages, *, finished=None):
    """html の sha256 を持つ確認一覧の成功の記録（新しい形式）。"""
    import hashlib

    line = json.loads(process_issues_line(when, shots_pages, finished=finished))
    line["steps"]["issues"]["html_sha256"] = {
        page: hashlib.sha256((path / "html" / f"{page}.html").read_bytes()).hexdigest() for page in shots_pages
    }
    return json.dumps(line)


def test_progress_issues_success_is_tied_to_the_html_that_was_read(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    html = path / "html" / "0001.html"
    html.write_text("<p>確認した html</p>", encoding="utf-8")
    os.utime(html, (PROGRESS_BASE + 250, PROGRESS_BASE + 250))
    log = path / "logs" / "process.jsonl"
    # 実行 A の終わり（Markdown のあと）は、別の直接実行 B が html を作り直した時刻より後。
    log.write_text(issues_line_with_hash(path, 240, ("0001",), finished=400) + "\n", encoding="utf-8")
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"

    # B が html を作り直して確認一覧の前で止まった。A の範囲に入るが、読んだ html とは違うので済みにしない。
    html.write_text("<p>作り直した html</p>", encoding="utf-8")
    os.utime(html, (PROGRESS_BASE + 300, PROGRESS_BASE + 300))
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "waiting"

    # 識別のない古い記録は、今までどおり時刻で比べる。
    log.write_text(process_issues_line(240, ("0001",), finished=400) + "\n", encoding="utf-8")
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"


def test_progress_hashed_log_record_overrides_app_record(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    html = path / "html" / "0001.html"
    html.write_text("<p>確認した html</p>", encoding="utf-8")
    os.utime(html, (PROGRESS_BASE + 250, PROGRESS_BASE + 250))
    stamp = lambda when: datetime.fromtimestamp(PROGRESS_BASE + when, timezone.utc).isoformat()
    # 新しい形式のアプリの記録（終わりが html より後）。
    app.write_json(path / "logs" / "app_issues.json", {"shots": {"0001": {"start": stamp(240), "end": stamp(400)}}})
    log = path / "logs" / "process.jsonl"
    log.write_text(issues_line_with_hash(path, 240, ("0001",), finished=400) + "\n", encoding="utf-8")
    assert stages_of(library.book_progress("one"), "0001")["issues"] == "done"

    # A の処理中に直接実行 B が html を作り直した。アプリの記録は html より後でも、ハッシュが不一致なら済みにしない。
    html.write_text("<p>作り直した html</p>", encoding="utf-8")
    os.utime(html, (PROGRESS_BASE + 300, PROGRESS_BASE + 300))
    app.write_json(path / "logs" / "app_issues.json", {"shots": {"0001": {"start": stamp(240), "end": stamp(400)}}})
    assert stages_of(library.book_progress("one"), "0001")["issues"] != "done"


def test_progress_correct_is_done_when_raw_is_resaved_with_same_content(tmp_path):
    from correct import CROP_VERSION

    library, path = progress_book(tmp_path, no_process=True)
    finish_progress_pages(path, ("0001",))
    raw = path / "raw" / "0001.jpg"
    png = path / "pages" / "0001.png"
    put(path, "pages", "0001", 200)
    stem = "0001"
    source = app.ocr.source_fingerprint(raw)
    app.write_json(path / "pages" / "pages.json", {stem: {
        "complete": True, "source": source, "crop_version": CROP_VERSION, "guide": None, "pages": [{"id": stem}],
    }})
    os.utime(raw, (PROGRESS_BASE + 300, PROGRESS_BASE + 300))
    assert stages_of(library.book_progress("one"), "0001")["correct"] == "done"

    # ガイドが記録と違えば補正は作り直されるので、今までどおり stale。
    app.write_json(path / "raw" / "guides.json", {"0001": 0.5})
    os.utime(path / "raw" / "guides.json", (PROGRESS_BASE + 301, PROGRESS_BASE + 301))
    assert stages_of(library.book_progress("one"), "0001")["correct"] == "stale"
    (path / "raw" / "guides.json").unlink()
    assert stages_of(library.book_progress("one"), "0001")["correct"] == "done"

    # raw の中身が違えば stale。
    raw.write_bytes(raw.read_bytes() + b"x")
    os.utime(raw, (PROGRESS_BASE + 302, PROGRESS_BASE + 302))
    assert stages_of(library.book_progress("one"), "0001")["correct"] == "stale"
    assert png.is_file()


def test_progress_retries_retake_until_issues_succeed_for_that_page(tmp_path, monkeypatch):
    library, path = progress_book(tmp_path)
    finish_progress_pages(path)
    put(path, "raw", "0001", 300, "jpg")
    put(path, "pages", "0001", 301)
    put(path, "layout", "0001", 302, "json")
    put(path, "html", "0001", 303, "html")
    put(path, "html", "0002", 315, "html")
    log = path / "logs" / "process.jsonl"
    with log.open("a", encoding="utf-8") as stream:
        stream.write(process_issues_line(310, ("0001",), ok=False) + "\n")
        for at in range(320, 332):
            stream.write(process_issues_line(at, ("0002",)) + "\n")
        stream.write("{broken\n")
    report = path / "review" / "issues.json"
    report.parent.mkdir(exist_ok=True)
    app.write_json(report, {"version": 1, "pages_checked": ["0001", "0002"], "pages": []})
    os.utime(report, (PROGRESS_BASE + 350, PROGRESS_BASE + 350))
    enqueued = []
    monkeypatch.setattr(library.processor("one"), "enqueue", enqueued.extend)

    info = library.book_progress("one")
    assert stages_of(info, "0001")["issues"] == "waiting"
    assert stages_of(info, "0002")["issues"] == "done"
    assert info["state"] == "waiting" and info["can_retry"]
    assert library.progress_retry({"book": "one"})["shots"] == enqueued == ["0001"]

    with log.open("a", encoding="utf-8") as stream:
        stream.write(process_issues_line(360, ("0001",)) + "\n")
        stream.write(process_issues_line(295, ("0001",)) + "\n")
    info = library.book_progress("one")
    assert stages_of(info, "0001")["issues"] == "done"
    assert info["state"] == "done" and not info["can_retry"]


def test_progress_caches_issue_times_until_process_log_changes(tmp_path, monkeypatch):
    log = tmp_path / "logs" / "process.jsonl"
    log.parent.mkdir()
    log.write_text(process_issues_line(260, ("0001",)) + "\n", encoding="utf-8")
    os.utime(log, (PROGRESS_BASE + 260, PROGRESS_BASE + 260))
    read_tail = app._process_log_tail
    reads = []

    def track_read(stream, size, window):
        reads.append(size)
        return read_tail(stream, size, window)

    monkeypatch.setattr(app, "_process_log_tail", track_read)
    assert set(app._read_process_issue_times(tmp_path)) == {"0001"}
    assert set(app._read_process_issue_times(tmp_path)) == {"0001"}
    assert len(reads) == 1

    log.write_text(process_issues_line(261, ("0002",)) + "\n", encoding="utf-8")
    os.utime(log, (PROGRESS_BASE + 261, PROGRESS_BASE + 261))
    assert set(app._read_process_issue_times(tmp_path)) == {"0002"}
    assert reads == [log.stat().st_size] * 2


def test_progress_includes_raw_only_shots_and_skips_excluded(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    make_raw(path, "0005")
    (path / app.EXCLUDED_DIR / "0009").mkdir(parents=True)
    make_raw(path / app.EXCLUDED_DIR / "0009", "0009")
    info = library.book_progress("one")
    assert [row["shot"] for row in info["spreads"]] == ["0001", "0002", "0003", "0004", "0005"]
    assert info["total_pages"] == 4
    assert info["spreads"][-1]["pages"][0]["stages"]["correct"] == "waiting"


def test_progress_running_failed_and_recovery(tmp_path, fake_process, monkeypatch):
    library, path = progress_book(tmp_path, fake_process)
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    processor = library.processor("one")
    processor.enqueue(["0001", "0002"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    info = library.book_progress("one")
    now = info["now"]
    assert info["state"] == "running" and now["kind"] == "batch" and now["shots"] == ["0001", "0002"]
    assert now["step"] == "correct" and "export" not in now["steps"] and now["steps"][0] == "correct"
    assert now["elapsed_s"] is not None and now["step_elapsed_s"] is not None and now["eta_s"] is None
    assert stages_of(info, "0001")["correct"] == "running" and stages_of(info, "0003")["correct"] == "waiting"
    assert stages_of(info, "0002")["ocr"] == "waiting"
    fake_process.gate.touch()
    wait_idle(processor, done=1)
    # 失敗: 止まった工程が failed、状態は failed。
    monkeypatch.setenv("FAKE_MODE", "fail")
    processor.enqueue(["0003", "0004"])
    wait_idle(processor, failed=1)
    info = library.book_progress("one")
    assert info["state"] == "failed" and info["now"] is None
    assert info["error"]["step"] == "rebuild" and info["error"]["shots"] == ["0003", "0004"]
    assert "rebuild で止まりました" in info["error"]["message"]
    assert stages_of(info, "0003")["rebuild"] == "failed" and stages_of(info, "0001")["rebuild"] == "waiting"
    status = processor.status()
    assert status["failed_shots"] == ["0003", "0004"] and status["failed_step"] == "rebuild"
    # 一部の撮影が後のバッチで成功すると、その撮影だけ外れる。
    monkeypatch.setenv("FAKE_MODE", "ok")
    processor.enqueue(["0003"])
    wait_idle(processor, done=2)
    assert processor.status()["failed_shots"] == ["0004"]
    processor.enqueue(["0004"])
    wait_idle(processor, done=3)
    status = processor.status()
    assert status["failed_shots"] == [] and status["failed_step"] is None
    finish_progress_pages(path)
    info = library.book_progress("one")
    assert info["state"] == "done" and info["error"] is None
    processor.close(5)


def test_progress_keeps_failed_step_per_shot(tmp_path, fake_process, monkeypatch):
    library, _ = progress_book(tmp_path, fake_process)
    processor = library.processor("one")
    try:
        monkeypatch.setenv("FAKE_MODE", "fail_ocr")
        processor.enqueue(["0001"])
        wait_idle(processor, failed=1)
        monkeypatch.setenv("FAKE_MODE", "fail")
        processor.enqueue(["0002"])
        wait_idle(processor, failed=2)
        status = processor.status()
        assert status["failed_shots"] == ["0001", "0002"] and status["failed_step"] == "rebuild"
        assert status["failed_steps"] == {"0001": "ocr", "0002": "rebuild"}
        info = library.book_progress("one")
        assert info["error"]["steps"] == status["failed_steps"]
        assert stages_of(info, "0001")["ocr"] == "failed"
        assert stages_of(info, "0001")["rebuild"] == "waiting"
        assert stages_of(info, "0002")["rebuild"] == "failed"

        monkeypatch.setenv("FAKE_MODE", "ok")
        processor.enqueue(["0002"])
        wait_idle(processor, done=1)
        assert processor.status()["failed_steps"] == {"0001": "ocr"}
        error = library.book_progress("one")["error"]
        assert error["step"] == "ocr" and "ocr で止まりました" in error["message"]
    finally:
        processor.close(5)


def test_progress_empty_finalize_clears_excluded_shot_failure(tmp_path, fake_process, monkeypatch):
    library = app.App(tmp_path, book="one", process_command=fake_process.command)
    make_raw(tmp_path / "one", "0001")
    processor = library.processor("one")
    try:
        monkeypatch.setenv("FAKE_MODE", "fail")
        processor.enqueue(["0001"])
        wait_idle(processor, failed=1)
        assert processor.status()["failed_steps"] == {"0001": "rebuild"}

        library.review_exclude({"book": "one", "shot": "0001"})
        wait_idle(processor, done=1, failed=1)
        assert processor.status()["failed_steps"] == {}
        info = library.book_progress("one")
        assert info["state"] == "done" and info["error"] is None and info["spreads"] == []
        assert len(fake_process.calls()) == 1
    finally:
        processor.close(5)


def test_progress_ledger_batch_failure_marks_page_issues(tmp_path, fake_process, monkeypatch):
    library, _ = progress_book(tmp_path, fake_process)
    monkeypatch.setenv("FAKE_MODE", "fail_late")
    processor = library.processor("one")
    try:
        processor.enqueue(["0002"])
        wait_idle(processor, failed=1)
        info = library.book_progress("one")
        assert info["error"]["step"] == "ledger"
        assert stages_of(info, "0002")["issues"] == "failed"
        assert stages_of(info, "0001")["issues"] == "waiting"
    finally:
        processor.close(5)


def test_progress_running_takes_priority_while_retrying(tmp_path, fake_process, monkeypatch):
    library, _ = progress_book(tmp_path, fake_process)
    monkeypatch.setenv("FAKE_MODE", "fail")
    processor = library.processor("one")
    try:
        processor.enqueue(["0001"])
        wait_idle(processor, failed=1)
        assert library.book_progress("one")["state"] == "failed"

        monkeypatch.setenv("FAKE_MODE", "ok")
        monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
        library.progress_retry({"book": "one"})
        wait_until(lambda: len(fake_process.calls()) >= 2)
        info = library.book_progress("one")
        assert info["state"] == "running" and "0001" in info["now"]["shots"]
        assert info["error"]["shots"] == ["0001"]
    finally:
        fake_process.gate.touch()
        processor.close(5)


def test_progress_finalize_failure_and_state_order(tmp_path, fake_process, monkeypatch):
    library, path = progress_book(tmp_path, fake_process)
    finish_progress_pages(path)
    (path / "pdf").mkdir()
    (path / "pdf" / "book.pdf").write_bytes(b"%PDF")
    info = library.book_progress("one")
    assert info["state"] == "done" and info["finalize"]["state"] == "done"
    assert info["finalize"]["pdf"] == "/book/one/pdf/book.pdf" and info["finalize"]["markdown"] is None
    assert info["finalize"]["paper"] == "A4" and info["finalize"]["at"]
    # 仕上げの待ち、前回の残りの順。
    app.write_json(path / "logs" / "app_pending.json", {"finalize": True, "shots": ["0002"]}) \
        if (path / "logs").mkdir(exist_ok=True) is None else None
    info = library.book_progress("one")
    assert info["state"] == "finalize_pending" and info["interrupted"] == ["0002"]
    assert info["finalize"]["state"] == "pending"
    app.write_json(path / "logs" / "app_pending.json", {"finalize": False, "shots": ["0002"]})
    assert library.book_progress("one")["state"] == "waiting"
    (path / "logs" / "app_pending.json").unlink()
    # 仕上げの失敗: export で止まる。
    monkeypatch.setenv("FAKE_MODE", "fail_late")
    processor = library.processor("one")
    processor.finalize()
    wait_idle(processor, failed=1)
    info = library.book_progress("one")
    assert info["state"] == "failed" and info["finalize"]["state"] == "failed"
    assert info["error"]["step"] == "ledger" and info["error"]["shots"] == []
    # 仕上げが成功すると、仕上げの失敗が消える。
    monkeypatch.setenv("FAKE_MODE", "ok")
    processor.finalize()
    wait_idle(processor, done=1)
    assert processor.status()["finalize_failed_step"] is None
    assert library.book_progress("one")["state"] == "done"
    processor.close(5)


def process_line(time_text="2026-12-08T10:00:00+09:00", *, ok=True, argv=("--book", "one", "--pages=0001,0002", "--no-export"),
                 steps=(("correct", 10), ("ocr", 20)), error=None, cost=0.01, pages=("0001", "0002")):
    return json.dumps({"time": time_text, "argv": list(argv), "summary": {
        "ok": ok, "stopped_at": None if ok else "rebuild", "error": error, "pages": list(pages), "cost_usd": cost,
        "elapsed_s": sum(sec for _, sec in steps),
        "steps": [{"step": name, "ok": True, "elapsed_s": sec} for name, sec in steps]}}, ensure_ascii=False)


def process_issues_line(when, pages, *, ok=True, elapsed=None, finished=None):
    zone = timezone(timedelta(hours=9))
    recorded = datetime.fromtimestamp(PROGRESS_BASE + when, zone).isoformat()
    record = json.loads(process_line(recorded, ok=ok, pages=pages, steps=(("issues", 1),)))
    record["steps"] = {"issues": {"ok": ok, "pages": list(pages)}}
    if elapsed is not None:
        record["summary"]["elapsed_s"] = elapsed
    if finished is not None:
        record["finished"] = datetime.fromtimestamp(PROGRESS_BASE + finished, zone).isoformat()
    return json.dumps(record)


def test_progress_history_tail_skips_broken_lines_and_hides_paths(tmp_path):
    library, path = progress_book(tmp_path, no_process=True)
    (path / "logs").mkdir(exist_ok=True)
    lines = [process_line(f"2026-12-08T10:{index:02d}:00+09:00") for index in range(14)]
    lines.insert(5, "{broken")
    lines.insert(9, json.dumps({"summary": 3}))
    lines.insert(11, json.dumps({"time": "t", "summary": {"ok": "yes"}}))
    lines.append(process_line("2026-12-08T11:00:00+09:00", ok=False, error="rebuild で止まりました: C:\\secret\\x.png を読めません"))
    lines.append(process_line("2026-12-08T11:01:00+09:00", argv=("--book", "one"), pages=("0001", "0001L", "0002"),
                              steps=(("correct", 1), ("export", 2))))
    (path / "logs" / "process.jsonl").write_text("\n".join(lines) + "\n{partial", encoding="utf-8")
    history = library.book_progress("one")["history"]
    assert len(history) == 10
    assert history[0]["time"] == "2026-12-08T11:01:00+09:00" and history[0]["kind"] == "finalize"
    assert history[0]["spreads"] == 2 and history[0]["steps"][1] == {"step": "export", "ok": True, "elapsed_s": 2}
    assert history[1]["ok"] is False and history[1]["stopped_at"] == "rebuild"
    assert history[1]["error"] == "詳細は logs/process.jsonl を見てください"
    assert history[2]["kind"] == "batch" and history[2]["spreads"] == 2 and history[2]["error"] is None
    assert history[2]["cost_usd"] == 0.01 and history[2]["elapsed_s"] == 30
    assert [row["time"][-14:-9] for row in history[2:]] == [f"10:{index:02d}" for index in range(13, 5, -1)]
    assert app.read_process_history(path / "nowhere") == []
    # 大きな行が続いても、末尾の窓を広げて 10 件に届く。
    big = [process_line(f"2026-12-07T10:{index:02d}:00+09:00", pages=[f"{n:04d}" for n in range(4000)])
           for index in range(12)]
    assert len(("\n".join(big[-10:]) + "\n").encode("utf-8")) > app.PROGRESS_LOG_WINDOW[0]
    (path / "logs" / "process.jsonl").write_bytes(("\n".join(big) + "\n").encode("utf-8"))
    assert [row["time"] for row in app.read_process_history(path)] == [
        f"2026-12-07T10:{index:02d}:00+09:00" for index in range(11, 1, -1)
    ]


def test_progress_history_ignores_unrepresentable_numbers(tmp_path, monkeypatch):
    library, path = progress_book(tmp_path, no_process=True)
    (path / "logs").mkdir(exist_ok=True)
    normal = process_line("2026-12-08T10:00:00+09:00")
    huge = json.loads(process_line("2026-12-08T10:01:00+09:00"))
    huge["summary"]["elapsed_s"] = huge["summary"]["cost_usd"] = 10**399
    huge["summary"]["steps"][0]["elapsed_s"] = 10**399
    (path / "logs" / "process.jsonl").write_text(f"{normal}\n{json.dumps(huge)}\n", encoding="utf-8")
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    status, _, body = app.make_server(library, 8767).send("GET", "/api/book/progress?book=one")
    assert status == 200
    invalid, valid = json.loads(body)["history"]
    assert invalid["elapsed_s"] == 20 and invalid["cost_usd"] == 0
    assert invalid["steps"][0]["elapsed_s"] == 0
    assert valid["time"] == "2026-12-08T10:00:00+09:00" and valid["elapsed_s"] == 30


def test_progress_eta_uses_history(tmp_path, fake_process, monkeypatch):
    library, path = progress_book(tmp_path, fake_process)
    processor = library.processor("one")
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    processor.enqueue(["0001", "0002"])
    wait_until(lambda: processor.status()["running"] and fake_process.calls())
    assert library.book_progress("one")["now"]["eta_s"] is None
    names = [("correct", 10), ("ocr", 20), ("rebuild", 30), ("refine", 10), ("ledger", 2), ("issues", 6)]
    (path / "logs").mkdir(exist_ok=True)
    (path / "logs" / "process.jsonl").write_text(process_line(steps=names) + "\n", encoding="utf-8")
    now = library.book_progress("one")["now"]
    # 2 撮影のバッチ。1 撮影あたりの秒数は合計 78/2、いまの工程（補正）は半分、残りの工程は 2 撮影分。
    assert now["eta_s"] == round(5 * 2 / 2 + (20 + 30 + 10 + 2 + 6) / 2 * 2)
    fake_process.gate.touch()
    wait_idle(processor, done=1)
    processor.close(5)


def test_progress_retry_enqueues_remainder_and_refuses_when_nothing_to_do(tmp_path, fake_process, monkeypatch):
    library, path = progress_book(tmp_path, fake_process)
    # すべて済みなら 409 相当（Conflict）。
    finish_progress_pages(path)
    info = library.book_progress("one")
    assert info["state"] == "done" and info["can_retry"] is False and info["retry_reason"]
    with pytest.raises(app.Conflict):
        library.progress_retry({"book": "one"})
    # html がない撮影と保留の撮影、仕上げの待ちが入る。
    (path / "html" / "0003.html").unlink()
    (path / "logs").mkdir(exist_ok=True)
    app.write_json(path / "logs" / "app_pending.json", {"finalize": True, "shots": ["0004"]})
    assert library.book_progress("one")["can_retry"] is True
    result = library.progress_retry({"book": "one"})
    assert result == {"book": "one", "shots": ["0003", "0004"], "finalize": True}
    processor = library.processor("one")
    wait_until(lambda: processor.status()["done_batches"] >= 2)
    wait_idle(processor)
    pages = {page for call in fake_process.calls() if "--pages" in call
             for page in call[call.index("--pages") + 1].split(",")}
    assert pages == {"0003", "0004"} and any("--pages" not in call for call in fake_process.calls())
    processor.close(5)
    # 撮り直し・撮り足しの最中・別のアプリの処理中は押せない。
    library.active = SimpleNamespace(id="one", kind="retake")
    assert library.book_progress("one")["retry_reason"] == "撮り直し・撮り足しの最中は処理できません"
    library.active = None
    monkeypatch.setattr(library, "_other_instance_processing", lambda id: True)
    assert "別のアプリ" in library.book_progress("one")["retry_reason"]


def test_progress_retry_enqueues_stale_shots_with_raw(tmp_path, monkeypatch):
    library, path = progress_book(tmp_path)
    finish_progress_pages(path)
    put(path, "raw", "0001", 300, "jpg")
    put(path, "layout", "0002", 150, "json")
    (path / "raw" / "0002.jpg").unlink()
    enqueued = []
    monkeypatch.setattr(library.processor("one"), "enqueue", enqueued.extend)

    info = library.book_progress("one")
    assert info["state"] == "waiting"
    assert info["can_retry"] is True and info["error"] is None and info["interrupted"] == []
    assert stages_of(info, "0001")["correct"] == "stale"
    assert stages_of(info, "0002")["ocr"] == "stale"
    assert library.progress_retry({"book": "one"}) == {"book": "one", "shots": ["0001"], "finalize": False}
    assert enqueued == ["0001"]


@pytest.mark.parametrize("missing", ("layout", "raw_only"))
def test_progress_retry_enqueues_shots_with_unfinished_stages(tmp_path, monkeypatch, missing):
    library, path = progress_book(tmp_path)
    finish_progress_pages(path)
    if missing == "layout":
        shot, stage = "0001", "ocr"
        (path / "layout" / "0001.json").unlink()
    else:
        shot, stage = "0005", "correct"
        make_raw(path, shot)
    enqueued = []
    monkeypatch.setattr(library.processor("one"), "enqueue", enqueued.extend)

    info = library.book_progress("one")
    assert info["state"] == "waiting" and info["can_retry"] is True
    assert stages_of(info, shot)[stage] == "waiting"
    assert library.progress_retry({"book": "one"}) == {"book": "one", "shots": [shot], "finalize": False}
    assert enqueued == [shot]


def test_progress_retry_locks_book_until_processing_is_published(tmp_path, fake_process, monkeypatch):
    library, path = progress_book(tmp_path, fake_process)
    monkeypatch.setenv("FAKE_GATE", str(fake_process.gate))
    lock = path / "scan.lock"
    with app.capture.book_lock(path):
        with pytest.raises(app.Conflict, match="使用中"):
            library.progress_retry({"book": "one"})
        assert lock.is_file()
    assert not fake_process.calls()

    processor = library.processor("one")
    enqueue = processor.enqueue

    def checked_enqueue(shots):
        assert library.mutations.locked() and lock.is_file()
        assert list(path.glob("processing-*.lock"))
        enqueue(shots)

    monkeypatch.setattr(processor, "enqueue", checked_enqueue)
    try:
        library.progress_retry({"book": "one"})
        assert not lock.exists() and list(path.glob("processing-*.lock"))
        with pytest.raises(ValueError, match="裏の処理"):
            library.book_delete({"book": "one", "mode": "trash"})
        assert path.is_dir()
    finally:
        fake_process.gate.touch()
        processor.close(5)


def test_progress_no_process_and_http(tmp_path, monkeypatch):
    library, path = progress_book(tmp_path, no_process=True)
    monkeypatch.setattr(app, "ThreadingHTTPServer", MemoryServer)
    send = app.make_server(library, 8767).send
    token = re.search(rb'<meta name="scan-token" content="([^"]+)"', send("GET", "/")[2])[1].decode()
    headers = {"X-Scan-Token": token, "Content-Type": "application/json"}
    status, _, body = send("GET", "/api/book/progress?book=one")
    data = json.loads(body)
    assert status == 200 and data["state"] == "off" and data["can_retry"] is False and data["book"] == "one"
    assert send("GET", "/api/book/progress?book=nothing")[0] == 404
    assert send("GET", "/api/book/progress?book=../one")[0] == 400
    assert send("GET", "/api/book/progress")[0] == 400
    status, _, body = send("POST", "/api/book/progress/retry", headers=headers, body=json.dumps({"book": "one"}))
    assert status == 409 and "裏の処理" in json.loads(body)["error"]
    assert send("POST", "/api/book/progress/retry", headers={"Content-Type": "application/json"}, body="{}")[0] == 403
    assert send("POST", "/api/book/progress/retry", headers=headers, body=json.dumps({"book": "nothing"}))[0] == 404
