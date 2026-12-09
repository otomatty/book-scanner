# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
import hashlib
import io
import json
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import issues  # noqa: E402
from test_cli import assert_summary
import page_input  # noqa: E402

PAGE_IMAGE = cv2.imencode(".png", np.full((100, 80, 3), 255, dtype=np.uint8))[1].tobytes()


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def line(line_id: str, text: str, box: list[int], confidence: float = 0.69) -> dict:
    return {"id": line_id, "text": text, "box": box, "confidence": confidence}


def block(kind: str, ids: tuple[str, ...] = (), **values) -> dict:
    return {
        "kind": kind, "line_ids": list(ids), "text": "", "heading_level": 0,
        "latex": "", "table_rows": [], "box": [], **values,
    }


def make_page(
    book: Path, page: str, lines: list[dict], blocks: list[dict] | None = None,
    *, mode: str | None = "haiku", stale: bool = False, scale: float = 0.5,
) -> None:
    for name in ("pages", "layout", "html"):
        (book / name).mkdir(parents=True, exist_ok=True)
    image = book / "pages" / f"{page}.png"
    image.write_bytes(PAGE_IMAGE)
    digest = page_input.page_sha256(image)
    write_json(book / "layout" / f"{page}.json", {
        "height": 100, "lines": lines, "source": {"sha256": digest, "bytes": len(PAGE_IMAGE)},
    })
    if mode is not None:
        input_id = "old" if stale else page_input.html_input(digest, lines)
        (book / "html" / f"{page}.html").write_text(
            f'<meta name="rebuild" content="{mode}"><meta name="rebuild-input" content="{input_id}">',
            encoding="utf-8",
        )
    if blocks is not None:
        response = book / "html" / f"{page}.haiku.json"
        write_json(response, {"blocks": blocks})
        write_json(book / "html" / f"{page}.haiku.meta.json", {
            "page_sha256": digest, "layout_sha256": page_input.layout_sha256(lines),
            "response_sha256": hashlib.sha256(response.read_bytes()).hexdigest(),
            "page_width": 80, "page_height": 100, "sent_width": 40, "sent_height": 50,
            "scale": scale, "model": "fixture", "effort": "fixture",
        })


def collect(book: Path, *args: str) -> tuple[dict, dict]:
    with redirect_stdout(io.StringIO()) as stdout:
        assert issues.main(["--book", book.name, "--books-dir", str(book.parent), *args]) == 0
    report = json.loads((book / "review" / "issues.json").read_text(encoding="utf-8"))
    return json.loads(stdout.getvalue()), report


