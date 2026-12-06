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
from unittest.mock import patch

import ledger
import page_input
import rebuild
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


def test_skipped_pages_and_read_ranges() -> None:
    result = ledger.derive(_fixture({"0012": {"L": "28", "R": "29"}, "0013": {"L": "58", "R": "59"}}))
    message = "p.30–57 はまだ撮っていません（撮影 0012 と 0013 のあいだ）"
    assert result["missing"] == result["messages"] == []
    assert result["skipped_messages"] == [message]
    assert result["skipped"] == [{
        "kind": "skipped", "first": 30, "last": 57, "count": 28, "numbering": "arabic", "label": "p.30–57",
        "after_page": "0012R", "before_page": "0013L", "after_shot": "0012", "before_shot": "0013",
        "cause": None, "message": message,
    }]
    result = ledger.derive(_fixture({"0001": {"": "1"}, "0002": {"": "5"}}))
    assert result["skipped"][0]["count"] == 3 and not result["missing"]

    numbers = [*range(1, 11), *range(50, 61), 11, 12]
    result = ledger.derive(_fixture({
        f"{shot:04d}": {"": str(number)} for shot, number in enumerate(numbers, start=1)
    }))
    assert result["order"] == [f"{shot:04d}" for shot in [*range(1, 11), 22, 23, *range(11, 22)]]
    assert [page["number"] for page in result["pages"]] == sorted(numbers)
    assert result["read_ranges"] == [
        {"numbering": "arabic", "first": 1, "last": 12, "label": "p.1–12"},
        {"numbering": "arabic", "first": 50, "last": 60, "label": "p.50–60"},
    ]
    assert [gap["label"] for gap in result["skipped"]] == ["p.13–49"]
    assert result["messages"] == []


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


def test_repeated_number_is_not_an_outlier() -> None:
    result = ledger.derive(_fixture({"0012": {"L": "10", "R": "12"}, "0013": {"L": "12", "R": "13"}}))
    assert [page["number"] for page in result["pages"]] == [10, 12, 12, 13]
    assert [gap["label"] for gap in result["missing"]] == ["p.11"]
    assert [duplicate["pages"] for duplicate in result["duplicates"]] == [["0012R", "0013L"]]


def test_unnumbered_pages_are_inferred() -> None:
    none = {"ocr": ledger.make_reading("none", at=_AT)}
    result = ledger.derive(_fixture({
        "0012": {"L": "22", "R": none}, "0013": {"L": none, "R": "25"},
    }))
    assert [page["number"] for page in result["pages"]] == [22, 23, 24, 25]
    for page in result["pages"][1:3]:
        assert page["inferred"] and page["source"] == "inferred" and page["confidence"] == 0.5
    assert not result["messages"]
    assert result["read_ranges"] == [{"numbering": "arabic", "first": 22, "last": 25, "label": "p.22–25"}]

    result = ledger.derive(_fixture({"0012": {"L": "23", "R": none}, "0013": {"L": none, "R": "24"}}))
    assert not result["messages"]
    assert [page["number"] for page in result["pages"]] == [23, None, None, 24]
    assert not any(page["inferred"] for page in result["pages"])
    result = ledger.derive(_fixture({"0012": {"L": "23", "R": none}, "0013": {"L": none, "R": "25"}}))
    assert not result["messages"]
    assert [page["number"] for page in result["pages"]] == [23, 24, None, 25]
    assert [page["inferred"] for page in result["pages"]] == [False, True, False, False]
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


def test_multiple_added_shots_are_sorted() -> None:
    result = ledger.derive(_fixture({
        "0010": {"": "10"}, "0011": {"": "50"}, "0051": {"": "40"}, "0052": {"": "30"},
    }))
    assert result["order"] == ["0010", "0052", "0051", "0011"]
    result = ledger.derive(_fixture({"0010": {"": "10"}, "0051": {"": "1"}}))
    assert result["order"] == ["0051", "0010"]


