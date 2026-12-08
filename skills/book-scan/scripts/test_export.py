# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "anthropic",
#   "cv2-enumerate-cameras",
#   "numpy",
#   "opencv-python",
#   "pillow",
#   "playwright",
#   "pypdf",
#   "pytest",
#   "send2trash",
# ]
# ///
import hashlib
import io
import json
import sys
import tempfile
from contextlib import ExitStack, nullcontext, redirect_stdout
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject, RectangleObject

sys.path.insert(0, str(Path(__file__).resolve().parent))

import export  # noqa: E402
import issues  # noqa: E402
import ledger  # noqa: E402
import page_input  # noqa: E402
import process  # noqa: E402
from test_cli import assert_summary  # noqa: E402
from test_issues import block, line  # noqa: E402
from test_markdown import make_page  # noqa: E402


@pytest.mark.parametrize(("options", "paper", "size"), [
    ([], "A4", (595, 842)),
    (["--layout", "flow", "--paper", "A5"], "A5", (420, 595)),
])
def test_flow_pdf_in_chromium(tmp_path, capsys, options, paper, size) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001", [line("body", "A printable paragraph.", [0, 0, 20, 10])], [
        block("paragraph", ("body",)),
    ])
    make_page(book, "0002", [line("body", "Image OCR", [0, 0, 20, 10])], mode="fallback")
    if options:
        (book / "book.json").write_text('{"paper": "Letter"}', encoding="utf-8")
    code = export.main(["--books-dir", str(tmp_path), "--book", book.name, *options])
    summary = json.loads(capsys.readouterr().out)
    if summary.get("error") == export.INSTALL_NOTE:
        pytest.skip("Chromium を起動できません")
    assert code == 0, summary
    assert summary["layout"] == "flow"
    assert summary["paper"] == paper
    assert summary["pages"] == ["0001", "0002"]
    assert [item["page"] for item in summary["fallback"]] == ["0002"]
    assert summary["figures"] == []
    assert summary["pdf"] == "pdf/book.pdf"
    pdf = book / summary["pdf"]
    with pdf.open("rb") as handle:
        pages = PdfReader(handle).pages
        assert len(pages) == summary["pdf_pages"] == 1
        assert (float(pages[0].mediabox.width), float(pages[0].mediabox.height)) == pytest.approx(size, abs=2)
        assert "A printable paragraph." in pages[0].extract_text()
        assert len(pages[0].images) == 1
        assert summary["text_chars_total"] == len(pages[0].extract_text())
    assert summary["pdf_bytes"] == pdf.stat().st_size
    assert (book / "pdf/book.flow.html").is_file()
    assert summary["pages_record"] == "pdf/book.pages.json"
    record_path = book / summary["pages_record"]
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert datetime.fromisoformat(record["generated_at"]).tzinfo is not None
    assert record == {
        "version": 1, "pdf": summary["pdf"], "layout": "flow", "paper": paper,
        "generated_at": record["generated_at"],
        "pages": [
            {
                "page": page_id, "source": source,
                "html_sha256": hashlib.sha256((book / "html" / f"{page_id}.html").read_bytes()).hexdigest(),
            }
            for page_id, source in (("0001", "haiku"), ("0002", "fallback"))
        ],
    }
    assert process.printed_fallback_pages(record_path) == ["0002"]
    notes = []
    assert issues._read_overflow_pages(book, pdf.name, notes) == {}
    assert notes == []


def _mock_chromium(print_html, scaled=0, fail=False):
    """印刷に渡った HTML のパスを print_html に記録する、Chromium の代わり。"""
    page = Mock()

    def goto(url, **_kwargs):
        from urllib.parse import unquote, urlparse
        path = Path(unquote(urlparse(url).path.lstrip("/") if sys.platform == "win32" else urlparse(url).path))
        print_html.append(path)
        assert path.is_file()

    def pdf(path, **_kwargs):
        if fail:
            raise TimeoutError("印刷できません")
        writer = PdfWriter()
        writer.add_blank_page(100, 100)
        with open(path, "wb") as handle:
            writer.write(handle)

    page.goto.side_effect = goto
    page.pdf.side_effect = pdf
    page.evaluate.return_value = scaled
    browser = Mock()
    browser.new_page.return_value = page
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=Mock(return_value=browser)))
    return {
        "playwright.sync_api": SimpleNamespace(
            Error=RuntimeError, TimeoutError=TimeoutError,
            sync_playwright=Mock(return_value=nullcontext(playwright)),
        ),
    }