def test_all_kinds() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        long_code = "あ" * 205
        lines = [
            line("code1", long_code, [6, 20, 30, 26]),
            line("code2", "b", [2, 27, 35, 34]),
            line("missing", "c", [8, 20, 18, 25]),
            line("table", "文字列の食い違い 表", [5, 35, 30, 39]),
            line("same-table", "ＡＢ", [5, 40, 25, 44]),
            line("empty-table", "表", [5, 44, 25, 46]),
            line("head", "OCR 柱", [0, 1, 20, 6]),
            line("number", "誤読した番号", [0, 7, 20, 12]),
            line("body-ok", "境界", [0, 55, 20, 60], 0.7),
            line("body-low", "本文", [0, 61, 20, 66]),
            line("unplaced", "未配置", [0, 68, 20, 74]),
        ]
        make_page(book, "0001L", lines, [
            block("code", ("code1", "code2"), text="い" * 207, box=[0, 0, 1, 1]),
            block("code", ("missing",), text=" "),
            block("table", ("table",), table_rows=[["Haiku", "", "表"]], box=[0, 0, 10, 10]),
            block("table", ("same-table",), table_rows=[["A ", " B"]], box=[0, 0, 10, 10]),
            block("table", ("empty-table",), table_rows=[["", " "]], box=[0, 0, 10, 10]),
            block("equation", latex="x^2", box=[2, 3, 11, 8]),
            block("running_head", ("head",), text="Haiku 柱"),
            block("page_number", ("number",), text=" １０ "),
            block("page_number", text="99"),
            block("paragraph", ("body-ok", "body-low", "unknown", "unknown")),
        ])
        make_page(book, "0001R", [], [block("page_number", text="11")])
        make_page(book, "0002", [], [block("page_number", text="12")])
        make_page(book, "0003", [], [block("page_number", text="15")])
        make_page(book, "0004L", [line("fallback", "画像", [2, 3, 12, 9])], mode="fallback", stale=True)
        make_page(book, "0004R", [line("unreadable", "本文", [2, 3, 12, 9])])
        make_page(book, "0005", [], mode=None)
        (book / "layout" / "0005.json").unlink()
        make_page(book, "0006", [], mode="fallback")
        (book / "layout" / "0006.json").write_text("{", encoding="utf-8")
        make_page(book, "0007", [], [])
        (book / "pages" / "0007.png").write_bytes(b"different")
        make_page(book, "0008", [], [])
        (book / "pages" / "ignored.png").write_bytes(b"ignored")
        entries = [
            {"shots": [
                {"file": "0001.jpg", "blurry": True, "blur": 0.9},
                {"file": "0002.jpg", "blurry": True, "blur": 0.9},
                {"file": "0004.jpg", "blurry": False, "blur": 0.1},
            ]},
            {"shots": [
                {"file": "0001.jpg", "blurry": False, "blur": 0.2},
                {"file": "0002.jpg"},
                {"file": "0004.jpg", "blurry": True, "blur": 0.8},
            ]},
        ]
        (book / "scan_log.jsonl").write_text(
            json.dumps(entries[0]) + "\n{\n" + json.dumps(entries[1]) + "\n", encoding="utf-8",
        )

        summary, report = collect(book)
        rows = {row["page"]: row for row in report["pages"]}
        assert report["version"] == 1
        assert report["book"] == book.name
        assert report["min_confidence"] == 0.7
        assert datetime.fromisoformat(report["generated_at"]).microsecond == 0
        assert report["pages_checked"] == [
            "0001L", "0001R", "0002", "0003", "0004L", "0004R", "0005", "0006", "0007", "0008",
        ]
        assert list(rows) == ["0001L", "0002", "0003", "0004L", "0004R", "0005", "0006", "0007"]
        assert_summary(summary, "issues", book.name, 0)
        assert summary["pages"] == report["pages_checked"]
        assert summary["review_pages"] == list(rows)
        assert summary["output"] == "review/issues.json"
        message = "p.13–14 が抜けています（撮影 0002 と 0003 のあいだ）。2 枚同時にめくった可能性があります"
        assert summary["warnings"] == ["scan_log.jsonl の 2 行目を読めません", message]
        assert summary["ledger"]["messages"] == [message]
        assert all(count > 0 for kind, count in summary["counts"].items()
                   if kind not in ("page_number_duplicate", "page_number_mismatch"))
        assert set(summary["counts"]) == set(issues.KINDS)
        assert summary["counts"]["low_confidence"] == 3
        assert summary["counts"]["blur"] == 2
        assert summary["counts"]["page_number_gap"] == 2
        assert summary["info_counts"] == {"code_text_minor": 0, "table_text_minor": 0}
        assert all(row["info"] == [] for row in rows.values())

        items = rows["0001L"]["items"]
        assert [item["kind"] for item in items] == [
            "unknown_line_ids", "equation_latex", "code_text_differs", "code_text_missing",
            "low_confidence", "table_text_differs", "low_confidence", "low_confidence",
            "unplaced_lines", "low_confidence",
        ]
        unknown, equation, code, missing, code_low, table, table_low, low, unplaced, also_low = items
        assert unknown == {"kind": "unknown_line_ids", "box": None, "count": 1, "line_ids": ["unknown"]}
        assert equation == {"kind": "equation_latex", "box": [4, 6, 22, 16], "latex": "x^2", "ocr_text": ""}
        assert code == {
            "kind": "code_text_differs", "box": [2, 20, 35, 34], "ocr_chars": 206,
            "haiku_chars": 207, "ocr_text": long_code + "\nb", "haiku_text": "い" * 207,
            "longest_diff": 207,
            "diff": [{"ocr": long_code + "b", "haiku": "い" * 207, "before": "", "after": ""}],
        }
        assert missing["haiku_chars"] == 0
        assert missing["longest_diff"] == 1
        assert missing["diff"] == [{"ocr": "c", "haiku": "", "before": "", "after": ""}]
        assert table["box"] == [5, 35, 30, 39]
        assert table["ocr_text"] == "文字列の食い違い 表"
        assert table["haiku_text"] == "Haiku\n表"
        assert code_low["line_id"] == "missing"
        assert table_low["line_id"] == "empty-table"
        assert low == {
            "kind": "low_confidence", "box": [0, 61, 20, 66], "line_id": "body-low",
            "text": "本文", "confidence": 0.69,
        }
        assert unplaced["line_id"] == also_low["line_id"] == "unplaced"
        assert rows["0001L"]["reasons"]["low_confidence"] == 4
        for here, other in (("0002", "0003"), ("0003", "0002")):
            assert rows[here]["items"] == [{
                "kind": "page_number_gap", "box": None, "other_page": other,
                "first": 13, "last": 14, "label": "p.13–14", "count": 2, "cause": "double_turn", "message": message,
            }]
        for page in ("0004L", "0004R"):
            assert {"kind": "blur", "box": None, "blur": 0.8, "file": "0004.jpg"} in rows[page]["items"]
        assert rows["0004R"]["items"][0]["reason"] == "保存済み Haiku 応答のメタデータがありません"
        assert "layout がありません" in rows["0005"]["items"][0]["reason"]
        assert rows["0006"]["reasons"]["not_rebuilt"] == 1
        assert "今のページ画像" in rows["0007"]["items"][0]["reason"]