def test_parity_and_reading_direction() -> None:
    data = _fixture({
        "0001": {"L": "1", "R": "2"}, "0002": {"L": "3", "R": "4"},
        "0003": {"L": "5", "R": "6"}, "0004": {"L": "7", "R": "8"},
        "0005": {"L": "10", "R": "12"},
    })
    result = ledger.derive(data)
    assert result["direction"] == "ltr" and result["parity"] == {"L": "odd", "R": "even"}
    off_parity = result["pages"][-2]
    assert off_parity["suspect"] and off_parity["inferred"] and off_parity["number"] == 9
    assert [gap["label"] for gap in result["missing"]] == ["p.10–11"]
    assert not result["duplicates"]
    data["shots"]["0005"]["sides"]["L"]["readings"]["ocr"] = _reading("9", 0.3)
    result = ledger.derive(data)
    alternative = result["pages"][-2]
    assert alternative["source"] == "ocr" and alternative["number"] == 9
    assert not alternative["suspect"] and not alternative["inferred"]

    data["shots"]["0005"]["sides"] = _fixture({"0005": {"L": "2", "R": "10"}})["shots"]["0005"]["sides"]
    result = ledger.derive(data)
    assert result["order"][-2:] == ["0005L", "0005R"]
    assert [page["number"] for page in result["pages"][-2:]] == [9, 10]
    assert not result["messages"]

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

    placed = _fixture({"0012": {"L": "28", "R": "29"}, "0014": {"L": "10", "R": "11"}})
    placed["shots"]["0014"]["after"] = "0012"
    result = ledger.derive(placed)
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
    assert result["pages"][1]["number"] is None and not result["pages"][1]["inferred"]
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
        assert shot["sides"] == {}
        assert data["derived"]["order"] == []
        assert ledger.load(book) == data

        ledger.ensure_shot(book, "0051", [""])
        assert ledger.set_after(book, "0051", "0012")["shots"]["0051"]["after"] == "0012"
        assert ledger.remove_shot(book, "0012")["shots"]["0051"]["after"] is None


def test_set_afters_writes_all_at_once_or_nothing() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        for shot in ("0001", "0002", "0003"):
            ledger.ensure_shot(book, shot, ["L"])
        data = ledger.set_afters(book, {"0003": "0001", "0002": "0003"})
        assert data["shots"]["0003"]["after"] == "0001" and data["shots"]["0002"]["after"] == "0003"
        assert ledger.load(book)["shots"]["0002"]["after"] == "0003"
        before = ledger.load(book)
        for bad in ({"0001": "0002", "0002": "9999"}, {"0001": "0002", "9999": None}):
            try:
                ledger.set_afters(book, bad)
            except ValueError:
                pass
            else:
                raise AssertionError("不正な指定が通りました")
            assert ledger.load(book) == before
        assert ledger.set_afters(book, {"0003": None, "0002": None})["shots"]["0003"]["after"] is None


def test_retake_replaces_page_sides() -> None:
    spread = {"L": _reading("24"), "R": _reading("25")}
    single = {"": _reading("24")}
    for before, after in ((spread, single), (single, spread)):
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory)
            ledger.ensure_shot(book, "0012", list(before))
            ledger.record_readings(book, [
                ("0012", side, "capture", reading) for side, reading in before.items()
            ])
            ledger.record_retake(book, "0012")
            ledger.ensure_shot(book, "0012", list(after))
            data = ledger.record_readings(book, [
                ("0012", side, "capture", reading) for side, reading in after.items()
            ])

            shot = data["shots"]["0012"]
            retake, = shot["retakes"]
            assert retake["readings"] == {side: {"capture": reading} for side, reading in before.items()}
            assert set(shot["sides"]) == set(after)
            assert [(page["page"], page["number"]) for page in data["derived"]["pages"]] == [
                (f"0012{side}", reading["value"]) for side, reading in after.items()
            ]


