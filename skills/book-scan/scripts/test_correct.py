# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
# ]
# ///
import hashlib
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import correct  # noqa: E402
import cv2  # noqa: E402
import numpy as np  # noqa: E402


def make_spread() -> tuple[np.ndarray, tuple[int, int, int, int], int]:
    spread = np.zeros((800, 1200, 3), dtype=np.uint8)
    rect = (100, 150, 1100, 650)
    x0, y0, x1, y1 = rect
    spread[y0:y1, x0:x1] = 255
    gutter = (x0 + x1) // 2
    spread[y0:y1, gutter - 2 : gutter + 2] = 0
    return spread, rect, gutter


def make_single() -> tuple[np.ndarray, tuple[int, int, int, int]]:
    single = np.zeros((800, 600, 3), dtype=np.uint8)
    rect = (150, 40, 450, 740)
    x0, y0, x1, y1 = rect
    single[y0:y1, x0:x1] = 255
    return single, rect


def test_find_page_regions() -> None:
    spread, rect, gutter = make_spread()
    result = correct.find_page_regions(spread)
    assert all(abs(got - expected) <= 24 for got, expected in zip(result["paper"], rect))
    assert result["gutter"] is not None
    assert abs(result["gutter"] - gutter) <= 0.02 * (rect[2] - rect[0])
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]
    assert result["pages"][0]["box"][2] == result["gutter"]
    assert result["pages"][1]["box"][0] == result["gutter"]

    single, rect = make_single()
    result = correct.find_page_regions(single)
    assert all(abs(got - expected) <= 24 for got, expected in zip(result["paper"], rect))
    assert result["gutter"] is None
    assert result["pages"] == [{"id_suffix": "", "box": result["paper"]}]


def test_find_page_regions_with_hands_and_no_gutter_shadow() -> None:
    spread = np.zeros((800, 1200, 3), dtype=np.uint8)
    x0, y0, x1, y1 = (100, 120, 1100, 640)
    gutter = 640
    spread[y0:y1, x0:x1] = 255
    for left, right, pitch, height in ((190, 580, 22, 7), (700, 1015, 16, 9)):
        for row, y in enumerate(range(180, 590, pitch)):
            for x in range(left + row % 3 * 4, right - 12, 18):
                spread[y : y + height, x : x + 12] = 0

    spread[270:430, :155] = (140, 170, 230)
    spread[290:450, 1045:] = (140, 170, 230)
    spread[y1:735, 420:780] = (190, 190, 190)

    result = correct.find_page_regions(spread)
    assert result["gutter"] is not None
    assert abs(result["gutter"] - gutter) <= 0.03 * (x1 - x0)
    left, top, right, bottom = result["paper"]
    assert left > (0 + x0) / 2
    assert right < (1200 + x1) / 2
    assert abs(top - y0) <= 24
    assert abs(bottom - y1) <= 24


def test_find_page_regions_with_yellow_page() -> None:
    spread, (x0, y0, x1, y1), gutter = make_spread()
    spread[y0:y1, x0:gutter - 2] = (120, 230, 245)
    result = correct.find_page_regions(spread)
    assert all(abs(got - expected) <= 24 for got, expected in zip(result["paper"], (x0, y0, x1, y1)))
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]


def test_find_page_regions_with_partly_yellowed_page() -> None:
    spread, (x0, y0, _, y1), gutter = make_spread()
    spread[y0:y1, x0 : x0 + (gutter - 2 - x0) // 3] = (170, 205, 225)
    result = correct.find_page_regions(spread)
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]
    assert x0 - 24 <= result["pages"][0]["box"][0] <= x0


def test_find_page_regions_with_yellowing_at_left_edge() -> None:
    spread, (x0, y0, _, y1), gutter = make_spread()
    spread[y0:y1, x0 : x0 + (gutter - 2 - x0) // 3] = (170, 205, 225)
    result = correct.find_page_regions(spread[:, x0:])
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]
    assert abs(result["pages"][0]["box"][0]) <= 24


def test_find_page_regions_with_yellowed_spread() -> None:
    spread, rect, gutter = make_spread()
    spread[spread[:, :, 0] == 255] = (170, 205, 225)
    result = correct.find_page_regions(spread)
    assert all(abs(got - expected) <= 24 for got, expected in zip(result["paper"], rect))
    assert result["gutter"] is not None
    assert abs(result["gutter"] - gutter) <= 0.02 * (rect[2] - rect[0])
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]

    # 黄ばんだ紙が画像の左右端に触れていても、紙の上下端を検出できる。
    x0, y0, x1, y1 = rect
    result = correct.find_page_regions(spread[:, x0:x1])
    assert all(abs(got - expected) <= 24 for got, expected in zip(result["paper"], (0, y0, x1 - x0, y1)))
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]


def test_parse_pages_checks_bounds_before_expanding() -> None:
    assert correct.parse_pages("1-3") == [1, 2, 3]
    assert correct.parse_pages("5") == [5]
    with patch.object(correct, "range", create=True, side_effect=AssertionError("unexpected range")):
        for spec in ("1-999999999", "0-1", "10000-9999"):
            try:
                correct.parse_pages(spec)
            except ValueError as exc:
                assert str(exc) == "range"
            else:
                assert False, spec


def write_jpeg(path: Path, image: np.ndarray) -> None:
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok
    path.write_bytes(encoded.tobytes())