@pytest.mark.parametrize("scaled", [0, 3])
def test_flow_prints_per_run_html(tmp_path, capsys, scaled) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001", [line("body", "A paragraph.", [0, 0, 20, 10])], [block("paragraph", ("body",))])
    printed = []
    with patch.dict(sys.modules, _mock_chromium(printed, scaled)):
        code = export.main(["--books-dir", str(tmp_path), "--book", book.name])
    summary = json.loads(capsys.readouterr().out)
    assert code == 0, summary
    assert len(printed) == 1
    assert printed[0].parent == book / "pdf"
    assert printed[0].name.startswith("_flow_print_") and printed[0].name != "book.flow.html"
    assert (book / "pdf/book.flow.html").is_file()
    assert sorted(path.name for path in (book / "pdf").iterdir()) == [
        "book.flow.html", "book.pages.json", "book.pdf",
    ]
    warned = [note for note in summary["warnings"] if "縮めて載せました" in note]
    assert warned == ([f"本文の幅を超える数式を {scaled} 個縮めて載せました"] if scaled else [])


def test_flow_print_failure_leaves_no_temp_html(tmp_path, capsys) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001", [line("body", "A paragraph.", [0, 0, 20, 10])], [block("paragraph", ("body",))])
    printed = []
    with patch.dict(sys.modules, _mock_chromium(printed, fail=True)):
        code = export.main(["--books-dir", str(tmp_path), "--book", book.name])
    assert code == 1 and json.loads(capsys.readouterr().out)["error"]
    assert len(printed) == 1
    assert not list((book / "pdf").glob("_flow_print_*"))
    assert not (book / "pdf/book.flow.html").exists()
    assert not (book / "pdf/book.pdf").exists()


def test_flow_wide_math_fits_in_chromium(tmp_path, capsys) -> None:
    book = tmp_path / "sample"
    rows = [" & ".join(f"a_{{{r}{c}}}" for c in range(20)) for r in range(3)]
    latex = r"\begin{pmatrix}" + r" \\ ".join(rows) + r"\end{pmatrix}"
    make_page(book, "0001", [line("ocr", "m", [0, 0, 30, 10])], [block("equation", ("ocr",), latex=latex)])
    code = export.main(["--books-dir", str(tmp_path), "--book", book.name, "--paper", "A5"])
    summary = json.loads(capsys.readouterr().out)
    if summary.get("error") == export.INSTALL_NOTE:
        pytest.skip("Chromium を起動できません")
    if any("KaTeX を取得できなかった" in note for note in summary["warnings"]):
        pytest.skip("KaTeX を取得できません")
    assert code == 0, summary
    assert any("本文の幅を超える数式を 1 個縮めて載せました" in note for note in summary["warnings"])
    left, right = 18 / 25.4 * 72, (148 - 18) / 25.4 * 72
    with (book / summary["pdf"]).open("rb") as handle:
        page = PdfReader(handle).pages[0]
        xs = []
        page.extract_text(visitor_text=lambda text, cm, tm, font, size: xs.append(tm[4] * cm[0] + cm[4]) if text.strip() else None)
    assert xs and min(xs) >= left - 2 and max(xs) <= right + 2