def test_sessions_and_bookmark_with_legacy_ledger() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        assert ledger.bookmark(book) is None
        legacy = _fixture({"0001": {"": "ix"}, "0002": {"": "x"}})
        (book / ledger.LEDGER_FILE).write_text(json.dumps(legacy), encoding="utf-8")
        assert ledger.load(book)["derived"]["sessions"] == [
            {"session": None, "shots": ["0001", "0002"], "pages": 2, "first_label": "ix", "last_label": "x"},
        ]
        assert ledger.bookmark(book) == {
            "shot": "0002", "page": "0002", "number": 10, "label": "x", "next_label": "xi", "visited": False,
        }

        later = "2026-12-07T10:00:00+09:00"
        for shot, session in (("0003", _AT), ("0004", _AT), ("0005", later)):
            ledger.ensure_shot(book, shot, ["L", "R"], session=session)
        ledger.ensure_shot(book, "0004", ["L", "R"], session=later)
        data = ledger.record_readings(book, [
            (shot, side, "capture", _reading(number))
            for shot, numbers in (("0003", ("1", "2")), ("0004", ("50", "51")), ("0005", ("3", "4")))
            for side, number in zip(("L", "R"), numbers)
        ])
        assert data["derived"]["sessions"] == [
            {"session": None, "shots": ["0001", "0002"], "pages": 2, "first_label": "ix", "last_label": "x"},
            {"session": _AT, "shots": ["0003", "0004"], "pages": 4, "first_label": "1", "last_label": "51"},
            {"session": later, "shots": ["0005"], "pages": 2, "first_label": "3", "last_label": "4"},
        ]
        assert data["derived"]["order"][-1] == "0004R"
        assert ledger.bookmark(book) == data["derived"]["bookmark"] == {
            "shot": "0005", "page": "0005R", "number": 4, "label": "4", "next_label": "5", "visited": False,
        }


def test_record_visit_and_remove_shot() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        path = book / ledger.LEDGER_FILE
        path.write_text(json.dumps(_fixture({"0001": {"": "24"}, "0002": {"": "25"}})), encoding="utf-8")
        try:
            ledger.record_visit(book, "0003")
        except ValueError as exc:
            assert str(exc) == "0003 は台帳にありません"
        else:
            assert False, "台帳にない撮影を訪問として記録した"
        assert "visit" not in ledger.load(book)

        data = ledger.record_visit(book, "0001", session=_AT)
        assert data["visit"] == {"shot": "0001", "at": data["visit"]["at"], "latest": "0002", "session": _AT}
        assert "." in data["visit"]["at"]
        assert ledger.bookmark(book) == {
            "shot": "0001", "page": "0001", "number": 24, "label": "24", "next_label": "25", "visited": True,
        }
        ledger.record_reading(book, "0003", "", "capture", _reading("26"))
        assert ledger.bookmark(book) == {
            "shot": "0003", "page": "0003", "number": 26, "label": "26", "next_label": "27", "visited": False,
        }
        assert ledger.record_visit(book, "0001")["visit"]["session"] is None
        assert "visit" not in ledger.remove_shot(book, "0001")
        assert "visit" not in ledger.load(book)
        assert not ledger.bookmark(book)["visited"]


def test_clear_visit_matches_shot_and_time() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        ledger.ensure_shot(book, "0001", ["L"])
        ledger.ensure_shot(book, "0002", ["L"])
        first = ledger.record_visit(book, "0001")["visit"]
        assert "." in first["at"]
        second = ledger.record_visit(book, "0001")["visit"]
        assert second["at"] != first["at"]
        # 古い訪問の時刻を指定した解除は、同じ番号の新しい訪問を消さない。
        ledger.clear_visit(book, "0001", at=first["at"])
        assert ledger.load(book)["visit"] == second
        ledger.clear_visit(book, "0002", at=second["at"])
        assert ledger.load(book)["visit"] == second
        ledger.clear_visit(book, "0001", at=second["at"])
        assert "visit" not in ledger.load(book)
        ledger.record_visit(book, "0002")
        ledger.clear_visit(book)
        assert "visit" not in ledger.load(book)


def test_record_retake_clears_only_matching_visit() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        ledger.ensure_shot(book, "0001", ["L"])
        ledger.ensure_shot(book, "0002", ["L"])
        visit = ledger.record_visit(book, "0001")["visit"]

        ledger.record_retake(book, "0002")
        assert ledger.load(book)["visit"] == visit
        assert ledger.bookmark(book)["visited"] is True

        ledger.record_retake(book, "0001")
        assert "visit" not in ledger.load(book)
        assert ledger.bookmark(book)["visited"] is False


