# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""ページの台帳と CLI のテスト。"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import ledger
from test_cli import assert_summary
from test_issues import block, line, make_page

_AT = "2026-12-06T10:00:00+09:00"


def _reading(text: str, confidence: float = 0.9) -> dict:
    return ledger.make_reading("ok", text=text, confidence=confidence, at=_AT)


def _fixture(entries: dict[str, dict[str, str | dict | None]]) -> dict:
    shots = {}
    for shot, sides in entries.items():
        readings = {}
        for side, value in sides.items():
            if isinstance(value, str):
                value = {"capture": _reading(value)}
            readings[side] = {"readings": value or {}}
        shots[shot] = {"added_at": _AT, "after": None, "retakes": [], "sides": readings}
    return {"version": 1, "book": "fixture", "updated_at": _AT, "shots": shots}


def test_parse_and_make_reading() -> None:
    for text, expected in (
        (" — Ｐ．２４ 頁 – ", (24, "arabic")), ("ページ【０００１】", (1, "arabic")),
        ("(Ⅻ)", (12, "roman")), ("P. Mmmm", (4000, "roman")), ("9999ページ", (9999, "arabic")),
    ):
        assert ledger.parse_page_number(text) == expected
    for text in ("", "0", "10000", "ⅣⅣ", "IIX", "MMMMI", "ı", "第2章", "p.24–25", "24a"):
        assert ledger.parse_page_number(text) is None
    assert ledger.make_reading("ok", text="ページ", at=_AT) == {
        "status": "none", "text": "ページ", "value": None, "numbering": None,
        "confidence": 0.0, "position": None, "at": _AT,
    }
    failed = ledger.make_reading("failed", text="24", confidence=1.0, reason="読み取りに失敗しました", at=_AT)
    assert failed["value"] is None and failed["reason"] == "読み取りに失敗しました"


def test_readings_are_combined_by_number_and_series() -> None:
    data = _fixture({
        "0001": {"": {"capture": _reading("24", 0.4), "ocr": _reading("24", 0.4), "haiku": _reading("25", 0.7)}},
        "0002": {"": {"capture": _reading("25", 0.1), "ocr": _reading("25", 0.2), "haiku": _reading("26", 0.3)}},
        "0003": {"": {"ocr": _reading("24", 0.8), "haiku": _reading("xxiv", 0.8)}},
    })
    result = {page["page"]: page for page in ledger.derive(data)["pages"]}
    assert (result["0001"]["number"], result["0001"]["source"], result["0001"]["confidence"]) == (24, "capture", 0.4)
    assert (result["0002"]["number"], result["0002"]["source"]) == (26, "haiku")
    assert (result["0003"]["numbering"], result["0003"]["label"]) == ("roman", "xxiv")


def test_missing_pages_and_double_turn() -> None:
    data = _fixture({"0012": {"L": "22", "R": "23"}, "0013": {"L": "26", "R": "27"}})
    original = deepcopy(data)
    result = ledger.derive(data)
    assert data == original
    message = "p.24–25 が抜けています（撮影 0012 と 0013 のあいだ）。2 枚同時にめくった可能性があります"
    assert result["missing"] == [{
        "kind": "missing", "first": 24, "last": 25, "count": 2, "numbering": "arabic", "label": "p.24–25",
        "after_page": "0012R", "before_page": "0013L", "after_shot": "0012", "before_shot": "0013",
        "cause": "double_turn", "message": message,
    }]
    assert result["messages"] == [message]

    single = ledger.derive(_fixture({"0012": {"L": "23", "R": "25"}}))["missing"]
    assert single[0]["label"] == "p.24" and single[0]["count"] == 1
    assert single[0]["cause"] is None


def test_duplicates_are_grouped_in_book_order() -> None:
    data = _fixture({
        "0012": {"L": "24", "R": "25"}, "0013": {"L": "24", "R": "25"},
        "0015": {"L": "24", "R": "25"},
    })
    result = ledger.derive(data)
    assert not result["mismatches"] and not result["missing"]
    assert [duplicate["number"] for duplicate in result["duplicates"]] == [24, 25]
    assert result["duplicates"][0] == {
        "kind": "duplicate", "number": 24, "label": "p.24", "pages": ["0012L", "0013L", "0015L"],
        "shots": ["0012", "0013", "0015"], "message": "p.24 が 3 回撮られています（撮影 0012 と 0013 と 0015）",
    }
    del data["shots"]["0013"]
    result = ledger.derive(data)
    assert result["messages"][0] == "p.24 が 2 回撮られています（撮影 0012 と 0015）"

    result = ledger.derive(_fixture({"0012": {"": "21"}, "0013": {"": "24"}, "0014": {"": "24"}}))
    assert result["messages"] == [result["missing"][0]["message"], result["duplicates"][0]["message"]]