@pytest.mark.parametrize(("settings", "paper", "warns"), [
    (None, "A4", False),
    ('{}', "A4", False),
    ('{', "A4", False),
    ('{"paper": "B5"}', "B5", False),
    ('{"paper": "A3"}', "A4", True),
    ('{"paper": []}', "A4", True),
])
def test_flow_paper_from_book(tmp_path, capsys, settings, paper, warns) -> None:
    book = tmp_path / "sample"
    book.mkdir()
    if settings is not None:
        (book / "book.json").write_text(settings, encoding="utf-8")
    assert export.main(["--books-dir", str(tmp_path), "--book", book.name]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["paper"] == paper
    assert any("book.json の paper が不正" in note for note in summary["warnings"]) == warns
    assert summary["pages"] == []
    assert not (book / "pdf").exists()


@pytest.mark.parametrize(("options", "invalid"), [
    (["--layout", "flow", "--keep-page-size"], "--keep-page-size"),
    (["--layout", "page", "--paper", "A5"], "--paper"),
])
def test_incompatible_layout_options(capsys, options, invalid) -> None:
    assert export.main(["--book", "sample", *options]) == 2
    assert invalid in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("existing", [False, True])
def test_flow_input_error_preserves_pdf(tmp_path, capsys, existing) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001", [], [])
    (book / "html/0001.html").unlink()
    pdf = book / "pdf/book.pdf"
    record = book / "pdf/book.pages.json"
    if existing:
        pdf.parent.mkdir()
        pdf.write_bytes(b"previous PDF")
        record.write_bytes(b"previous record")
    assert export.main(["--books-dir", str(tmp_path), "--book", book.name]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["missing"] == ["0001"]
    assert summary["failed"][0]["page"] == "0001"
    assert not (book / "pdf/book.flow.html").exists()
    if existing:
        assert pdf.read_bytes() == b"previous PDF"
        assert record.read_bytes() == b"previous record"
    else:
        assert not pdf.exists()
        assert not record.exists()


def test_page_sort_key() -> None:
    assert sorted(["0010L", "0002R", "0010", "0002L"], key=export.page_sort_key) == [
        "0002L", "0002R", "0010", "0010L",
    ]


def test_select_pages() -> None:
    selected, skipped, missing = export.select_pages(["0001R", "0001L", "0001"], {"0001"})
    assert selected == ["0001"]
    assert skipped == ["0001L", "0001R"]
    assert missing == []
    assert export.select_pages(["0001L"], {"0001L", "0001R"}) == (["0001L"], [], ["0001R"])


def test_overflow_and_exit_code() -> None:
    assert 'document.body.dataset.overflow === "1"' in export.PAGE_OVERFLOW_JS
    assert export.exit_code([], []) == 0
    assert export.exit_code(["0001L"], []) == 1
    assert export.exit_code([], ["0001R"]) == 1
    assert export.exit_code(["0001L"], ["0001R"]) == 1
    for overflowed, fallback_exists, expected_action, expected_code in (
        (False, False, "print", 0),
        (False, True, "print", 0),
        (True, True, "fallback", 0),
        (True, False, "clipped", 1),
    ):
        action = export.overflow_action(overflowed, fallback_exists)
        assert action == expected_action
        clipped = ["0001R"] if action == "clipped" else []
        assert export.can_write_pdf([], clipped) == (expected_code == 0)
        assert export.exit_code([], clipped) == expected_code
    assert not export.can_write_pdf(["0001"], [])
    assert not export.can_write_pdf([], [], stale=["0001"])
    assert not export.can_write_pdf([], [], unrecorded=["0001"])


def test_check_html_input() -> None:
    assert export.check_html_input("<META content='current' name='rebuild-input'/>", "current") == "ok"
    assert export.check_html_input('<meta name="rebuild-input" content="other">', "current") == "stale"
    assert export.check_html_input('<meta name="rebuild-input">', "current") == "stale"
    assert export.check_html_input('<meta name="rebuild" content="haiku">', "current") == "unrecorded"


def test_rebuild_guidance() -> None:
    args = SimpleNamespace(book="sample", books_dir=None)
    command = "uv run skills/book-scan/scripts/rebuild.py --book=sample --pages 0001,0002 --force"
    guidance = export.rebuild_guidance(args, ["0001L", "0001R", "0002"])
    assert command in guidance
    assert "--books-dir" not in guidance
    args.books_dir = "private-path"
    guidance = export.rebuild_guidance(args, ["0001L", "0001R", "0002"])
    assert command in guidance
    assert "export と同じ --books-dir を付けてください" in guidance
    assert args.books_dir not in guidance


def test_rebuild_guidance_for_book_id_starting_with_hyphen() -> None:
    args = export.parse_args(["--book=-sample", "--layout", "page"])
    guidance = export.rebuild_guidance(args, ["0001L"])
    assert "uv run skills/book-scan/scripts/rebuild.py --book=-sample --pages 0001 --force" in guidance


def test_page_overflow_in_chromium() -> None:
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        print("SKIP: Playwright がないため Chromium のはみ出しテストを実行できません")
        return

    tall = '<div style="height:200px"></div>'
    fallback_meta = '<meta name="rebuild" content="fallback">'
    wide_pre = '<pre style="width:30px;overflow:hidden">' + "x" * 60 + "</pre>"
    wide_table = (
        '<table style="display:block;width:30px;overflow:hidden">'
        '<tr><td style="min-width:200px">文字</td></tr></table>'
    )
    cases = [
        ("高さ超過", "", "", tall, True),
        ("幅超過", "", "", '<div style="width:200px"></div>', True),
        ("pre の幅超過", "", "", wide_pre, True),
        ("table の幅超過", "", "", wide_table, True),
        ("範囲内", "", "", '<div style="height:50px">本文</div>', False),
        ("1px の超過", "", "", '<div style="height:101px"></div>', False),
        ("画像ページ", fallback_meta, "", tall, False),
        ("印がある画像ページ", fallback_meta, 'data-overflow="1"', "", False),
        (".page がない場合", "", "", None, False),
        (".page がなく印がある場合", "", 'data-overflow="1"', None, True),
    ]
    with ExitStack() as stack:
        try:
            playwright = stack.enter_context(sync_playwright())
            browser = playwright.chromium.launch(headless=True)
        except (PlaywrightError, OSError):
            print("SKIP: Chromium を起動できないため、はみ出しテストを実行できません")
            return
        stack.callback(browser.close)
        page = browser.new_page()
        for label, meta, body_attrs, content, expected in cases:
            wrapper = "" if content is None else (
                f'<div class="page" style="height:100px;width:100px;overflow:hidden">{content}</div>'
            )
            page.set_content(
                f'<!doctype html><head>{meta}</head><body {body_attrs}>{wrapper}'
                '<script>window.__pageReady = true;</script></body>'
            )
            page.wait_for_function("window.__pageReady === true")
            assert page.evaluate(export.PAGE_OVERFLOW_JS) is expected, label


def _write_page_inputs(book: Path, page_id: str) -> str:
    image = book / "pages" / f"{page_id}.png"
    image.write_bytes(b"original image")
    (book / "layout" / f"{page_id}.json").write_text('{"lines": []}', encoding="utf-8")
    value = page_input.html_input(page_input.page_sha256(image), [])
    return f'<meta name="rebuild-input" content="{value}">'


def _write_fallback_fixture(book: Path, page_id: str, input_meta: str, *, replacement: bool = False) -> Path:
    image_sha256 = page_input.page_sha256(book / "pages" / f"{page_id}.png")
    image_meta = page_input.fallback_image_input(image_sha256)
    suffix = ".fallback.html" if replacement else ".html"
    html = book / "html" / f"{page_id}{suffix}"
    html.write_text(
        f'<meta name="rebuild" content="fallback">{input_meta}'
        f'<meta name="fallback-image" content="{image_meta}"><img src="{page_id}.fallback.jpg">',
        encoding="utf-8",
    )
    (html.parent / f"{page_id}.fallback.jpg").touch()
    return html


def test_clipped_pages_preserve_existing_pdf() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        html, pages, pdf = (book / name for name in ("html", "pages", "pdf"))
        for directory in (html, pages, pdf, book / "layout"):
            directory.mkdir(parents=True, exist_ok=True)
        for page_id in ("0001L", "0002", "0003R", "0004"):
            meta = _write_page_inputs(book, page_id)
            (html / f"{page_id}.html").write_text('<meta name="rebuild" content="haiku">' + meta, encoding="utf-8")
            if page_id == "0002":
                _write_fallback_fixture(book, page_id, meta, replacement=True)
        (html / "0003R.fallback.html").write_text('<meta name="rebuild-input" content="outdated">', encoding="utf-8")
        (html / "0004.fallback.html").write_text("legacy", encoding="utf-8")
        original = pdf / "book.pdf"
        original.write_bytes(b"original PDF")

        page = Mock()
        page.evaluate.side_effect = [True, True, True, True]
        browser = Mock()
        browser.new_page.return_value = page
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=Mock(return_value=browser)))
        writer = Mock()
        modules = {
            "playwright.sync_api": SimpleNamespace(
                Error=RuntimeError, TimeoutError=TimeoutError,
                sync_playwright=Mock(return_value=nullcontext(playwright)),
            ),
            "pypdf": SimpleNamespace(PdfReader=Mock(), PdfWriter=Mock(return_value=writer)),
        }
        output = io.StringIO()
        with patch.dict(sys.modules, modules), redirect_stdout(output):
            assert export.main(["--books-dir", tmp, "--book", book.name, "--layout", "page"]) == 1
        assert page.goto.call_args_list == [call((html / name).resolve().as_uri()) for name in (
            "0001L.html", "0002.html", "0002.fallback.html", "0003R.html", "0004.html",
        )]
        page.pdf.assert_not_called()
        writer.write.assert_not_called()
        assert original.read_bytes() == b"original PDF"
        assert list(pdf.iterdir()) == [original]
        summary = json.loads(output.getvalue())
        assert summary["clipped"] == ["0001L", "0003R", "0004"]
        assert summary["overflow"] == ["0001L", "0002", "0003R", "0004"]
        assert summary["missing"] == []
        assert summary["stale"] == ["0003R"]
        assert summary["unrecorded"] == ["0004"]
        assert "uv run skills/book-scan/scripts/rebuild.py --book=sample --pages 0001 --force" in summary["error"]
        assert any(note.startswith("0002:") and "差し替えた" in note for note in summary["warnings"])