def test_invalid_visit() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        path = book / ledger.LEDGER_FILE
        data = _fixture({"0001": {"": "24"}})
        visit = {"shot": "0001", "latest": "0001", "at": _AT, "session": None}
        for invalid in (
            None, [], {**visit, "shot": "1"}, {**visit, "latest": 1},
            {**visit, "at": None}, {**visit, "session": False},
            {key: value for key, value in visit.items() if key != "session"},
        ):
            path.write_text(json.dumps({**data, "visit": invalid}), encoding="utf-8")
            try:
                ledger.load(book)
            except ValueError as exc:
                assert str(exc) == "ledger.json の記録形式が正しくありません"
            else:
                assert False, invalid


def test_visit_latest_can_precede_ledger_registration() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        for shot in ("0001", "0002"):
            ledger.ensure_shot(book, shot, [""])
        for invalid in ("3", "00003", "abcd", 3):
            try:
                ledger.record_visit(book, "0001", latest=invalid)
            except ValueError as exc:
                assert "latest" in str(exc)
            else:
                assert False, invalid

        assert ledger.record_visit(book, "0001", latest="0001")["visit"]["latest"] == "0002"
        data = ledger.record_visit(book, "0001", latest="0003")
        assert data["visit"]["latest"] == "0003"
        assert not data["derived"]["bookmark"]["visited"]
        data = ledger.ensure_shot(book, "0003", [""])
        assert data["derived"]["bookmark"]["visited"]
        assert data["derived"]["bookmark"]["shot"] == "0001"
        data = ledger.ensure_shot(book, "0004", [""])
        assert not data["derived"]["bookmark"]["visited"]
        assert data["derived"]["bookmark"]["shot"] == "0004"


def test_clear_visit() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        path = book / ledger.LEDGER_FILE
        assert ledger.clear_visit(book)["derived"]["bookmark"] is None
        assert not path.exists()
        for shot in ("0001", "0002"):
            ledger.ensure_shot(book, shot, [""])
        ledger.record_visit(book, "0001")
        cleared = ledger.clear_visit(book)
        assert "visit" not in cleared
        assert not cleared["derived"]["bookmark"]["visited"]
        assert cleared["derived"]["bookmark"]["shot"] == "0002"
        with patch.object(ledger, "_write", wraps=ledger._write) as write:
            assert ledger.clear_visit(book) == cleared
        write.assert_not_called()


def test_clear_visit_for_shot() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        for shot in ("0001", "0002"):
            ledger.ensure_shot(book, shot, [""])
        visited = ledger.record_visit(book, "0001")

        with patch.object(ledger, "_write", wraps=ledger._write) as write:
            assert ledger.clear_visit(book, shot="0002") == visited
        write.assert_not_called()
        assert ledger.load(book)["visit"]["shot"] == "0001"

        ledger.clear_visit(book, shot="0001")
        assert "visit" not in ledger.load(book)
        assert ledger.bookmark(book)["visited"] is False


def test_match_candidates() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        assert ledger.match_candidates(ledger.load(book), span=20, limit=6) == []
        path = book / ledger.LEDGER_FILE
        path.write_text(json.dumps(_fixture({
            "0001": {"": "xxiv"}, "0002": {"L": "22", "R": None}, "0003": {"": "24"},
            "0004": {"": "25"}, "0005": {"": "30"}, "0006": {},
        })), encoding="utf-8")
        assert ledger.match_candidates(ledger.load(book), span=20, limit=6) == []
        ledger.record_visit(book, "0003")
        data = ledger.load(book)
        inferred = next(page for page in data["derived"]["pages"] if page["page"] == "0002R")
        assert inferred["number"] == 23 and inferred["inferred"]
        assert ledger.match_candidates(data, span=6, limit=6) == ["0003", "0004", "0002", "0005"]
        assert ledger.match_candidates(data, span=1, limit=6) == ["0003", "0004", "0002"]
        assert ledger.match_candidates(data, span=0, limit=6) == ["0003"]
        assert ledger.match_candidates(data, span=20, limit=1, exclude=iter(["0003"])) == ["0004"]
        assert ledger.match_candidates(data, span=20, limit=0) == []


