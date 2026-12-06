# /// script
# requires-python = ">=3.11"
# dependencies = ["pypdf"]
# ///
import hashlib
import io
import json
import sys
import tempfile
from contextlib import ExitStack, nullcontext, redirect_stdout
from datetime import datetime
from pathlib import Path
from statistics import mean
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject, RectangleObject

sys.path.insert(0, str(Path(__file__).resolve().parent))

import export  # noqa: E402
import ledger  # noqa: E402
import page_input  # noqa: E402
from test_cli import assert_summary  # noqa: E402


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
    args = export.parse_args(["--book=-sample"])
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
            assert export.main(["--books-dir", tmp, "--book", book.name]) == 1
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
        printed.add_blank_page(width=400, height=600)
        buffer = io.BytesIO()
        printed.write(buffer)
        page = Mock()
        page.evaluate.side_effect = [False, True]
        page.pdf.return_value = buffer.getvalue()
        browser = Mock()
        browser.new_page.return_value = page
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=Mock(return_value=browser)))
        sync_api = SimpleNamespace(
            Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=lambda: nullcontext(playwright),
        )
        output = io.StringIO()
        args = ["--books-dir", tmp, "--book", book.name, "--output", "print.copy.pdf"]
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
        }
        pdf = book / record["pdf"]
        assert len(PdfReader(pdf).pages) == 3
        original_pdf, original_record = pdf.read_bytes(), record_path.read_bytes()
        assert page.goto.call_args_list == [
            call((book / "html" / f"{name}.html").resolve().as_uri())
            for name in ("0001L", "0002R", "0003L", "0003L.fallback")
        ]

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
        assert page.goto.call_args_list == [
            call((book / "html" / f"{name}.html").resolve().as_uri())
            for name in ("0001L", "0003L", "0003L.fallback", "0002R")
        ]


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
                assert export.main(["--books-dir", tmp, "--book", book.name]) == 1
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
                assert export.main(["--books-dir", tmp, "--book", book.name]) == 1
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
            assert export.main(["--books-dir", tmp, "--book", book.name]) == 1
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
        page_ids = ("0001", "0002")
        for page_id, width in zip(page_ids, (100, 120), strict=True):
            meta = _write_page_inputs(book, page_id)
            (book / "html" / f"{page_id}.html").write_text(
                f'<!doctype html><meta charset="utf-8"><meta name="rebuild" content="haiku">{meta}'
                f'<meta name="page-size-mm" content="{width} 160">'
                f'<p>Page text {page_id}</p><script>window.__pageReady = true;</script>',
                encoding="utf-8",
            )

        args = ["--books-dir", tmp, "--book", book.name]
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
        sizes = [(float(page.mediabox.width), float(page.mediabox.height)) for page in original_pages]
        assert len(sizes) == 2 and sizes[0] != sizes[1]

        output = io.StringIO()
        with redirect_stdout(output):
            result = export.main(args)
        summary = json.loads(output.getvalue())
        assert result == 0, summary
        width, height = map(mean, zip(*sizes, strict=True))
        assert summary["page_size_mm"] == [round(size * 25.4 / 72, 1) for size in (width, height)]
        assert summary["scaled_pages"] == [{"page_id": "0002", "scale": round(width / sizes[1][0], 3)}]
        normalized = PdfReader(book / "pdf" / "book.pdf").pages
        assert tuple(normalized[0].mediabox) == tuple(normalized[1].mediabox)
        for page_id, page in zip(page_ids, normalized, strict=True):
            assert abs(float(page.mediabox.width) - width) < 0.0001
            assert abs(float(page.mediabox.height) - height) < 0.0001
            assert f"Page text {page_id}" in page.extract_text()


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
