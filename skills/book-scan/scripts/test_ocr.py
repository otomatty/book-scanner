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
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ocr  # noqa: E402
from test_cli import assert_summary

BLACK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
)
WHITE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
)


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
    summary = json.loads(stdout.getvalue())
    assert_summary(summary, "ocr", args[args.index("--book") + 1], expected_code)
    return summary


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
        left.write_bytes(BLACK_PNG)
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
        assert summary["pages"] == [left.stem, right.stem]
        assert [item["page"] for item in summary["failed"]] == [right.stem]
        assert "保存できませんでした" in summary["failed"][0]["reason"]
        assert any("終了コード 2" in note for note in summary["warnings"])
        assert sorted(path.suffix for path in (layout / "ndlocr").glob(f"{left.stem}.*")) == [
            ".json", ".txt", ".xml",
        ]
        assert not (layout / f"{right.stem}.json").exists()
        left_layout = layout / f"{left.stem}.json"
        old_stat = left.stat()
        old_source = json.loads(left_layout.read_text(encoding="utf-8"))["source"]
        assert old_source == {"bytes": old_stat.st_size, "sha256": hashlib.sha256(BLACK_PNG).hexdigest()}

        right.unlink()
        with patch.object(ocr.subprocess, "run", side_effect=AssertionError("unexpected OCR")):
            summary = run_ocr(args)
            assert summary["pages"] == summary["skipped"] == [left.stem]
            os.utime(left, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 2_000_000_000))
            assert run_ocr(args)["skipped"] == [left.stem]

        left.write_bytes(WHITE_PNG)
        os.utime(left, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        new_stat = left.stat()
        assert (new_stat.st_size, new_stat.st_mtime_ns) == (old_stat.st_size, old_stat.st_mtime_ns)

        def succeed(command: list[str], **kwargs) -> CompletedProcess:
            source = Path(command[command.index("--sourcedir") + 1])
            assert (source / left.name).read_bytes() == WHITE_PNG
            write_result(Path(command[command.index("--output") + 1]), left.stem)
            return CompletedProcess(command, 0)

        with patch.object(ocr.subprocess, "run", side_effect=succeed):
            summary = run_ocr(args)
        assert summary["pages"] == [left.stem]
        assert summary["skipped"] == summary["failed"] == []
        new_source = json.loads(left_layout.read_text(encoding="utf-8"))["source"]
        assert new_source == {"bytes": old_source["bytes"], "sha256": hashlib.sha256(WHITE_PNG).hexdigest()}


def test_rebuild_rejects_layout_so_ocr_reprocesses_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        page = book / "pages" / "0001.png"
        page.parent.mkdir(parents=True)
        page.write_bytes(b"image")
        source = ocr.source_fingerprint(page)
        layout = book / "layout" / "0001.json"
        layout.parent.mkdir()
        args = ["--book", book.name, "--books-dir", tmp]
        valid_line = {"id": "l0", "text": "text", "box": [0, 0, 10, 10], "confidence": 1}
        invalid_layouts = [
            {"source": source},
            {"source": {**source, "bytes": float(source["bytes"])}, "lines": []},
            {"source": source, "lines": [{**valid_line, "confidence": True}]},
            {"source": source, "lines": [{**valid_line, "box": [False, 0, 10, 10]}]},
        ]

        def succeed(command: list[str], **kwargs) -> CompletedProcess:
            write_result(Path(command[command.index("--output") + 1]), page.stem)
            return CompletedProcess(command, 0)

        with patch.object(ocr.subprocess, "run", side_effect=succeed):
            for invalid in invalid_layouts:
                layout.write_text(json.dumps(invalid), encoding="utf-8")
                summary = run_ocr(args)
                assert summary["pages"] == [page.stem], invalid
                assert summary["skipped"] == summary["failed"] == []
                assert ocr.layout_matches(layout, source)


def test_copy_with_different_content_fails_only_that_page() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        pages = book / "pages"
        pages.mkdir(parents=True)
        changed = pages / "0001.png"
        unchanged = pages / "0002.png"
        for page in (changed, unchanged):
            page.write_bytes(b"image A")
        copyfile = ocr.shutil.copyfile

        def copy_changed(source: Path, destination: Path) -> Path:
            result = copyfile(source, destination)
            if source == changed:
                destination.write_bytes(b"image B")
            return result

        def succeed(command: list[str], **kwargs) -> CompletedProcess:
            source = Path(command[command.index("--sourcedir") + 1])
            assert sorted(path.name for path in source.iterdir()) == [unchanged.name]
            write_result(Path(command[command.index("--output") + 1]), unchanged.stem)
            return CompletedProcess(command, 0)

        with (
            patch.object(ocr.shutil, "copyfile", side_effect=copy_changed),
            patch.object(ocr.subprocess, "run", side_effect=succeed),
        ):
            summary = run_ocr(["--book", book.name, "--books-dir", tmp], expected_code=1)
        assert summary["pages"] == sorted([unchanged.stem, changed.stem])
        assert [item["page"] for item in summary["failed"]] == [changed.stem]
        assert summary["skipped"] == []
        assert any(changed.name in note and "内容が一致しません" in note for note in summary["warnings"])
        assert not (book / "layout" / f"{changed.stem}.json").exists()


def test_source_changes_during_skip_check() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        page = book / "pages" / "0001.png"
        page.parent.mkdir(parents=True)
        page.write_bytes(b"old image")
        source = ocr.source_fingerprint(page)
        layout = book / "layout" / "0001.json"
        layout.parent.mkdir()
        layout.write_text(json.dumps({"source": source, "lines": []}), encoding="utf-8")
        layout_matches = ocr.layout_matches
        new_image = b"a new image"

        def replace_during_match(path: Path, fingerprint: dict) -> bool:
            matches = layout_matches(path, fingerprint)
            assert matches
            page.write_bytes(new_image)
            return matches

        def succeed(command: list[str], **kwargs) -> CompletedProcess:
            source_dir = Path(command[command.index("--sourcedir") + 1])
            assert (source_dir / page.name).read_bytes() == new_image
            write_result(Path(command[command.index("--output") + 1]), page.stem)
            return CompletedProcess(command, 0)

        with (
            patch.object(ocr, "layout_matches", side_effect=replace_during_match),
            patch.object(ocr.subprocess, "run", side_effect=succeed),
        ):
            summary = run_ocr(["--book", book.name, "--books-dir", tmp])
        assert summary["pages"] == [page.stem]
        assert summary["skipped"] == summary["failed"] == []
        assert layout_matches(layout, ocr.source_fingerprint(page))


def test_content_changes_during_skip_check_with_same_stat() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "sample"
        page = book / "pages" / "0001.png"
        page.parent.mkdir(parents=True)
        page.write_bytes(BLACK_PNG)
        old_stat = page.stat()
        fingerprint = ocr.source_fingerprint
        old_source = fingerprint(page)
        layout = book / "layout" / "0001.json"
        layout.parent.mkdir()
        layout.write_text(json.dumps({"source": old_source, "lines": []}), encoding="utf-8")

        def replace_after_first_hash(path: Path) -> dict[str, int | str]:
            source = fingerprint(path)
            if path == page and source == old_source:
                page.write_bytes(WHITE_PNG)
                os.utime(page, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
                assert ocr.source_stat(page) == (old_stat.st_size, old_stat.st_mtime_ns)
            return source

        def succeed(command: list[str], **kwargs) -> CompletedProcess:
            source_dir = Path(command[command.index("--sourcedir") + 1])
            assert (source_dir / page.name).read_bytes() == WHITE_PNG
            write_result(Path(command[command.index("--output") + 1]), page.stem)
            return CompletedProcess(command, 0)

        with (
            patch.object(ocr, "source_fingerprint", side_effect=replace_after_first_hash),
            patch.object(ocr.subprocess, "run", side_effect=succeed),
        ):
            summary = run_ocr(["--book", book.name, "--books-dir", tmp])
        assert summary["pages"] == [page.stem]
        assert summary["skipped"] == summary["failed"] == []
        assert ocr.layout_matches(layout, fingerprint(page))


def test_pages_selects_only_matching_shots() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        pages = book / "pages"
        pages.mkdir(parents=True)
        selected = ["0001L", "0001R", "0003", "0004L", "0005R"]
        for page_id in [*selected, "0002L", "0006"]:
            (pages / f"{page_id}.png").write_bytes(BLACK_PNG)

        def fake_ocr(command: list[str], **kwargs) -> CompletedProcess:
            source = Path(command[command.index("--sourcedir") + 1])
            output = Path(command[command.index("--output") + 1])
            assert sorted(image.stem for image in source.glob("*.png")) == selected
            for page_id in selected:
                write_result(output, page_id)
            return CompletedProcess(command, 0, b"OCR stdout\n", b"OCR stderr\n")

        args = ["--book", book.name, "--books-dir", directory, "--pages", "1,3-5"]
        with patch.object(ocr.subprocess, "run", side_effect=fake_ocr) as recognize, redirect_stderr(io.StringIO()) as stderr:
            summary = run_ocr(args)
            assert summary["pages"] == sorted(summary["stats"]) == selected
            assert summary["skipped"] == []
            again = run_ocr(args)
            assert again["pages"] == again["skipped"] == selected
            assert recognize.call_count == 1
        assert stderr.getvalue() == ""
        assert sorted(result.stem for result in (book / "layout").glob("*.json")) == selected


if __name__ == "__main__":
    test_pages_selects_only_matching_shots()
    test_convert_ndlocr()
    test_partial_ocr_and_source_changes()
    test_rebuild_rejects_layout_so_ocr_reprocesses_it()
    test_copy_with_different_content_fails_only_that_page()
    test_source_changes_during_skip_check()
    test_content_changes_during_skip_check_with_same_stat()
    print("OK")