def test_match_candidates_uses_numbered_sides_of_bookmark() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        path = book / ledger.LEDGER_FILE
        path.write_text(json.dumps(_fixture({
            "0001": {"": "9998"}, "0002": {"L": "9999", "R": None},
        })), encoding="utf-8")
        data = ledger.load(book)
        assert data["derived"]["bookmark"]["page"] == "0002R"
        assert data["derived"]["bookmark"]["number"] is None
        assert ledger.match_candidates(data, span=1, limit=6) == ["0002", "0001"]

        path.write_text(json.dumps(_fixture({
            "0001": {"": "20"}, "0002": {"L": "21", "R": "22"}, "0003": {"": "23"},
        })), encoding="utf-8")
        data = ledger.record_visit(book, "0002")
        assert ledger.match_candidates(data, span=1, limit=6) == ["0002", "0003", "0001"]


def test_find_page() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        data = _fixture({"0012": {"L": "24", "R": None}, "0013": {"": "26"}, "0014": {"L": "xxiv", "R": "xxv"}})
        (book / ledger.LEDGER_FILE).write_text(json.dumps(data), encoding="utf-8")
        (book / "pages").mkdir()
        (book / "pages" / "0012L.png").touch()
        assert ledger.find_page(book, 24) == [{
            "page": "0012L", "shot": "0012", "side": "L", "label": "24", "inferred": False,
            "raw": "raw/0012.jpg", "page_image": "pages/0012L.png",
        }]
        assert ledger.find_page(book, 24, "roman")[0]["page"] == "0014L"
        assert ledger.find_page(book, 25) == []
        assert ledger.find_page(book, 25, inferred=True) == [{
            "page": "0012R", "shot": "0012", "side": "R", "label": "25", "inferred": True,
            "raw": "raw/0012.jpg", "page_image": None,
        }]
        assert ledger.find_page(book, 99, inferred=True) == []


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
        assert updated["shots"]["0012"]["sides"]["L"]["readings"] == {"capture": capture}
        assert updated["shots"]["0012"]["sides"]["R"]["readings"] == {}
        assert updated["shots"]["0013"]["sides"][""]["readings"] == {}


def test_refresh_discards_readings_for_unverified_layout() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        shot = "0012"
        image = book / "pages" / f"{shot}.png"
        layout_path = book / "layout" / f"{shot}.json"
        capture = _reading("24", 0.8)
        ledger.record_reading(book, shot, "", "capture", capture)
        lines = [line("top", "30", [2, 1, 20, 10], 0.99)]
        blocks = [block("page_number", text="31")]

        for unverified in ("changed_image", "missing_source", "unreadable_image"):
            make_page(book, shot, lines, blocks)
            valid, _ = ledger.refresh_from_results(book)
            page, = valid["derived"]["pages"]
            assert (page["number"], page["source"]) == (30, "ocr")
            assert set(valid["shots"][shot]["sides"][""]["readings"]) == {"capture", "ocr", "haiku"}

            if unverified == "changed_image":
                image.write_bytes(image.read_bytes() + b"changed")
            if unverified == "missing_source":
                layout = json.loads(layout_path.read_text(encoding="utf-8"))
                del layout["source"]
                layout_path.write_text(json.dumps(layout), encoding="utf-8")
            if unverified == "unreadable_image":
                with patch.object(page_input, "page_sha256", side_effect=PermissionError):
                    refreshed, _ = ledger.refresh_from_results(book)
            else:
                refreshed, _ = ledger.refresh_from_results(book)

            assert refreshed["shots"][shot]["sides"][""]["readings"] == {"capture": capture}
            page, = refreshed["derived"]["pages"]
            assert (page["number"], page["source"]) == (24, "capture")


def test_refresh_replaces_page_sides_only_for_shots_with_images() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        for shot in ("0012", "0013"):
            ledger.record_readings(book, [
                (shot, "L", "capture", _reading("24")),
                (shot, "R", "capture", _reading("25")),
            ])
        unprocessed = ledger.load(book)["shots"]["0013"]
        make_page(book, "0012", [line("top", "24", [2, 1, 20, 10])])

        refreshed, _ = ledger.refresh_from_results(book)

        shots = refreshed["shots"]
        assert set(shots["0012"]["sides"]) == {""}
        assert shots["0012"]["sides"][""]["readings"]["ocr"]["value"] == 24
        assert shots["0013"] == unprocessed


