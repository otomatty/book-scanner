# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import page_input  # noqa: E402


def test_is_vertical() -> None:
    for value in (True, "true", " TrUe\t"):
        assert page_input.is_vertical(value) is True
    for value in (False, "false", " False ", "", None, 1):
        assert page_input.is_vertical(value) is False


def test_html_input_includes_normalized_orientation() -> None:
    line = {"id": "l0", "text": "本文", "box": [1, 2, 3, 4]}
    horizontal = [{**line, "vertical": False}]
    vertical = [{**line, "vertical": True}]
    assert page_input.layout_sha256(horizontal) == page_input.layout_sha256(vertical)
    assert page_input.html_input("page", horizontal) != page_input.html_input("page", vertical)
    assert page_input.html_input("page", [line]) == page_input.html_input("page", horizontal)
    assert page_input.html_input("page", [{**line, "vertical": " True "}]) == page_input.html_input("page", vertical)


if __name__ == "__main__":
    test_is_vertical()
    test_html_input_includes_normalized_orientation()
    print("OK")
