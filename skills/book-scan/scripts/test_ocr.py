# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ocr  # noqa: E402


def test_convert_ndlocr() -> None:
    first = {
        "boundingBox": [[81, 124], [81, 153], [464, 124], [464, 153]],
        "id": 2,
        "isVertical": "false",
        "text": "横書き",
        "isTextline": "true",
        "confidence": 0.902,
        "class_index": 1,
    }
    second = {**first, "id": 1, "text": "次の行"}
    third = {
        **first,
        "boundingBox": [[200, 130], [160, 180], [205, 180], [155, 125]],
        "id": 0,
        "isVertical": "true",
        "text": "縦書き",
        "confidence": 0.81,
        "class_index": 2,
    }
    raw = {
        "contents": [[first, second], [third]],
        "imginfo": {
            "img_width": 1100,
            "img_height": 1600,
            "img_path": str(Path.cwd() / "input" / "0001L.png"),
            "img_name": "0001L.png",
        },
    }
    result = ocr.convert_ndlocr(raw, "0001L", 1100, 1600)
    assert result["page"] == "0001L"
    assert result["image"] == "pages/0001L.png"
    assert (result["width"], result["height"], result["engine"]) == (1100, 1600, "ndlocr-lite")
    assert result["lines"][0] == {
        "id": "l0", "block": 0, "order": 0, "text": "横書き", "box": [81, 124, 464, 153],
        "confidence": 0.902, "vertical": False, "class_index": 1,
    }
    assert [line["id"] for line in result["lines"]] == ["l0", "l1", "l2"]
    assert [line["order"] for line in result["lines"]] == [0, 1, 2]
    assert [line["block"] for line in result["lines"]] == [0, 0, 1]
    assert result["lines"][2]["box"] == [155, 125, 205, 180]
    assert result["lines"][2]["vertical"] is True
    assert result["text"] == "横書き\n次の行\n縦書き"
    encoded = json.dumps(result, ensure_ascii=False)
    assert "img_path" not in encoded
    assert json.dumps(raw["imginfo"]["img_path"]) not in encoded


if __name__ == "__main__":
    test_convert_ndlocr()
    print("OK")