def test_unnumbered_pages_are_inferred() -> None:
    none = {"ocr": ledger.make_reading("none", at=_AT)}
    result = ledger.derive(_fixture({
        "0012": {"L": "22", "R": none}, "0013": {"L": none, "R": "25"},
    }))
    assert [page["number"] for page in result["pages"]] == [22, 23, 24, 25]
    for page in result["pages"][1:3]:
        assert page["inferred"] and page["source"] == "inferred" and page["confidence"] == 0.5
    assert not result["messages"]

    result = ledger.derive(_fixture({"0012": {"L": "23", "R": none}, "0013": {"L": none, "R": "24"}}))
    assert not result["messages"]
    result = ledger.derive(_fixture({"0012": {"L": "23", "R": none}, "0013": {"L": "27", "R": "28"}}))
    gap = result["missing"][0]
    assert (gap["first"], gap["last"], gap["after_page"], gap["before_page"]) == (25, 26, "0012R", "0013L")


def test_added_shots_are_moved_with_unnumbered_shots() -> None:
    data = _fixture({
        "0012": {"L": "22", "R": "23"}, "0013": {"L": "26", "R": "27"},
        "0051": {"L": "24", "R": "25"},
    })
    result = ledger.derive(data)
    assert result["order"] == ["0012L", "0012R", "0051L", "0051R", "0013L", "0013R"]
    assert not result["messages"]

    data["shots"]["0052"] = _fixture({"0052": {"": None}})["shots"]["0052"]
    result = ledger.derive(data)
    assert result["order"][4] == "0052"
    data["shots"]["0052"]["after"] = "0012"
    result = ledger.derive(data)
    assert result["order"][2] == "0052"

    data["shots"]["0050"] = _fixture({"0050": {"": None}})["shots"]["0050"]
    assert ledger.derive(data)["order"][-1] == "0050"


def test_parity_and_reading_direction() -> None:
    data = _fixture({
        "0001": {"L": "1", "R": "2"}, "0002": {"L": "3", "R": "4"},
        "0003": {"L": "5", "R": "6"}, "0004": {"L": "7", "R": "8"},
        "0005": {"L": "10", "R": "12"},
    })
    result = ledger.derive(data)
    assert result["direction"] == "ltr" and result["parity"] == {"L": "odd", "R": "even"}
    off_parity = result["pages"][-2]
    assert off_parity["suspect"] and off_parity["confidence"] == 0.45
    assert not result["duplicates"]
    data["shots"]["0005"]["sides"]["L"]["readings"]["ocr"] = _reading("9", 0.45)
    result = ledger.derive(data)
    assert result["pages"][-2]["source"] == "capture"
    data["shots"]["0005"]["sides"]["L"]["readings"]["haiku"] = _reading("9", 0.45)
    assert ledger.derive(data)["pages"][-2]["number"] == 9

    result = ledger.derive(_fixture({
        "0001": {"L": "2", "R": "1"}, "0002": {"L": "4", "R": "3"}, "0003": {"L": "6", "R": "5"},
    }))
    assert result["direction"] == "rtl" and result["parity"] == {"L": "even", "R": "odd"}
    assert result["order"] == ["0001R", "0001L", "0002R", "0002L", "0003R", "0003L"]
    assert [page["position"] for page in result["pages"]] == list(range(6))


def test_outlier_and_backwards_number() -> None:
    for entries in (
        {"0012": {"L": "22", "R": "70"}, "0013": {"L": "24", "R": "25"}},
        {"0012": {"": "22"}, "0013": {"": "70"}, "0014": {"": "24"}},
    ):
        result = ledger.derive(_fixture(entries))
        assert not result["messages"]
        corrected = result["pages"][1]
        assert corrected["suspect"] and corrected["inferred"] and corrected["number"] == 23

    result = ledger.derive(_fixture({"0012": {"L": "28", "R": "29"}, "0014": {"L": "10", "R": "11"}}))
    assert result["mismatches"] == [{
        "kind": "mismatch", "page": "0014L", "shot": "0014", "number": 10, "expected": 30,
        "message": "撮影 0014 の p.10 は前後のページ番号と合いません",
    }]


def test_roman_front_matter() -> None:
    data = _fixture({
        "0001": {"L": "2", "R": "3"}, "0002": {"L": "x", "R": None},
        "0003": {"L": "xii", "R": None}, "0004": {"": None},
    })
    result = ledger.derive(data)
    assert result["order"] == ["0002L", "0002R", "0003L", "0003R", "0004", "0001L", "0001R"]
    assert [page["label"] for page in result["pages"]] == ["x", "xi", "xii", "xiii", "1", "2", "3"]
    assert [page["numbering"] for page in result["pages"]] == ["roman"] * 4 + ["arabic"] * 3
    assert not result["messages"]