def run_correct(args: list[str], expected_code: int = 0) -> dict:
    with redirect_stdout(io.StringIO()) as stdout:
        assert correct.main(args) == expected_code
    return json.loads(stdout.getvalue())


def test_main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        books_dir = Path(tmp) / "書籍"
        book = books_dir / "sample"
        raw = book / "raw"
        raw.mkdir(parents=True)
        shot = raw / "0001.jpg"
        write_jpeg(shot, make_spread()[0])

        args = ["--book", "sample", "--books-dir", str(books_dir)]
        page_ids = ["0001L", "0001R"]
        summary = run_correct(args)
        assert summary["pages"] == page_ids
        assert summary["skipped"] == summary["failed"] == []
        pages = book / "pages"
        meta_path = pages / "pages.json"
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        shot_stat = shot.stat()
        assert metadata["0001"]["source"] == {
            "bytes": shot_stat.st_size, "sha256": hashlib.sha256(shot.read_bytes()).hexdigest(),
        }
        assert metadata["0001"]["crop_version"] == correct.CROP_VERSION == 5
        assert metadata["0001"]["complete"] is True
        assert [entry["id"] for entry in metadata["0001"]["pages"]] == page_ids
        for entry in metadata["0001"]["pages"]:
            page_id = entry["id"]
            x0, y0, x1, y1 = entry["box"]
            data = np.fromfile(pages / f"{page_id}.png", dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_COLOR)
            assert image.shape[:2] == (y1 - y0, x1 - x0)
            assert summary["sizes"][page_id] == [x1 - x0, y1 - y0]

        summary = run_correct(args)
        assert summary["pages"] == []
        assert summary["skipped"] == page_ids

        outdated = {**metadata["0001"], "crop_version": correct.CROP_VERSION - 1}
        legacy = {**metadata["0001"], "source": {"bytes": shot_stat.st_size, "mtime_ns": shot_stat.st_mtime_ns}}
        del legacy["crop_version"]
        for cached in (outdated, legacy):
            meta_path.write_text(json.dumps({"0001": cached}), encoding="utf-8")
            summary = run_correct(args)
            assert summary["pages"] == page_ids
            assert summary["skipped"] == []
            assert json.loads(meta_path.read_text(encoding="utf-8"))["0001"] == metadata["0001"]

        (pages / "0001R.png").unlink()
        summary = run_correct(args)
        assert summary["pages"] == page_ids
        assert summary["skipped"] == []

        def fail_during_write(stem: str, pages_dir: Path, pending: dict[str, bytes]) -> None:
            current = json.loads(meta_path.read_text(encoding="utf-8"))[stem]
            assert current["complete"] is False
            assert sorted(pending) == ["0001L.png", "0001R.png"]
            (pages_dir / "0001L.png").write_bytes(b"partial")
            raise OSError("interrupted write")

        with patch.object(correct, "write_crops", side_effect=fail_during_write):
            summary = run_correct([*args, "--force"], expected_code=1)
        assert summary["failed"] == ["0001"]
        assert json.loads(meta_path.read_text(encoding="utf-8"))["0001"]["complete"] is False
        summary = run_correct(args)
        assert summary["pages"] == page_ids
        assert summary["skipped"] == []
        assert (pages / "0001L.png").read_bytes() != b"partial"
        assert json.loads(meta_path.read_text(encoding="utf-8"))["0001"]["complete"] is True

        write_jpeg(shot, make_single()[0])
        os.utime(shot, ns=(shot_stat.st_atime_ns, shot_stat.st_mtime_ns + 2_000_000_000))
        summary = run_correct(args)
        assert summary["pages"] == ["0001"]
        assert sorted(path.name for path in pages.glob("*.png")) == ["0001.png"]
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        assert metadata["0001"]["gutter"] is None
        assert metadata["0001"]["pages"][0]["id"] == "0001"


def test_replaced_shot_with_same_size_and_mtime() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "sample" / "raw"
        raw.mkdir(parents=True)
        shot = raw / "0001.jpg"
        replacement = Path(tmp) / "single.jpg"
        write_jpeg(shot, make_spread()[0])
        write_jpeg(replacement, make_single()[0])
        spread, single = shot.read_bytes(), replacement.read_bytes()
        size = max(len(spread), len(single))
        # JPEG の終端マーカーの後ろを埋めて、両方のファイルサイズをそろえる。
        shot.write_bytes(spread.ljust(size, b"\0"))
        before = shot.stat()
        args = ["--book", "sample", "--books-dir", tmp]
        assert run_correct(args)["pages"] == ["0001L", "0001R"]

        shot.write_bytes(single.ljust(size, b"\0"))
        os.utime(shot, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = shot.stat()
        assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
        summary = run_correct(args)
        assert summary["pages"] == ["0001"]
        assert summary["skipped"] == summary["failed"] == []


if __name__ == "__main__":
    test_find_page_regions()
    test_find_page_regions_with_hands_and_no_gutter_shadow()
    test_find_page_regions_with_yellow_page()
    test_find_page_regions_with_partly_yellowed_page()
    test_find_page_regions_with_yellowing_at_left_edge()
    test_find_page_regions_with_yellowed_spread()
    test_parse_pages_checks_bounds_before_expanding()
    test_main()
    test_replaced_shot_with_same_size_and_mtime()
    print("OK")
