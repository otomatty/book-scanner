from __future__ import annotations

import http.client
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
from types import SimpleNamespace
from urllib.parse import urlencode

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
        assert app_instance.reading_status()["latest"] == "0001.jpg"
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
                      "failed_batches": 0, "last_error": None}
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
    expected = ["taskkill", "/PID", "4321", "/T"] + (["/F"] if force else [])
    assert seen[0][0] == expected and seen[0][1]["capture_output"] and seen[0][1]["timeout"] == 10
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
    assert proc.calls == ["kill" if force else "terminate"]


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
    queued = []
    library.processor("one").enqueue = queued.append
    scanner = SimpleNamespace(shots=[{"file": "0001.jpg"}, {"file": "0002.jpg"}])
    reading = SimpleNamespace(id="one", scanner=scanner, fed=set(), improved_seen=0, retaken_seen=0)
    library.feed(reading)
    library.feed(reading)
    assert queued == [["0001", "0002"]]
    # 撮り直しで 0002 が消え、また同じ番号で撮れたら、もう一度入れる。
    scanner.shots = [{"file": "0001.jpg"}]
    library.feed(reading)
    scanner.shots = [{"file": "0001.jpg"}, {"file": "0002.jpg"}]
    library.feed(reading)
    assert queued == [["0001", "0002"], ["0002"]]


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
    reading = SimpleNamespace(id="one", scanner=scanner, fed=set(), improved_seen=0, retaken_seen=0)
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
    reading = SimpleNamespace(id="one", scanner=scanner, fed={"0002.jpg"}, improved_seen=0, retaken_seen=0)
    library.feed(reading)
    assert queued == []
    scanner.improved = [{"file": "0001.jpg"}]
    library.feed(reading)
    library.feed(reading)
    scanner.improved.append({"file": "0002.jpg"})
    library.feed(reading)
    assert queued == [["0001"], ["0002"]]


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
    assert all(w.startswith("app_pending.json に書けませんでした") for w in warnings)
    processor.close(5)
