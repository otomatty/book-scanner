# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""下書きと添削の、カメラも API も使わない確認。"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gt_draft  # noqa: E402
import gt_review  # noqa: E402
import numpy as np  # noqa: E402


def _assert_near(paper, rect, tol) -> None:
    for got, expected in zip(paper, rect):
        assert abs(got - expected) <= tol, (paper, rect)


def test_find_page_regions() -> None:
    height, width = 800, 1200
    spread = np.zeros((height, width, 3), dtype=np.uint8)
    rect = (100, 150, 1100, 650)
    x0, y0, x1, y1 = rect
    spread[y0:y1, x0:x1] = 255
    line = (x0 + x1) // 2
    spread[y0:y1, line - 2 : line + 2] = 0
    result = gt_draft.find_page_regions(spread)
    _assert_near(result["paper"], rect, 24)
    assert result["gutter"] is not None
    assert abs(result["gutter"] - line) <= 0.02 * (x1 - x0)
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]
    assert result["pages"][0]["box"][2] == result["gutter"]
    assert result["pages"][1]["box"][0] == result["gutter"]

    single = np.zeros((800, 600, 3), dtype=np.uint8)
    portrait = (150, 40, 450, 740)
    single[portrait[1] : portrait[3], portrait[0] : portrait[2]] = 255
    result = gt_draft.find_page_regions(single)
    _assert_near(result["paper"], portrait, 24)
    assert result["gutter"] is None
    assert len(result["pages"]) == 1
    assert result["pages"][0]["id_suffix"] == ""
    assert result["pages"][0]["box"] == result["paper"]


def test_ids() -> None:
    assert gt_draft.BOOK_ID_RE.fullmatch("book_1-A")
    assert gt_draft.BOOK_ID_RE.fullmatch("../x") is None
    assert gt_draft.BOOK_ID_RE.fullmatch("a/b") is None
    assert gt_review.BOOK_ID_RE.fullmatch("book_1-A")
    assert gt_review.BOOK_ID_RE.fullmatch("../x") is None
    assert gt_review.PAGE_ID_RE.fullmatch("0001")
    assert gt_review.PAGE_ID_RE.fullmatch("0001L")
    assert gt_review.PAGE_ID_RE.fullmatch("0001R")
    assert gt_review.PAGE_ID_RE.fullmatch("0001X") is None
    assert gt_review.PAGE_ID_RE.fullmatch("../x") is None


def test_parse_pages() -> None:
    assert gt_draft.parse_pages("1-3,7") == [1, 2, 3, 7]


def test_diff() -> None:
    ops = gt_review.diff_texts("abc", "abd")
    assert [(op["op"], op["a"], op["b"]) for op in ops] == [
        ("equal", "ab", "ab"),
        ("replace", "c", "d"),
    ]
    assert gt_review.diff_texts(None, "abd") == []
    assert gt_review.diff_texts("abc", None) == []


def test_save() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "0001.txt"
        gt_review.save_gt_text(path, "あいう\r\nえお")
        assert path.read_bytes() == "あいう\nえお\n".encode("utf-8")
        gt_review.save_gt_text(path, "a\r\nb\r\n")
        data = path.read_bytes()
        assert b"\r" not in data
        assert data == b"a\nb\n"


if __name__ == "__main__":
    test_find_page_regions()
    test_ids()
    test_parse_pages()
    test_diff()
    test_save()
    print("OK")