def test_export_pages_record() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        for name in ("html", "pages", "layout"):
            (book / name).mkdir(parents=True)
        sources = {"0001L": "haiku", "0002R": "fallback", "0003L": "overflow_fallback"}
        expected = []
        for page_id, source in sources.items():
            meta = _write_page_inputs(book, page_id)
            primary = book / "html" / f"{page_id}.html"
            if source == "fallback":
                _write_fallback_fixture(book, page_id, meta)
            else:
                primary.write_bytes(('<meta name="rebuild" content="haiku">\r\n' + meta).encode("utf-8"))
                if source == "overflow_fallback":
                    _write_fallback_fixture(book, page_id, meta, replacement=True)
            expected.append({
                "page": page_id, "source": source, "html_sha256": hashlib.sha256(primary.read_bytes()).hexdigest(),
            })

        printed = PdfWriter()
        for _ in sources:
            printed.add_blank_page(width=400, height=600)
        buffer = io.BytesIO()
        printed.write(buffer)
        page = Mock()
        page.evaluate.side_effect = [False, True]
        page.main_frame.child_frames = [Mock() for _ in sources]
        page.pdf.return_value = buffer.getvalue()
        browser = Mock()
        browser.new_page.return_value = page
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=Mock(return_value=browser)))
        sync_api = SimpleNamespace(
            Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=lambda: nullcontext(playwright),
        )
        output = io.StringIO()
        args = ["--books-dir", tmp, "--book", book.name, "--layout", "page", "--output", "print.copy.pdf"]
        with patch.dict(sys.modules, {"playwright.sync_api": sync_api}), redirect_stdout(output):
            assert export.main(args) == 0, output.getvalue()
        summary = json.loads(output.getvalue())
        assert summary["overflow"] == ["0003L"]
        assert summary["pages_record"] == "pdf/print.copy.pages.json"
        record_path = book / summary["pages_record"]
        record = json.loads(record_path.read_text(encoding="utf-8"))
        generated_at = datetime.fromisoformat(record["generated_at"])
        assert generated_at.microsecond == 0 and generated_at.tzinfo is not None
        assert record == {
            "version": 1, "pdf": "pdf/print.copy.pdf", "generated_at": record["generated_at"], "pages": expected,
            "layout": "page",
        }
        assert process.printed_fallback_pages(record_path) == ["0002R", "0003L"]
        notes = []
        assert issues._read_overflow_pages(book, "print.copy.pdf", notes) == {
            "0003L": expected[2]["html_sha256"],
        }
        assert notes == []
        pdf = book / record["pdf"]
        assert len(PdfReader(pdf).pages) == 3
        original_pdf, original_record = pdf.read_bytes(), record_path.read_bytes()
        assert page.goto.call_args_list[:-1] == [
            call((book / "html" / f"{name}.html").resolve().as_uri())
            for name in ("0001L", "0002R", "0003L", "0003L.fallback")
        ]
        assert "/_book_print_" in page.goto.call_args.args[0]
        page.pdf.assert_called_once()
        assert not list((book / "html").glob("_book_print_*.html"))

        (book / "html" / "0003L.fallback.jpg").unlink()
        page.evaluate.side_effect = [False, True]
        output = io.StringIO()
        with patch.dict(sys.modules, {"playwright.sync_api": sync_api}), redirect_stdout(output):
            assert export.main(args) == 1
        assert json.loads(output.getvalue())["stale"] == ["0003L"]
        assert pdf.read_bytes() == original_pdf and record_path.read_bytes() == original_record

        _write_fallback_fixture(book, "0003L", _write_page_inputs(book, "0003L"), replacement=True)
        ledger.record_readings(book, [
            (page_id[:4], page_id[4:], "capture", ledger.make_reading("ok", text=number, confidence=0.9))
            for page_id, number in zip(sources, ("20", "22", "21"), strict=True)
        ])
        page.reset_mock()
        page.evaluate.side_effect = [False, True]
        output = io.StringIO()
        with patch.dict(sys.modules, {"playwright.sync_api": sync_api}), redirect_stdout(output):
            assert export.main(args) == 0, output.getvalue()
        assert json.loads(output.getvalue())["pages"] == ["0001L", "0003L", "0002R"]
        reordered = json.loads(record_path.read_text(encoding="utf-8"))
        assert reordered["pages"] == [expected[0], expected[2], expected[1]]
        assert len(PdfReader(pdf).pages) == 3
        assert page.goto.call_args_list[:-1] == [
            call((book / "html" / f"{name}.html").resolve().as_uri())
            for name in ("0001L", "0003L", "0003L.fallback", "0002R")
        ]
        assert "/_book_print_" in page.goto.call_args.args[0]


