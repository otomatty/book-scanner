# /// script
# requires-python = ">=3.11"
# dependencies = ["opencv-python", "numpy"]
# ///
"""撮影時のページ番号の読み取りをダミー画像で確かめる。"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

import correct
import ledger
import pagenum
from test_cli import assert_summary

_SPREAD_ORDER = [("L", "top"), ("L", "bottom"), ("R", "top"), ("R", "bottom")]


def _spread() -> np.ndarray:
    image = np.full((1440, 2080), 170, dtype=np.uint8)
    for left, number in ((100, "24"), (1044, "25")):
        cv2.rectangle(image, (left, 80), (left + 935, 1359), 255, -1)
        for y in range(240, 1100, 65):
            cv2.line(image, (left + 100, y), (left + 835, y), 0, 6)
        (width, _), _ = cv2.getTextSize(number, cv2.FONT_HERSHEY_SIMPLEX, 2, 5)
        cv2.putText(image, number, (left + (936 - width) // 2, 1310), cv2.FONT_HERSHEY_SIMPLEX, 2, 0, 5)
    return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)


def _write_shots(book: Path, *shots: str) -> None:
    raw = book / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".jpg", _spread())
    assert ok
    for shot in shots:
        (raw / f"{shot}.jpg").write_bytes(encoded.tobytes())


class FakeReader:
    def __init__(self):
        self.calls = []

    def read(self, bands: list[pagenum.Band]) -> dict[str, dict]:
        self.calls.append([(band.side, band.position) for band in bands])
        return {
            side: ledger.make_reading("ok", text=number, confidence=0.8, position="bottom")
            for side, number in (("L", "24"), ("R", "25"))
        }


def test_edge_bands() -> None:
    image = _spread()
    bands = pagenum.edge_bands(image)
    assert [(band.side, band.position) for band in bands] == _SPREAD_ORDER
    for page, top, bottom in zip(correct.find_page_regions(image)["pages"], bands[::2], bands[1::2]):
        x0, y0, x1, y1 = page["box"]
        expected_height = 0.09 * (y1 - y0) * 720 / (x1 - x0)
        assert top.image.shape == bottom.image.shape
        assert bottom.image.shape[1] == 720 and abs(bottom.image.shape[0] - expected_height) < 1
        assert not np.any(top.image < 100)
        assert np.mean(bottom.image < 100) > 0

    single = pagenum.edge_bands(image[:, :1040])
    assert [(band.side, band.position) for band in single] == [("", "top"), ("", "bottom")]


def test_read_capture_uses_saved_guide_for_edge_bands(tmp_path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    shot = "0012"
    path = raw / f"{shot}.jpg"
    image = _spread()
    guide = 0.25
    # 自動では左、中央線では右になる位置に印を置く。
    cv2.rectangle(image, (570, 110), (630, 145), (0, 0, 0), -1)
    assert cv2.imwrite(str(path), image)
    image = cv2.imread(str(path))
    assert round(guide * image.shape[1]) < 570 < 630 < correct.find_page_regions(image)["gutter"]

    def marks(bands):
        return [band.side for band in bands if band.position == "top" and np.any(band.image < 100)]

    assert marks(pagenum.edge_bands(image)) == ["L"]
    assert marks(pagenum.edge_bands(image, guide)) == ["R"]
    correct.write_guide(raw, shot, guide)
    reader = FakeReader()
    with patch.object(reader, "read", wraps=reader.read) as read:
        assert pagenum._read_capture(tmp_path, shot, reader)[0] == ["L", "R"]
    assert marks(read.call_args.args[0]) == ["R"]

    with patch.object(correct, "find_page_regions", wraps=correct.find_page_regions) as find:
        assert pagenum._read_capture(tmp_path, shot, None) == (["L", "R"], {}, None)
    assert find.call_args.args[1] == guide


def test_read_shot() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "撮影テスト"
        _write_shots(book, "0012")
        reader = FakeReader()
        result = pagenum.read_shot(book, "0012", reader)
        assert result["shot"] == "0012" and result["elapsed_s"] >= 0
        assert reader.calls == [_SPREAD_ORDER]
        sides = ledger.load(book)["shots"]["0012"]["sides"]
        assert {side: page["readings"]["capture"] for side, page in sides.items()} == result["readings"]
        assert [reading["value"] for reading in result["readings"].values()] == [24, 25]
        result = pagenum.read_shot(book, "0013", reader)
        assert result["readings"][""]["status"] == "failed"
        assert reader.calls == [_SPREAD_ORDER]


class FakeLlmUnavailable(Exception):
    pass


class FakeLlmError(Exception):
    pass


class FakeLlmRefused(FakeLlmError):
    pass


def test_llm_reader() -> None:
    bands = pagenum.edge_bands(_spread())
    llm = types.ModuleType("llm")
    llm.LlmUnavailable = FakeLlmUnavailable
    llm.LlmRefused = FakeLlmRefused
    llm.LlmError = FakeLlmError
    pages = [
        {"side": "L", "text": "xxiv", "position": "bottom", "sure": True},
        {"side": "R", "text": "", "position": "none", "sure": False},
    ]
    with patch.dict(sys.modules, {"llm": llm}):
        with patch.object(llm, "call_json", create=True, return_value=types.SimpleNamespace(data={"pages": pages})) as call:
            result = pagenum.LlmReader().read(bands)
            call.assert_called_once()
            args = call.call_args.kwargs
            assert args["purpose"] == "pagenum" and args["timeout_s"] == 60.0
            assert "L の上、L の下、R の上、R の下" in args["prompt"]
            assert len(args["images"]) == 4
            for encoded, band in zip(args["images"], bands):
                assert isinstance(encoded, bytes) and encoded.startswith(b"\xff\xd8")
                assert cv2.imdecode(np.frombuffer(encoded, np.uint8), cv2.IMREAD_GRAYSCALE).shape == band.image.shape
            assert result["L"]["text"] == "xxiv" and result["L"]["value"] == 24
            assert result["L"]["position"] == "bottom" and result["L"]["confidence"] == 0.8
            assert result["R"]["status"] == "none" and result["R"]["confidence"] == 0.3
            assert result["R"]["position"] is None
            pages.pop()
            assert pagenum.LlmReader().read(bands)["R"]["status"] == "failed"
        del llm.LlmUnavailable
        with patch.object(llm, "call_json", create=True, side_effect=FakeLlmRefused("拒否")):
            result = pagenum.LlmReader().read(bands)
            assert {side: reading["status"] for side, reading in result.items()} == {"L": "failed", "R": "failed"}
        with patch.object(llm, "call_json", create=True, side_effect=FakeLlmError("通信エラー")):
            assert all(reading["status"] == "failed" for reading in pagenum.LlmReader().read(bands).values())
        llm.LlmUnavailable = FakeLlmUnavailable
        with patch.object(llm, "call_json", create=True, side_effect=FakeLlmUnavailable("読み取り役が使えません")):
            _assert_unavailable(bands, "読み取り役が使えません")
    with patch.dict(sys.modules, {"llm": None}):
        _assert_unavailable(bands, "llm.py がありません")


def test_llm_reader_passes_usage_and_token_settings() -> None:
    usage_path = Path("books/fixture/usage.jsonl")
    bands = [pagenum.Band("", "top", np.zeros((8, 8), dtype=np.uint8))]
    llm = types.ModuleType("llm")
    with (
        patch.dict(sys.modules, {"llm": llm}),
        patch.object(llm, "call_json", create=True, return_value=types.SimpleNamespace(data={"pages": []})) as call,
    ):
        pagenum.LlmReader(usage_path=usage_path).read(bands)
    call.assert_called_once()
    assert call.call_args.kwargs["usage_path"] == usage_path
    assert call.call_args.kwargs["effort"] == "low"
    assert call.call_args.kwargs["max_output_tokens"] == 2048


def _assert_unavailable(bands: list[pagenum.Band], reason: str) -> None:
    try:
        pagenum.LlmReader().read(bands)
    except pagenum.ReaderUnavailable as exc:
        assert reason in str(exc)
    else:
        raise AssertionError("ReaderUnavailable が発生しませんでした")


def test_worker_default_reader_uses_book_usage_path() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        reader = FakeReader()
        with patch.object(pagenum, "LlmReader", return_value=reader) as make_reader:
            worker = pagenum.PagenumWorker(book)
            assert worker.close(5) == 0
        make_reader.assert_called_once_with(usage_path=book / "usage.jsonl")
        assert worker.reader is reader


def test_worker_records_and_retakes() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        shots = ("0012", "0013", "0014")
        _write_shots(book, *shots)
        updates = []
        reader = FakeReader()
        session = "2026-12-06T10:00:00+09:00"
        worker = pagenum.PagenumWorker(book, reader, on_update=updates.append, session=session)
        for shot in shots:
            worker.submit(shot)
        assert worker.close(5) == 0
        assert worker.status() == {"pending": 0, "unavailable": None, "failed": []}
        assert reader.calls == [_SPREAD_ORDER] * 3
        rows = ledger.load(book)["shots"]
        assert tuple(rows) == shots
        assert all(row["session"] == session for row in rows.values())
        assert all(page["readings"]["capture"]["status"] == "ok" for row in rows.values() for page in row["sides"].values())
        assert len(updates) == 3 and updates[-1] == ledger.load(book)
        worker.retake("0014")
        updated = ledger.load(book)
        retaken = updated["shots"]["0014"]
        assert retaken["session"] == session
        assert retaken["retakes"][0]["readings"]["L"]["capture"]["value"] == 24
        assert all(not page["readings"] for page in retaken["sides"].values())
        assert len(updates) == 4 and updates[-1] == updated and "derived" in updated


def test_worker_unavailable() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        _write_shots(book, "0012", "0013", "0014")
        reader = FakeReader()
        unavailable = pagenum.ReaderUnavailable("設定がありません")
        with patch.object(reader, "read", side_effect=unavailable) as read:
            try:
                pagenum.read_shot(book, "0012", reader)
            except pagenum.ReaderUnavailable as exc:
                assert exc is unavailable
            else:
                raise AssertionError("ReaderUnavailable が発生しませんでした")
            read.reset_mock()
            worker = pagenum.PagenumWorker(book, reader)
            for shot in ("0012", "0013", "0014"):
                worker.submit(shot)
            assert worker.close(5) == 0
            read.assert_called_once()
        assert worker.status() == {"pending": 0, "unavailable": "設定がありません", "failed": []}
        rows = ledger.load(book)["shots"]
        assert list(rows) == ["0012", "0013", "0014"]
        for row in rows.values():
            assert row["sides"] == {side: {"readings": {}} for side in ("L", "R")}


def test_worker_submit_timeout_and_pending_retakes() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        _write_shots(book, "0012", "0013")
        reader = FakeReader()
        entered = threading.Event()
        release = threading.Event()

        def slow_read(bands: list[pagenum.Band]) -> dict[str, dict]:
            entered.set()
            assert release.wait(5)
            return FakeReader.read(reader, bands)

        with patch.object(reader, "read", side_effect=slow_read):
            worker = pagenum.PagenumWorker(book, reader)
            try:
                worker.submit("0012")
                assert entered.wait(5)
                started = time.perf_counter()
                worker.submit("0013")
                assert time.perf_counter() - started < 0.05
                assert worker.status()["pending"] == 2
                worker.retake("0013")
                worker.retake("0012")
                assert worker.close(0) == 1
                worker.submit("0014")
                assert worker.status()["pending"] == 1
            finally:
                release.set()
                assert worker.close(5) == 0
        assert reader.calls == [_SPREAD_ORDER]
        rows = ledger.load(book)["shots"]
        assert set(rows) == {"0012", "0013"}
        assert all(row["retakes"] and not row["sides"] for row in rows.values())


def test_worker_survives_failures() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        _write_shots(book, "0012", "0013", "0014")
        reader = FakeReader()
        original_ensure = ledger.ensure_shot

        def fail_first_read(bands: list[pagenum.Band]) -> dict[str, dict]:
            results = FakeReader.read(reader, bands)
            if len(reader.calls) == 1:
                raise RuntimeError(f"読み取り失敗 {book} {os.environ['ANTHROPIC_API_KEY']}")
            return results

        def fail_one_write(book_dir: Path, shot: str, sides: list[str], *, session: str | None = None) -> dict:
            if shot == "0013":
                raise OSError("台帳への書き込みに失敗しました")
            return original_ensure(book_dir, shot, sides, session=session)

        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-secret"}),
            patch.object(reader, "read", side_effect=fail_first_read),
            patch.object(ledger, "ensure_shot", side_effect=fail_one_write),
        ):
            worker = pagenum.PagenumWorker(book, reader)
            for shot in ("0012", "0013", "0014"):
                worker.submit(shot)
            assert worker.close(5) == 0
        assert worker.status() == {"pending": 0, "unavailable": None, "failed": ["0012", "0013"]}
        rows = ledger.load(book)["shots"]
        failed = rows["0012"]["sides"]["L"]["readings"]["capture"]
        assert failed["status"] == "failed" and failed["reason"] == "ページ番号の読み取りに失敗しました"
        assert rows["0014"]["sides"]["R"]["readings"]["capture"]["value"] == 25


def test_cli() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "fixture"
        _write_shots(book, "0012", "0013")
        args = ["--book", book.name, "--books-dir", directory, "--shots", "12,13"]
        with patch.dict(sys.modules, {"llm": None}), redirect_stdout(io.StringIO()) as output:
            code = pagenum.main(args)
        assert code == 0
        summary = json.loads(output.getvalue())
        assert_summary(summary, "pagenum", book.name, code)
        assert "llm.py がありません" in summary["unavailable"]
        assert summary["readings"] == {"0012": {}, "0013": {}}
        assert pagenum.UNAVAILABLE_WARNING in summary["warnings"]
        assert all(summary[key] == [] for key in ("missing", "duplicates", "mismatches", "failed"))

        reader = FakeReader()
        with (
            patch.object(pagenum, "LlmReader", return_value=reader) as make_reader,
            redirect_stdout(io.StringIO()) as output,
        ):
            code = pagenum.main(args)
        make_reader.assert_called_once_with(usage_path=book / "usage.jsonl")
        assert code == 0
        summary = json.loads(output.getvalue())
        assert_summary(summary, "pagenum", book.name, code)
        assert summary["unavailable"] is None and len(reader.calls) == 2
        assert summary["readings"]["0013"]["R"]["value"] == 25
        derived = ledger.load(book)["derived"]
        assert all(summary[key] == derived[key] for key in ("missing", "duplicates", "mismatches"))


if __name__ == "__main__":
    test_edge_bands()
    test_read_shot()
    test_llm_reader()
    test_llm_reader_passes_usage_and_token_settings()
    test_worker_default_reader_uses_book_usage_path()
    test_worker_records_and_retakes()
    test_worker_unavailable()
    test_worker_submit_timeout_and_pending_retakes()
    test_worker_survives_failures()
    test_cli()
    print("撮影時のページ番号のテスト OK")