def test_overflow_fallback_record() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        make_page(book, "0001L", [], [])
        make_page(book, "0002R", [], mode="fallback")
        pdf = book / "pdf"
        pdf.mkdir()
        record_path = pdf / "printed.copy.pages.json"
        primary = book / "html" / "0001L.html"
        sources = [
            {"page": page, "source": "overflow_fallback", "html_sha256": hashlib.sha256(
                (book / "html" / f"{page}.html").read_bytes(),
            ).hexdigest()}
            for page in ("0001L", "0002R")
        ]
        record = {
            "version": 1, "pdf": "pdf/printed.copy.pdf",
            "generated_at": "2026-12-04T12:00:00+09:00", "pages": sources,
        }
        write_json(record_path, record)
        summary, _ = collect(book)
        assert summary["counts"]["fallback"] == 1
        args = ("--pdf-name", "printed.copy.pdf")
        summary, report = collect(book, *args)
        assert summary["counts"]["fallback"] == 2
        assert summary["review_pages"] == ["0001L", "0002R"]
        assert [row["items"] for row in report["pages"]] == [
            [{"kind": "fallback", "box": None, "cause": "overflow"}],
            [{"kind": "fallback", "box": None, "cause": "rebuild"}],
        ]

        original = primary.read_bytes()
        primary.write_bytes(original + b"\r\n")
        summary, report = collect(book, *args, "--pages", "1")
        assert summary["counts"]["fallback"] == 1
        assert [row["page"] for row in report["pages"]] == ["0002R"]
        primary.write_bytes(original)
        summary, _ = collect(book, *args, "--pages", "1")
        assert summary["counts"]["fallback"] == 2

        for invalid in ("{", json.dumps({**record, "pages": [*sources, {"page": "0003"}]})):
            record_path.write_text(invalid, encoding="utf-8")
            summary, _ = collect(book, *args)
            assert summary["counts"]["fallback"] == 1
            assert any("pdf/printed.copy.pages.json" in note for note in summary["warnings"])


def test_summary_records_html_sha256() -> None:
    # 確認一覧の成功の記録は、確認した html 全体の sha256 をページごとに残す。
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        make_page(book, "0001L", [], [])
        make_page(book, "0001R", [], [])
        summary, _ = collect(book, "--pages", "1")
        expected = {
            page: hashlib.sha256((book / "html" / f"{page}.html").read_bytes()).hexdigest()
            for page in ("0001L", "0001R")
        }
        assert summary["html_sha256"] == expected
        (book / "html" / "0001R.html").unlink()
        summary, _ = collect(book, "--pages", "1")
        assert set(summary["html_sha256"]) == {"0001L"}