def test_fallback_with_missing_jpeg_or_outdated_meta_is_stale() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        for name in ("html", "pages", "layout"):
            (book / name).mkdir(parents=True)
        meta = _write_page_inputs(book, "0001")
        path = _write_fallback_fixture(book, "0001", meta)
        jpg = path.with_suffix(".fallback.jpg")
        jpg.unlink()
        for html in (None, meta, meta + '<meta name="fallback-image" content="0:old">'):
            if html is not None:
                jpg.touch()
                path.write_text('<meta name="rebuild" content="fallback">' + html, encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                assert export.main(["--books-dir", tmp, "--book", book.name, "--layout", "page"]) == 1
            summary = json.loads(output.getvalue())
            assert summary["stale"] == ["0001"]
            assert "rebuild.py --book=sample --pages 0001 --force" in summary["error"]
            assert not (book / "pdf").exists()


def test_invalid_inputs_preserve_existing_pdf() -> None:
    for problem in ("missing", "image_changed", "layout_invalid", "unrecorded"):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp) / "sample"
            html, pages, layout, pdf = (book / name for name in ("html", "pages", "layout", "pdf"))
            for directory in (html, pages, layout, pdf):
                directory.mkdir(parents=True, exist_ok=True)
            for page_id in ("0001", "0002"):
                meta = _write_page_inputs(book, page_id)
                (html / f"{page_id}.html").write_text('<meta name="rebuild" content="haiku">' + meta, encoding="utf-8")
            target = html / "0002.html"
            if problem == "missing":
                target.unlink()
            elif problem == "image_changed":
                (pages / "0002.png").write_bytes(b"replacement image")
            elif problem == "layout_invalid":
                (layout / "0002.json").write_text('{"lines": [{}]}', encoding="utf-8")
            else:
                target.write_text("legacy HTML", encoding="utf-8")
            original = pdf / "book.pdf"
            original.write_bytes(b"original PDF")
            output = io.StringIO()
            sync_playwright = Mock(side_effect=AssertionError("unexpected Chromium launch"))
            modules = {
                "playwright.sync_api": SimpleNamespace(
                    Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=sync_playwright,
                ),
                "pypdf": SimpleNamespace(PdfReader=Mock(), PdfWriter=Mock()),
            }
            with patch.dict(sys.modules, modules), redirect_stdout(output):
                assert export.main(["--books-dir", tmp, "--book", book.name, "--layout", "page"]) == 1
            sync_playwright.assert_not_called()
            assert original.read_bytes() == b"original PDF"
            assert list(pdf.iterdir()) == [original]
            summary = json.loads(output.getvalue())
            expected_status = "stale" if problem in ("image_changed", "layout_invalid") else problem
            for status in ("missing", "stale", "unrecorded"):
                assert summary[status] == (["0002"] if status == expected_status else [])
            assert "uv run skills/book-scan/scripts/rebuild.py --book=sample --pages 0002 --force" in summary["error"]
            assert "export と同じ --books-dir を付けてください" in summary["error"]
            assert ("ocr.py" in summary["error"]) == (problem != "unrecorded")
            assert tmp not in output.getvalue()


