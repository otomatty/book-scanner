from __future__ import annotations

import http.client
import io
import itertools
import json
import os
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

import app
import capture
import detect
import ledger
import pagenum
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


def test_attention_boundaries():
    now = [0]
    attention = app.Attention(lambda: now[0])
    assert attention.update({"state": "no_book"}) is None
    now[0] = 30
    assert attention.update({"state": "no_book"}) is None
    assert attention.update({"state": "stable", "warnings": ["blur"]}) is None
    assert attention.update({"state": "no_book"}) is None
    now[0] = 49.99
    assert attention.update({"state": "no_book"}) is None
    now[0] = 50
    assert attention.update({"state": "no_book"})["code"] == "no_book"
    assert attention.update({"state": "stable"}) is None
    for kind in ("edge", "dark"):
        status = {"state": "dark" if kind == "dark" else "no_book", "warnings": [kind]}
        assert attention.update(status) is None
        now[0] += 9.99
        assert attention.update(status) is None
        now[0] = round(now[0] + .01)
        assert attention.update(status)["code"] == kind
        assert attention.update({**status, "attention": None}) is None
        custom = {"title": "Scanner の知らせ"}
        assert attention.update({**status, "attention": custom}) is custom
        assert attention.update({"state": "moving"}) is None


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
        wait_for_shots(app_instance.active.scanner, 1)
        clock[0] += 73
        app_instance.quit("interrupt")
    finally:
        app_instance.quit("error")
        app_instance.shutdown()
    assert len(app_instance.sessions) == 2 and [row["shots"] for row in app_instance.sessions] == [1, 1]
    assert app_instance.sessions[-1]["pages"] == 4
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