def test_partial_update_with_different_pdf() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        make_page(book, "0001", [], [])
        make_page(book, "0002", [], [])
        pdf = book / "pdf"
        pdf.mkdir()
        sources = [
            {"page": page, "source": "haiku", "html_sha256": hashlib.sha256(
                (book / "html" / f"{page}.html").read_bytes(),
            ).hexdigest()}
            for page in ("0001", "0002")
        ]
        record = {
            "version": 1, "generated_at": "2026-12-04T12:00:00+09:00",
            "pdf": "pdf/alternate.pdf", "pages": sources,
        }
        write_json(pdf / "alternate.pages.json", record)
        write_json(pdf / "book.pages.json", {
            **record, "pdf": "pdf/book.pdf",
            "pages": [sources[0], {**sources[1], "source": "overflow_fallback"}],
        })

        summary, first = collect(book)
        assert first["pdf_name"] == "book.pdf"
        assert summary["counts"]["fallback"] == 1
        assert summary["review_pages"] == ["0002"]
        assert first["pages"][0]["items"] == [{"kind": "fallback", "box": None, "cause": "overflow"}]

        summary, updated = collect(book, "--pdf-name", "book.pdf", "--pages", "1")
        assert summary["warnings"] == []
        assert updated["pages"] == first["pages"]

        args = ("--pdf-name", "alternate.pdf", "--pages", "1")
        note = "印刷記録を読む PDF が前回と違うため全ページを調べ直しました"
        summary, updated = collect(book, *args)
        assert summary["warnings"] == [note]
        assert summary["counts"]["fallback"] == 0
        assert updated["pdf_name"] == "alternate.pdf"
        assert updated["pages_checked"] == ["0001", "0002"]
        assert updated["pages"] == []

        del updated["pdf_name"]
        write_json(book / "review" / "issues.json", updated)
        summary, restored = collect(book, *args)
        assert summary["warnings"] == [note]
        assert restored["pdf_name"] == "alternate.pdf"


def test_text_diff_severity() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "text-diffs"
        box = [5, 10, 30, 18]
        make_page(book, "0001", [
            line("slashes", "11", [5, 10, 30, 18]),
            line("tree", "├-項目", [5, 20, 30, 28]),
            line("bracket", "実行(x]", [5, 30, 30, 38]),
            line("similar", "ｌＩ｜！Ｏoθー一", [5, 40, 30, 48]),
        ], [
            block("code", ("bracket",), text="実行(x)"),
            block("code", ("slashes",), text="//"),
            block("code", ("tree",), text="├─項目"),
            block("code", ("similar",), text="////000"),
        ])
        prefix, suffix = "abcdefghijk", "qrstuvwxyz"
        for page, kind, inserted in (
            ("0002", "code", "あいうえおかき"),
            ("0003", "code", "あいうえおかきく"),
            ("0004", "table", "あいうえおかき"),
            ("0005", "table", "あいうえおかきく"),
        ):
            ocr = [line("start", prefix, box), line("extra", inserted, box), line("end", suffix, box)]
            ids = ("start", "extra", "end")
            response = (block("code", ids, text=f"{prefix}\n{suffix}") if kind == "code"
                        else block("table", ids, table_rows=[[prefix, suffix]], box=[0, 0, 1, 1]))
            make_page(book, page, ocr, [response])

        summary, report = collect(book)
        rows = {row["page"]: row for row in report["pages"]}
        assert list(rows) == report["pages_checked"] == ["0001", "0002", "0003", "0004", "0005"]
        assert summary["review_pages"] == ["0003", "0005"]
        assert summary["counts"]["code_text_differs"] == summary["counts"]["table_text_differs"] == 1
        assert summary["info_counts"] == {"code_text_minor": 2, "table_text_minor": 1}
        small = rows["0001"]
        assert small["items"] == [] and small["reasons"] == {}
        assert [item["kind"] for item in small["info"]] == ["code_text_minor"] * 4
        assert [item["longest_diff"] for item in small["info"]] == [0, 0, 1, 0]
        assert small["info"][0]["diff"] == [{"ocr": "11", "haiku": "//", "before": "", "after": ""}]

        for minor_page, review_page, kind in (("0002", "0003", "code"), ("0004", "0005", "table")):
            minor, review = rows[minor_page], rows[review_page]
            assert minor["items"] == [] and minor["reasons"] == {}
            assert review["info"] == [] and review["reasons"] == {f"{kind}_text_differs": 1}
            for item, size, reason in (
                (minor["info"][0], 7, f"{kind}_text_minor"),
                (review["items"][0], 8, f"{kind}_text_differs"),
            ):
                assert item["kind"] == reason and item["longest_diff"] == size
                assert item["box"] == box
                assert item["diff"] == [{
                    "ocr": "あいうえおかきく"[:size], "haiku": "", "before": "defghijk", "after": "qrstuvwx",
                }]

        _, updated = collect(book, "--pages", "3")
        assert updated["pages"] == report["pages"]
        report["pages"][0]["info"][0]["box"] = []
        write_json(book / "review" / "issues.json", report)
        summary, updated = collect(book, "--pages", "3")
        assert updated["pages"] == report["pages"][1:]
        assert updated["pages_checked"] == report["pages_checked"][1:]
        assert summary["warnings"] == ["review/issues.json の 0001 の結果を読めないため捨てました"]