def test_export_reports_missing_when_no_html() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        pages = book / "pages"
        pages.mkdir(parents=True)
        for filename in ("0001R.png", "0001L.png", "cover.png"):
            (pages / filename).touch()
        (pages / "0002.png").mkdir()
        html = book / "html"
        html.mkdir()
        (html / "0001L.fallback.html").touch()
        output = io.StringIO()
        with redirect_stdout(output):
            assert export.main(["--books-dir", tmp, "--book", book.name, "--layout", "page"]) == 1
        summary = json.loads(output.getvalue())
        assert_summary(summary, "export", book.name, 1)
        assert summary["pages"] == summary["missing"]
        assert summary["failed"] == [
            {"page": page, "reason": "ページ HTML がありません"} for page in summary["missing"]
        ]
        assert "/html にページ HTML がありません" in summary["error"]
        assert "ocr.py からやり直し" in summary["error"]
        assert summary["missing"] == ["0001L", "0001R"]
        assert summary["warnings"] == [
            f"{page}: HTML がないため PDF に入っていません" for page in summary["missing"]
        ]
        assert not (book / "pdf").exists()


def test_read_page_size_mm() -> None:
    assert export.read_page_size_mm(
        '<head><meta name="page-size-mm" content="148.0 210.0"></head>'
    ) == (148.0, 210.0)
    assert export.read_page_size_mm("<META content='210.5 297' name='page-size-mm'/>") == (210.5, 297.0)
    assert export.read_page_size_mm('<meta name="viewport" content="width=device-width">') is None
    for value in ("broken", "148", "148 210 300", "0 210", "148 -210", "nan 210", "148 inf"):
        assert export.read_page_size_mm(f'<meta name="page-size-mm" content="{value}">') is None


def test_normalize_page_sizes() -> None:
    writer = PdfWriter()
    pages = []
    for page_id, width, height in (("0001", 400, 600), ("0002L", 410, 590), ("0002R", 420, 640)):
        page = writer.add_blank_page(width, height)
        stream = DecodedStreamObject()
        stream.set_data(b"10 10 5 5 re f\n")
        page[NameObject("/Contents")] = stream
        pages.append((page_id, page))

    first = pages[0][1]
    first.mediabox = RectangleObject((2, 3, 402, 603))
    first.cropbox = RectangleObject((3, 4, 401, 602))
    first.trimbox = RectangleObject((4, 5, 400, 601))

    scale = min(410 / 420, 600 / 640)
    summary = export.normalize_page_sizes(pages)
    assert summary == {
        "page_size_mm": [144.6, 211.7],
        "scaled_pages": [{"page_id": "0002R", "scale": round(scale, 3)}],
    }
    for (_, page), expected_matrix in zip(pages, (
        [1, 0, 0, 1, 3, -3],
        [1, 0, 0, 1, 0, 5],
        [scale, 0, 0, scale, (410 - 420 * scale) / 2, 0],
    ), strict=True):
        assert tuple(page.mediabox) == (0, 0, 410, 600)
        operations = page.get_contents().operations
        assert [operands for operands, operator in operations if operator == b"cm"] == [expected_matrix]
        assert ([10, 10, 5, 5], b"re") in operations
    assert tuple(first.cropbox) == (0, 0, 410, 600)
    assert tuple(first.trimbox) == (0, 0, 410, 600)

    writer = PdfWriter()
    pages = [("0001", writer.add_blank_page(400, 600)), ("0002", writer.add_blank_page(401, 600))]
    assert export.normalize_page_sizes(pages)["scaled_pages"] == []
    assert all(tuple(page.mediabox) == (0, 0, 400.5, 600) for _, page in pages)