def test_refresh_does_not_restore_results_after_concurrent_retake() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory)
        for shot, number in (("0012", "24"), ("0013", "25")):
            make_page(book, shot, [line("top", number, [2, 1, 20, 10])], [block("page_number", text=number)])
        ledger.ensure_shot(book, "0012", [""])
        start = "2026-12-06T10:00:00.100000+09:00"
        retaken_at = "2026-12-06T01:00:00.200000+00:00"
        current_time = start
        original = rebuild._read_saved_response

        def retake_after_read(*args, **kwargs):
            nonlocal current_time
            result = original(*args, **kwargs)
            if args[1] == "0012":
                current_time = retaken_at
                ledger.record_retake(book, "0012")
                ledger.ensure_shot(book, "0012", ["L", "R"])
                ledger.record_readings(book, [
                    ("0012", "L", "capture", _reading("26")),
                    ("0012", "R", "capture", _reading("27")),
                ])
            return result

        with (
            patch.object(ledger, "_now", side_effect=lambda **kwargs: current_time),
            patch.object(rebuild, "_read_saved_response", side_effect=retake_after_read),
        ):
            refreshed, _ = ledger.refresh_from_results(book)
        assert refreshed["shots"]["0012"]["sides"] == {
            "L": {"readings": {"capture": _reading("26")}},
            "R": {"readings": {"capture": _reading("27")}},
        }
        assert set(refreshed["shots"]["0013"]["sides"][""]["readings"]) == {"ocr", "haiku"}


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
        ledger.ensure_shot(book, "0052", ["L", "R"])
        data = ledger.record_readings(book, [
            ("0051", "", "capture", _reading("35")), ("0052", "L", "capture", _reading("x")),
        ])["derived"]
        summary = call("check")
        assert summary["warnings"] == data["messages"]
        assert data["skipped_messages"] and summary["skipped"] == data["skipped"]
        for key in ("read_ranges", "bookmark", "sessions"):
            assert summary[key] == data[key]
        assert call("check", "--finish")["warnings"] == data["messages"] + data["skipped_messages"]
        assert call("find", "--number", "26")["matches"] == ledger.find_page(book, 26)
        assert call("find", "--number", "11", "--roman")["matches"] == []
        inferred, = call("find", "--number", "11", "--roman", "--inferred")["matches"]
        assert inferred["page"] == "0052R" and inferred["inferred"]
        call("find", code=2)
        call("place", "--shot", "0051", code=2)
        call("place", "--shot", "0051", "--after", "0012", "--clear", code=2)
        call("check", "--clear", code=2)


if __name__ == "__main__":
    test_parse_and_make_reading()
    test_readings_are_combined_by_number_and_series()
    test_missing_pages_and_double_turn()
    test_skipped_pages_and_read_ranges()
    test_duplicates_are_grouped_in_book_order()
    test_repeated_number_is_not_an_outlier()
    test_unnumbered_pages_are_inferred()
    test_added_shots_are_moved_with_unnumbered_shots()
    test_multiple_added_shots_are_sorted()
    test_parity_and_reading_direction()
    test_outlier_and_backwards_number()
    test_roman_front_matter()
    test_failed_reading_is_not_evidence_of_an_unnumbered_page()
    test_retake_and_save()
    test_retake_replaces_page_sides()
    test_sessions_and_bookmark_with_legacy_ledger()
    test_record_visit_and_remove_shot()
    test_clear_visit_matches_shot_and_time()
    test_record_retake_clears_only_matching_visit()
    test_invalid_visit()
    test_visit_latest_can_precede_ledger_registration()
    test_clear_visit()
    test_clear_visit_for_shot()
    test_match_candidates()
    test_match_candidates_uses_numbered_sides_of_bookmark()
    test_find_page()
    test_thread_writes_keep_every_reading()
    test_stale_lock_and_saved_derived()
    test_book_order()
    test_refresh_from_results()
    test_refresh_discards_readings_for_unverified_layout()
    test_refresh_replaces_page_sides_only_for_shots_with_images()
    test_refresh_does_not_restore_results_after_concurrent_retake()
    test_refresh_recovers_broken_ledger()
    test_cli()
    print("ページの台帳のテスト OK")