def test_diff_limit() -> None:
    anchors = [chr(0x4E00 + index) for index in range(23)]
    detail = issues._text_item("code", "a".join(anchors), "b".join(anchors))
    assert detail["longest_diff"] == 1
    assert len(detail["diff"]) == 20
    assert all(entry["ocr"] == "a" and entry["haiku"] == "b" for entry in detail["diff"])
    long_change = "あいうえおかきく"
    detail = issues._text_item("code", "a".join(anchors) + long_change, "b".join(anchors))
    assert detail["longest_diff"] == 8
    assert len(detail["diff"]) == 20
    assert detail["diff"][-1] == {
        "ocr": long_change, "haiku": "", "before": "a".join(anchors)[-8:], "after": "",
    }


def test_empty_code() -> None:
    assert issues._text_item("code", "", "") is None
    assert issues._text_item("code", " ─│\n", " \n") is None
    assert issues._text_item("code", " OCR ─ ", " \n")["kind"] == "code_text_missing"


def test_low_confidence_for_ocr_fallback_blocks() -> None:
    blocks = [
        block("table", ("empty-table",), box=[0, 0, 10, 2]),
        block("table", ("blank-cells",), table_rows=[["", " \t"]], box=[0, 2, 10, 5]),
        block("equation", ("blank-latex",), latex=" \t"),
        block("code", ("blank-code",), text=" \t"),
        block("table", ("filled-table",), table_rows=[[" OCR "]], box=[0, 10, 10, 12]),
        block("equation", ("filled-latex",), latex=" x^2 "),
        block("code", ("filled-code",), text=" OCR "),
        block("running_head", ("header",)),
        block("page_number", ("number",)),
        block("figure", ("figure",), box=[0, 22, 10, 25]),
    ]
    lines = [
        line(entry["line_ids"][0], "OCR", [0, index * 5, 20, index * 5 + 4], 0.1)
        for index, entry in enumerate(blocks)
    ]
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "ocr-fallback"
        make_page(book, "0001", lines, blocks)
        summary, report = collect(book)

    assert summary["counts"]["low_confidence"] == 1
    assert report["pages"][0]["reasons"]["low_confidence"] == 4
    assert [item["line_id"] for item in report["pages"][0]["items"]
            if item["kind"] == "low_confidence"] == [
        "empty-table", "blank-cells", "blank-latex", "blank-code",
    ]