def test_export_page_sizes_in_chromium() -> None:
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        print("SKIP: Playwright がないため Chromium の PDF 寸法テストを実行できません")
        return

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        for name in ("html", "pages", "layout"):
            (book / name).mkdir(parents=True)
        page_ids = ("0001", "0002", "0003")
        widths = (100, 140, 120)
        heights = (160, 180, 160)
        for page_id, width, height in zip(page_ids, widths, heights, strict=True):
            meta = _write_page_inputs(book, page_id)
            (book / "html" / f"{page_id}.html").write_text(
                f'<!doctype html><meta charset="utf-8"><meta name="rebuild" content="haiku">{meta}'
                f'<meta name="page-size-mm" content="{width} {height}">'
                f'<p>Page text {page_id}</p><script>window.__pageReady = true;</script>',
                encoding="utf-8",
            )

        args = ["--books-dir", tmp, "--book", book.name, "--layout", "page"]
        output = io.StringIO()
        with redirect_stdout(output):
            result = export.main([*args, "--keep-page-size", "--output", "original.pdf"])
        original_summary = json.loads(output.getvalue())
        if original_summary.get("error") == export.INSTALL_NOTE:
            print("SKIP: Chromium を起動できないため、PDF 寸法テストを実行できません")
            return
        assert result == 0, original_summary
        assert original_summary["page_size_mm"] is None
        assert original_summary["scaled_pages"] == []
        original_pages = PdfReader(book / "pdf" / "original.pdf").pages
        assert len(original_pages) == len(page_ids)
        for page, width, height in zip(original_pages, widths, heights, strict=True):
            assert float(page.mediabox.width) * export.MM_PER_POINT == pytest.approx(width, abs=0.5)
            assert float(page.mediabox.height) * export.MM_PER_POINT == pytest.approx(height, abs=0.5)

        output = io.StringIO()
        with redirect_stdout(output):
            result = export.main(args)
        summary = json.loads(output.getvalue())
        assert result == 0, summary
        assert summary["page_size_mm"] == [120.0, 160.0]
        assert summary["scaled_pages"] == [{"page_id": "0002", "scale": round(120 / 140, 3)}]
        normalized = PdfReader(book / "pdf" / "book.pdf").pages
        for page_id, page in zip(page_ids, normalized, strict=True):
            assert float(page.mediabox.width) * export.MM_PER_POINT == pytest.approx(120, abs=0.001)
            assert float(page.mediabox.height) * export.MM_PER_POINT == pytest.approx(160, abs=0.001)
            assert f"Page text {page_id}" in page.extract_text()


def test_batch_pdf_order_fallback_and_font_sharing(tmp_path: Path, capsys) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    book = tmp_path / "sample"
    for folder in ("html", "pages", "layout", "figures"):
        (book / folder).mkdir(parents=True)
    (book / "figures" / "ready.js").write_text("window.__pageReady = true;", encoding="utf-8")
    selected = []
    labels = []
    for number in range(1, 11):
        page_id = f"{number:04d}"
        meta = _write_page_inputs(book, page_id)
        path = book / "html" / f"{page_id}.html"
        fallback = number == 5
        label = f"{'Replacement' if fallback else 'Page'} {page_id}"
        content = (
            '<meta name="page-size-mm" content="148 210">'
            '<style>body { font-family: sans-serif; }</style>'
            f'<p>{label}</p><p>The quick brown fox jumps over the lazy dog 0123456789.</p>'
            '<script src="../figures/ready.js"></script>'
        )
        if fallback:
            path.write_text(
                f'<!doctype html><meta name="rebuild" content="haiku">{meta}'
                '<body data-overflow="1">Original text<script src="../figures/ready.js"></script>',
                encoding="utf-8",
            )
            path = _write_fallback_fixture(book, page_id, meta, replacement=True)
            path.write_text("<!doctype html>" + path.read_text(encoding="utf-8") + content, encoding="utf-8")
        else:
            path.write_text(
                f'<!doctype html><meta name="rebuild" content="haiku">{meta}{content}', encoding="utf-8",
            )
        selected.append(path)
        labels.append(label)

    result = export.main(["--books-dir", str(tmp_path), "--book", book.name, "--layout", "page"])
    summary = json.loads(capsys.readouterr().out)
    if summary.get("error") == export.INSTALL_NOTE:
        pytest.skip("Chromium を起動できません")
    assert result == 0, summary
    book_pdf = book / summary["pdf"]
    assert summary["overflow"] == ["0005"]
    assert summary["pdf_bytes"] == book_pdf.stat().st_size
    assert len(summary["warnings"]) == 1 and "画像のページに差し替えた" in summary["warnings"][0]
    assert not list((book / "html").glob("_book_print_*.html"))
    for label, page in zip(labels, PdfReader(book_pdf).pages, strict=True):
        assert page.extract_text().splitlines()[0] == label

    writer = PdfWriter()
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            for path in selected:
                page.goto(path.as_uri())
                page.wait_for_function("window.__pageReady === true")
                pdf = page.pdf(width="148mm", height="210mm", margin=export.PRINT_MARGIN, print_background=True)
                writer.add_page(PdfReader(io.BytesIO(pdf)).pages[0])
        finally:
            browser.close()
    individual = io.BytesIO()
    writer.write(individual)
    assert summary["pdf_bytes"] < individual.tell()