def test_failed_reading_is_not_evidence_of_an_unnumbered_page() -> None:
    failed = {"haiku": ledger.make_reading("failed", text="99", confidence=1.0, at=_AT)}
    result = ledger.derive(_fixture({"0012": {"L": "23", "R": failed}, "0013": {"": "24"}}))
    assert result["pages"][1]["inferred"] and result["pages"][1]["number"] == 24
    assert len(result["mismatches"]) == 1 and not result["duplicates"]
    result = ledger.derive(_fixture({"0012": {"": failed}}))
    assert result["pages"][0]["number"] is None and result["pages"][0]["source"] is None


def test_retake_and_save() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "fixture"
        ledger.ensure_shot(book, "0012", ["L", "R"])
        reading = _reading("24")
        ledger.record_readings(book, [
            ("0012", "L", "capture", _reading("22")), ("0012", "L", "capture", reading),
        ])
        ledger.ensure_shot(book, "0012", ["L"])
        data = ledger.record_retake(book, "0012")
        shot = data["shots"]["0012"]
        assert shot["retakes"][0]["at"]
        assert shot["retakes"][0]["readings"] == {"L": {"capture": reading}, "R": {}}
        assert all(not side["readings"] for side in shot["sides"].values())
        assert data["derived"]["order"] == ["0012L", "0012R"]
        assert ledger.load(book) == data

        ledger.ensure_shot(book, "0051", [""])
        assert ledger.set_after(book, "0051", "0012")["shots"]["0051"]["after"] == "0012"
        assert ledger.remove_shot(book, "0012")["shots"]["0051"]["after"] is None


def test_thread_writes_keep_every_reading() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        barrier = threading.Barrier(8)

        def write(index: int) -> None:
            barrier.wait(timeout=10)
            ledger.record_reading(book, f"{index:04}", "", "ocr", _reading(str(index)))

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write, range(1, 9)))
        data = json.loads((book / ledger.LEDGER_FILE).read_text(encoding="utf-8"))
        assert {shot: row["sides"][""]["readings"]["ocr"]["value"] for shot, row in data["shots"].items()} == {
            f"{index:04}": index for index in range(1, 9)
        }
        assert data == ledger.load(book)
        assert not (book / "ledger.lock").exists()


def test_stale_lock_and_saved_derived() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        lock = book / "ledger.lock"
        lock.touch()
        old = time.time() - 20
        os.utime(lock, (old, old))
        data = ledger.ensure_shot(book, "0001", [""])
        path = book / ledger.LEDGER_FILE
        contents = deepcopy(data)
        contents["derived"] = {"order": ["0002"]}
        path.write_text(json.dumps(contents), encoding="utf-8")
        assert ledger.load(book) == data


def test_book_order() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        ids = ["0052", "0051R", "0013L", "0001", "0012R", "0011", "0051L", "0012L"]
        assert ledger.book_order(book, iter(ids)) == sorted(ids)
        ledger.record_readings(book, [
            (shot, side, "capture", _reading(number)) for shot, side, number in (
                ("0012", "L", "22"), ("0012", "R", "23"), ("0013", "L", "26"),
                ("0051", "L", "24"), ("0051", "R", "25"),
            )
        ])
        assert ledger.book_order(book, ids) == ["0001", "0011", "0012L", "0012R", "0051L", "0051R", "0052", "0013L"]
        assert ledger.book_order(book, ["0052", "0013L", "0012L"]) == ["0012L", "0052", "0013L"]
        (book / ledger.LEDGER_FILE).write_text("{", encoding="utf-8")
        assert ledger.book_order(book, ids) == sorted(ids)
        try:
            ledger.load(book)
        except ValueError:
            pass
        else:
            raise AssertionError("壊れた台帳を読み込めました")