def test_ocr_lines_belong_to_their_first_block() -> None:
    paragraph_line = line("body", "paragraph text", [0, 0, 30, 5], 0.1)
    code_line = line("L1", "abcdefgh", [10, 20, 30, 25], 0.1)
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "duplicate-lines"
        make_page(book, "0001", [code_line], [
            block("code", ("L1", "L1"), text="abcdefgh"),
        ])
        make_page(book, "0002", [paragraph_line, code_line], [
            block("paragraph", ("body",)),
            block("code", ("body", "L1"), text="abcdefgh"),
        ])
        make_page(book, "0003", [code_line], [
            block("code", ("L1",), text="abcdefgh"),
            block("paragraph", ("L1",)),
        ])
        make_page(book, "0004", [paragraph_line, code_line], [
            block("paragraph", ("L1", "body")),
            block("code", ("body", "L1"), text="abcdefgh", box=[5, 10, 15, 13]),
        ])
        summary, report = collect(book)

    assert report["pages_checked"] == ["0001", "0002", "0003", "0004"]
    assert summary["review_pages"] == ["0002", "0004"]
    assert summary["counts"]["low_confidence"] == 2
    assert summary["info_counts"] == {"code_text_minor": 0, "table_text_minor": 0}
    paragraph_first, all_lines_used = report["pages"]
    assert paragraph_first["reasons"] == {"low_confidence": 1}
    assert [item["line_id"] for item in paragraph_first["items"]] == ["body"]
    assert all_lines_used["reasons"] == {"low_confidence": 2, "code_text_differs": 1}
    assert [item["line_id"] for item in all_lines_used["items"] if item["kind"] == "low_confidence"] == ["body", "L1"]
    code_issue = next(item for item in all_lines_used["items"] if item["kind"] == "code_text_differs")
    assert code_issue["ocr_text"] == ""
    assert code_issue["box"] == [10, 20, 30, 26]


def test_invalid_block_box() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "invalid-box"
        make_page(book, "0001", [line("ocr", "数式", [0, 0, 2, 2])], [
            block("equation", latex="x", box=[0, 0, 10**400, 10]),
        ])
        make_page(book, "0002", [], [
            block("equation", latex="y", box=[50, 70, -2, 5]),
        ])
        summary, report = collect(book)
        assert summary["review_pages"] == ["0001", "0002"]
        first, second = report["pages"]
        assert first["reasons"] == {"haiku_response_unreadable": 1, "low_confidence": 1}
        assert first["items"][0]["reason"]
        assert second["items"] == [{
            "kind": "equation_latex", "box": [0, 10, 80, 100], "latex": "y", "ocr_text": "",
        }]


def test_partial_number_gaps() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "number-gaps"
        make_page(book, "0001", [], [block("page_number", text="10")])
        make_page(book, "0002", [], [block("page_number", text="12")])
        summary, report = collect(book, "--pages", "1")
        assert report["pages_checked"] == ["0001"]
        assert summary["review_pages"] == ["0001", "0002"]
        assert summary["counts"]["page_number_gap"] == 2
        for row, other in zip(report["pages"], ("0002", "0001")):
            assert row["reasons"] == {"page_number_gap": 1}
            assert row["items"][0]["other_page"] == other

        make_page(book, "0002", [], [block("page_number", text="11")])
        summary, report = collect(book, "--pages", "2")
        assert summary["warnings"] == []
        assert summary["review_pages"] == []
        assert summary["counts"]["page_number_gap"] == 0
        assert report["pages_checked"] == ["0001", "0002"]
        assert report["pages"] == []


