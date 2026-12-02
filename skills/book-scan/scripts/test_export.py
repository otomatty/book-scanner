# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import export  # noqa: E402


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


def test_export_reports_missing_when_no_html() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        pages = book / "pages"
        pages.mkdir(parents=True)
        for filename in ("0001R.png", "0001L.png", "cover.png"):
            (pages / filename).touch()
        (pages / "0002.png").mkdir()
        output = io.StringIO()
        with redirect_stdout(output):
            assert export.main(["--books-dir", tmp, "--book", book.name]) == 1
        summary = json.loads(output.getvalue())
        assert summary["missing"] == ["0001L", "0001R"]
        assert summary["notes"] == [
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


if __name__ == "__main__":
    test_page_sort_key()
    test_select_pages()
    test_overflow_and_exit_code()
    test_export_reports_missing_when_no_html()
    test_read_page_size_mm()
    print("OK")