def test_refresh_from_results() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        capture = _reading("24")
        ledger.record_reading(book, "0012", "L", "capture", capture)
        make_page(book, "0012L", [
            line("top", "10", [2, 5, 20, 10], 0.96),
            line("body", "88", [2, 45, 20, 50], 1.5),
            line("bottom", "24", [2, 90, 20, 96], 1.1),
        ], [block("page_number", text="p.24")])
        make_page(book, "0012R", [line("body", "55", [2, 11, 20, 89], 0.99)], [])
        make_page(book, "0013", [line("top", "26", [2, 1, 20, 10], -0.1)])
        (book / "raw").mkdir()
        (book / "raw" / "0051.jpg").touch()
        (book / "pages" / "ignored.png").touch()

        refreshed, notes = ledger.refresh_from_results(book)
        assert notes == [] and ledger.load(book) == refreshed
        shots = refreshed["shots"]
        assert set(shots) == {"0012", "0013", "0051"}
        assert shots["0051"]["sides"] == {}
        left = shots["0012"]["sides"]["L"]["readings"]
        assert left["capture"] == capture
        assert left["ocr"] == ledger.make_reading("ok", text="24", confidence=1.0, position="bottom", at=left["ocr"]["at"])
        assert left["haiku"] == ledger.make_reading("ok", text="p.24", confidence=0.9, at=left["haiku"]["at"])
        right = shots["0012"]["sides"]["R"]["readings"]
        for source, confidence in (("ocr", 0.2), ("haiku", 0.5)):
            assert right[source] == ledger.make_reading("none", confidence=confidence, at=right[source]["at"])
        top = shots["0013"]["sides"][""]["readings"]["ocr"]
        assert (top["value"], top["confidence"], top["position"]) == (26, 0.0, "top")

        left["haiku"]["at"] = _AT
        ledger.record_reading(book, "0012", "L", "haiku", left["haiku"])
        (book / "pages" / "0012L.png").write_bytes(b"changed")
        (book / "layout" / "0013.json").write_text("{", encoding="utf-8")
        (book / "layout" / "0012R.json").unlink()
        updated, _ = ledger.refresh_from_results(book)
        assert updated["shots"]["0012"]["sides"]["L"]["readings"]["haiku"] == left["haiku"]
        assert updated["shots"]["0012"]["sides"]["R"]["readings"] == right
        assert updated["shots"]["0013"]["sides"][""]["readings"]["ocr"] == top


def test_refresh_recovers_broken_ledger() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        make_page(book, "0012L", [], [block("page_number", text="24")])
        path = book / ledger.LEDGER_FILE
        path.write_text("{", encoding="utf-8")
        data, notes = ledger.refresh_from_results(book)
        assert notes == ["ledger.json が壊れていたため作り直しました（撮影時の読み取りは失われました）"]
        backup, = book.glob("ledger.broken-????????-??????.json")
        assert backup.read_text(encoding="utf-8") == "{"
        assert ledger.load(book) == data
        assert data["shots"]["0012"]["sides"]["L"]["readings"]["haiku"]["value"] == 24


def test_cli() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "fixture"

        def call(*options: str, code: int = 0) -> dict:
            result = subprocess.run(
                [sys.executable, str(Path(ledger.__file__)), "--book", book.name, "--books-dir", directory, *options],
                capture_output=True, check=False, encoding="utf-8",
            )
            assert result.returncode == code, result.stdout + result.stderr
            summary = json.loads(result.stdout)
            assert_summary(summary, "ledger", book.name, code)
            assert "pages" not in summary
            return summary

        assert call("check", code=1)["error"] == "本のフォルダがありません"
        assert not book.exists()
        book.mkdir()
        summary = call("check")
        assert all(summary[key] == [] for key in ("order", "missing", "duplicates", "mismatches", "warnings", "unread"))
        ledger.ensure_shot(book, "0012", [""])
        ledger.ensure_shot(book, "0013", [""])
        ledger.ensure_shot(book, "0051", [""])
        summary = call("place", "--shot", "0051", "--after", "0012")
        assert summary["order"] == summary["unread"] == ["0012", "0051", "0013"]
        summary = call("place", "--shot", "0051", "--clear")
        assert summary["order"] == ["0012", "0013", "0051"]
        data = ledger.record_readings(book, [
            ("0012", "", "capture", _reading("23")), ("0013", "", "capture", _reading("26")),
        ])
        summary = call()
        assert summary["warnings"] == data["derived"]["messages"]
        assert summary["missing"] == data["derived"]["missing"]
        make_page(book, "0014", [], [block("page_number", text="27")])
        assert "0014" in call("check")["order"]
        call("place", "--shot", "0051", code=2)
        call("place", "--shot", "0051", "--after", "0012", "--clear", code=2)
        call("check", "--clear", code=2)


if __name__ == "__main__":
    test_parse_and_make_reading()
    test_readings_are_combined_by_number_and_series()
    test_missing_pages_and_double_turn()
    test_duplicates_are_grouped_in_book_order()
    test_unnumbered_pages_are_inferred()
    test_added_shots_are_moved_with_unnumbered_shots()
    test_parity_and_reading_direction()
    test_outlier_and_backwards_number()
    test_roman_front_matter()
    test_failed_reading_is_not_evidence_of_an_unnumbered_page()
    test_retake_and_save()
    test_thread_writes_keep_every_reading()
    test_stale_lock_and_saved_derived()
    test_book_order()
    test_refresh_from_results()
    test_refresh_recovers_broken_ledger()
    test_cli()
    print("ページの台帳のテスト OK")