def test_partial_number_findings_and_legacy_gap() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "partial-numbers"
        for index, number in enumerate((20, 23, 23, 10), start=1):
            make_page(book, f"{index:04d}", [], [block("page_number", text=str(number))])
        issues.ledger.refresh_from_results(book)
        issues.ledger.set_after(book, "0004", "0003")
        summary, report = collect(book, "--pages", "1")
        assert report["pages_checked"] == ["0001"]
        assert summary["counts"]["page_number_gap"] == 2
        assert summary["counts"]["page_number_duplicate"] == 2
        assert summary["counts"]["page_number_mismatch"] == 1
        gap, duplicate, mismatch = summary["ledger"]["messages"]
        rows = {row["page"]: row for row in report["pages"]}
        assert rows["0001"]["items"][0]["message"] == gap
        for page, other in (("0002", "0003"), ("0003", "0002")):
            assert rows[page]["items"][-1] == {
            "kind": "page_number_duplicate", "box": None, "number": 23, "label": "p.23",
                "other_pages": [other], "message": duplicate,
            }
        assert rows["0004"]["items"] == [{
            "kind": "page_number_mismatch", "box": None, "number": 10, "expected": 24, "message": mismatch,
        }]
        rows["0002"]["items"][0] = {
            "kind": "page_number_gap", "box": None, "other_page": "0001", "page_number": 23,
        }
        write_json(book / "review" / "issues.json", report)
        for index, number in enumerate((21, 22, 23), start=2):
            make_page(book, f"{index:04d}", [], [block("page_number", text=str(number))])
        summary, report = collect(book, "--pages", "1")
        assert summary["warnings"] == []
        assert all(not summary["ledger"][key] for key in (
            "missing", "skipped", "duplicates", "mismatches", "messages", "skipped_messages",
        ))
        assert report["pages_checked"] == ["0001"]
        assert report["pages"] == []


def test_skipped_pages_do_not_require_review() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "skipped-pages"
        make_page(book, "0001", [], [block("page_number", text="29")])
        make_page(book, "0002", [], [block("page_number", text="58")])
        summary, report = collect(book)
        assert summary["warnings"] == summary["review_pages"] == report["pages"] == []
        assert summary["counts"]["page_number_gap"] == 0
        skipped, = summary["ledger"]["skipped"]
        assert skipped["label"] == "p.30–57"
        assert summary["ledger"]["skipped_messages"] == [skipped["message"]]
        assert [span["label"] for span in summary["ledger"]["read_ranges"]] == ["p.29", "p.58"]
        assert summary["ledger"]["bookmark"]["label"] == "58"


def test_review_follows_book_order() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "book-order"
        for page, number in (("0001", "20"), ("0002", "22"), ("0051", "21")):
            make_page(book, page, [line("number", number, [2, 90, 20, 97])], mode="fallback")
        summary, report = collect(book)
        assert report["pages_checked"] == ["0001", "0002", "0051"]
        assert [row["page"] for row in report["pages"]] == summary["review_pages"] == ["0001", "0051", "0002"]
        assert summary["ledger"]["messages"] == []


def test_ledger_failure_keeps_review_available() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "ledger-error"
        for index, number in enumerate((20, 23, 23, 10), start=1):
            make_page(book, f"{index:04d}", [], [block("page_number", text=str(number))])
        issues.ledger.refresh_from_results(book)
        issues.ledger.set_after(book, "0004", "0003")
        _, previous = collect(book, "--pages", "1")
        expected = {row["page"]: row["items"] for row in previous["pages"]}
        assert {item["kind"] for items in expected.values() for item in items} == set(issues.PAGE_NUMBER_KINDS)
        make_page(book, "0001", [], mode="fallback")
        with patch.object(issues.ledger, "refresh_from_results", side_effect=ValueError("更新失敗")):
            for options in (("--pages", "1"), (), ("--pages", "1", "--min-confidence", "0.5")):
                summary, report = collect(book, *options)
                assert "ページの台帳を更新できませんでした（更新失敗）" in summary["warnings"]
                assert summary["ledger"] == {
                    "missing": [], "duplicates": [], "mismatches": [], "messages": [],
                    "skipped": [], "skipped_messages": [], "read_ranges": [], "bookmark": None,
                }
                assert report["pages"][0]["reasons"] == {"fallback": 1, "page_number_gap": 1}
                actual = {
                    row["page"]: [item for item in row["items"] if item["kind"] in issues.PAGE_NUMBER_KINDS]
                    for row in report["pages"]
                }
                assert actual == expected


def test_removed_page() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "removed"
        make_page(book, "0001", [], mode="fallback")
        make_page(book, "0002", [], mode="fallback")
        make_page(book, "0003", [], [])
        _, report = collect(book)
        assert report["pages_checked"] == ["0001", "0002", "0003"]
        assert [row["page"] for row in report["pages"]] == ["0001", "0002"]
        for page in ("0002", "0003"):
            (book / "pages" / f"{page}.png").unlink()
        summary, report = collect(book, "--pages", "1")
        assert summary["review_pages"] == report["pages_checked"] == ["0001"]
        assert [row["page"] for row in report["pages"]] == ["0001"]


