# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import export  # noqa: E402


def test_page_sort_key() -> None:
    assert sorted(["0010L", "0002R", "0010", "0002L"], key=export.page_sort_key) == [
        "0002L", "0002R", "0010", "0010L",
    ]


def test_select_pages() -> None:
    selected, skipped = export.select_pages(["0001R", "0001L", "0001"], {"0001"})
    assert selected == ["0001"]
    assert skipped == ["0001L", "0001R"]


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
    test_read_page_size_mm()
    print("OK")
