# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import base64
import hashlib
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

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


def run_ocr(args: list[str], expected_code: int = 0) -> dict:
    with redirect_stdout(io.StringIO()) as stdout:
        assert ocr.main(args) == expected_code
    return json.loads(stdout.getvalue())


def write_result(output: Path, page_id: str) -> None:
    raw = {"contents": [], "imginfo": {"img_width": 100, "img_height": 200}}
    (output / f"{page_id}.json").write_text(json.dumps(raw), encoding="utf-8")
    (output / f"{page_id}.txt").write_text("", encoding="utf-8")
    (output / f"{page_id}.xml").write_text("<OCR/>", encoding="utf-8")


def test_partial_ocr_and_source_changes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        pages = book / "pages"
        pages.mkdir(parents=True)
        left = pages / "0001L.png"
        right = pages / "0001R.png"
        black_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
        )
        white_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
        )
        left.write_bytes(black_png)
        right.write_bytes(b"image B")
        layout = book / "layout"
        args = ["--book", book.name, "--books-dir", tmp]

        def fail_after_first(command: list[str], **kwargs) -> CompletedProcess:
            source = Path(command[command.index("--sourcedir") + 1])
            assert sorted(path.name for path in source.iterdir()) == [left.name, right.name]
            write_result(Path(command[command.index("--output") + 1]), left.stem)
            return CompletedProcess(command, 2)

        with patch.object(ocr.subprocess, "run", side_effect=fail_after_first):
            summary = run_ocr(args, expected_code=1)
        assert summary["pages"] == [left.stem]
        assert summary["failed"] == [right.stem]
        assert any("終了コード 2" in note for note in summary["notes"])
        assert sorted(path.suffix for path in (layout / "ndlocr").glob(f"{left.stem}.*")) == [
            ".json", ".txt", ".xml",
        ]
        assert not (layout / f"{right.stem}.json").exists()
        left_layout = layout / f"{left.stem}.json"
        old_stat = left.stat()
        old_source = json.loads(left_layout.read_text(encoding="utf-8"))["source"]
        assert old_source == {"bytes": old_stat.st_size, "sha256": hashlib.sha256(black_png).hexdigest()}

        right.unlink()
        with patch.object(ocr.subprocess, "run", side_effect=AssertionError("unexpected OCR")):
            summary = run_ocr(args)
            assert summary["skipped"] == [left.stem]
            os.utime(left, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 2_000_000_000))
            assert run_ocr(args)["skipped"] == [left.stem]

        left.write_bytes(white_png)
        os.utime(left, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        new_stat = left.stat()
        assert (new_stat.st_size, new_stat.st_mtime_ns) == (old_stat.st_size, old_stat.st_mtime_ns)

        def succeed(command: list[str], **kwargs) -> CompletedProcess:
            source = Path(command[command.index("--sourcedir") + 1])
            assert (source / left.name).read_bytes() == white_png
            write_result(Path(command[command.index("--output") + 1]), left.stem)
            return CompletedProcess(command, 0)

        with patch.object(ocr.subprocess, "run", side_effect=succeed):
            summary = run_ocr(args)
        assert summary["pages"] == [left.stem]
        assert summary["skipped"] == summary["failed"] == []
        new_source = json.loads(left_layout.read_text(encoding="utf-8"))["source"]
        assert new_source == {"bytes": old_source["bytes"], "sha256": hashlib.sha256(white_png).hexdigest()}


if __name__ == "__main__":
    test_convert_ndlocr()
    test_partial_ocr_and_source_changes()
    print("OK")