def test_partial_update_and_recovery() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "partial"
        make_page(book, "0001L", [], [block("page_number", text="21")], stale=True)
        make_page(book, "0001R", [], [])
        make_page(book, "0002", [], [block("page_number", text="25")])
        make_page(book, "0003", [line("ocr", "本文", [0, 0, 2, 2])], mode="fallback")
        summary, first = collect(book, "--pages", "3,1")
        assert first["pages_checked"] == ["0001L", "0001R", "0003"]
        assert summary["review_pages"] == ["0001L", "0001R", "0002", "0003"]
        assert first["pages"][0]["reasons"] == {"stale": 1}
        assert first["pages"][1]["reasons"] == {"page_number_gap": 1}
        assert first["pages"][1]["items"][0]["other_page"] == "0002"
        assert first["pages"][-1]["reasons"] == {"fallback": 1, "low_confidence": 1}

        make_page(book, "0001L", [], [block("page_number", text="23")])
        summary, updated = collect(book, "--pages", "1")
        assert summary["pages"] == ["0001L", "0001R"]
        assert summary["review_pages"] == ["0003"]
        assert updated["pages"] == first["pages"][-1:]
        assert updated["pages_checked"] == first["pages_checked"]

        summary, updated = collect(book, "--pages", "1", "--min-confidence", "0.5")
        assert summary["review_pages"] == ["0003"]
        assert summary["warnings"] == ["しきい値が前回と違うため全ページを調べ直しました"]
        assert updated["min_confidence"] == 0.5
        assert updated["pages"][0]["reasons"] == {"fallback": 1}
        assert updated["pages_checked"] == ["0001L", "0001R", "0002", "0003"]

        output = book / "review" / "issues.json"
        output.write_text("{", encoding="utf-8")
        summary, restored = collect(book)
        assert summary["warnings"] == []
        assert restored["pages_checked"] == ["0001L", "0001R", "0002", "0003"]
        for broken in ("{", '{"version":1,"book":"partial","pages_checked":[],"pages":{}}'):
            output.write_text(broken, encoding="utf-8")
            summary, restored = collect(book, "--pages", "2")
            assert any("作り直し" in note for note in summary["warnings"])
            assert restored["pages_checked"] == ["0002"]
            assert restored["pages"] == []


def test_error_exit() -> None:
    with tempfile.TemporaryDirectory() as directory:
        result = subprocess.run(
            [sys.executable, str(Path(issues.__file__)), "--book", "missing", "--books-dir", directory],
            capture_output=True, encoding="utf-8", check=False,
        )
        assert result.returncode == 1
        assert_summary(json.loads(result.stdout), "issues", "missing", 1)
        assert directory not in result.stdout
    for args in ([], ["--book", "../invalid"], ["--book", "sample", "--pages", "a"],
                 ["--book", "sample", "--min-confidence", "nan"], ["--book", "sample", "--min-confidence", "1.01"]):
        with redirect_stdout(io.StringIO()) as stdout:
            assert issues.main(args) == 2
        book_id = "sample" if "sample" in args else None
        assert_summary(json.loads(stdout.getvalue()), "issues", book_id, 2)


if __name__ == "__main__":
    test_all_kinds()
    test_overflow_fallback_record()
    test_partial_update_with_different_pdf()
    test_text_diff_severity()
    test_diff_limit()
    test_empty_code()
    test_low_confidence_for_ocr_fallback_blocks()
    test_ocr_lines_belong_to_their_first_block()
    test_invalid_block_box()
    test_partial_number_gaps()
    test_partial_number_findings_and_legacy_gap()
    test_skipped_pages_do_not_require_review()
    test_review_follows_book_order()
    test_ledger_failure_keeps_review_available()
    test_removed_page()
    test_partial_update_and_recovery()
    test_error_exit()