@pytest.mark.parametrize("problem", ["count", "size", "print"])
def test_batch_retries_or_cleans_up_on_failure(tmp_path: Path, capsys, problem: str) -> None:
    import app

    book = tmp_path / "sample"
    for folder in ("html", "pages", "layout", "pdf"):
        (book / folder).mkdir(parents=True)
    paths = []
    for page_id in ("0001", "0002", "0003"):
        meta = _write_page_inputs(book, page_id)
        path = book / "html" / f"{page_id}.html"
        path.write_text(
            f'<meta name="rebuild" content="haiku">{meta}<meta name="page-size-mm" content="148 210">',
            encoding="utf-8",
        )
        paths.append(path)
    original = book / "pdf" / "book.pdf"
    original.write_bytes(b"original PDF")

    writer = PdfWriter()
    writer.add_blank_page(width=420, height=595)
    buffer = io.BytesIO()
    writer.write(buffer)
    if problem == "size":
        writer.add_blank_page(width=200, height=300)
        wrong_size = io.BytesIO()
        writer.write(wrong_size)
    page = Mock()
    page.evaluate.return_value = False
    page.main_frame.child_frames = [Mock(), Mock()]
    browser = Mock()
    browser.new_page.return_value = page
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=Mock(return_value=browser)))
    sync_api = SimpleNamespace(
        Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=lambda: nullcontext(playwright),
    )
    batch_files = []

    def print_pdf(**kwargs) -> bytes:
        if kwargs["prefer_css_page_size"]:
            active = list((book / "html").glob("_book_print_*.html"))
            assert len(active) == 1
            batch_files.extend(active)
            assert not app.BOOK_FILE_NAMES["html"].fullmatch(active[0].name)
            assert all(frame.wait_for_function.called for frame in page.main_frame.child_frames)
            if problem == "print":
                raise RuntimeError("print failed")
            if problem == "size":
                return wrong_size.getvalue()
            page.main_frame.child_frames = [Mock()]
        return buffer.getvalue()

    page.pdf.side_effect = print_pdf
    args = ["--books-dir", str(tmp_path), "--book", book.name, "--layout", "page"]
    if problem == "size":
        args.append("--keep-page-size")
    with patch.dict(sys.modules, {"playwright.sync_api": sync_api}), patch.object(export, "PRINT_BATCH_SIZE", 2):
        result = export.main(args)
    summary = json.loads(capsys.readouterr().out)
    assert result == int(problem == "print"), summary
    assert batch_files and not any(path.exists() for path in batch_files)
    assert not list((book / "html").glob("_book_print_*.html"))
    assert [entry.args[0] for entry in page.goto.call_args_list[:3]] == [path.as_uri() for path in paths]
    if problem == "print":
        assert "print failed" in summary["error"]
        assert original.read_bytes() == b"original PDF"
    else:
        assert len(PdfReader(original).pages) == 3
        warning = "一括印刷" if problem == "count" else "ページごとの用紙寸法を維持できなかった"
        assert sum(warning in note for note in summary["warnings"]) == 1
        assert [entry.kwargs["prefer_css_page_size"] for entry in page.pdf.call_args_list] == [
            True, False, False, problem == "count",
        ]


if __name__ == "__main__":
    test_page_sort_key()
    test_select_pages()
    test_overflow_and_exit_code()
    test_check_html_input()
    test_rebuild_guidance()
    test_rebuild_guidance_for_book_id_starting_with_hyphen()
    test_page_overflow_in_chromium()
    test_clipped_pages_preserve_existing_pdf()
    test_export_pages_record()
    test_fallback_with_missing_jpeg_or_outdated_meta_is_stale()
    test_invalid_inputs_preserve_existing_pdf()
    test_export_reports_missing_when_no_html()
    test_read_page_size_mm()
    test_normalize_page_sizes()
    test_export_page_sizes_in_chromium()
    print("OK")
