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

import cli  # noqa: E402
import correct  # noqa: E402
from test_cli import assert_summary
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


def test_find_page_regions_with_guide() -> None:
    spread, _, _ = make_spread()
    result = correct.find_page_regions(spread, 0.41)
    x0, y0, x1, y1 = result["paper"]
    gx = 492
    assert result["gutter"] == gx and result["gutter_source"] == "guide"
    assert [page["box"] for page in result["pages"]] == [[x0, y0, gx, y1], [gx, y0, x1, y1]]

    auto = correct.find_page_regions(spread)
    assert auto["gutter_source"] == "auto"
    for x in (0.05, 0.13, 0.87, 0.95):
        assert correct.find_page_regions(spread, x) == auto
    assert correct.find_page_regions(make_single()[0], 0.5)["gutter_source"] is None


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

    corrected = correct.whiten_outside_paper(spread)
    assert corrected.shape[1] == x1 - x0 - 16
    assert (corrected[340 - y0 - 8, 132 - x0 - 8] == 255).all()


def test_find_page_regions_with_yellow_page() -> None:
    spread, (x0, y0, x1, y1), gutter = make_spread()
    spread[y0:y1, x0:gutter - 2] = (120, 230, 245)
    result = correct.find_page_regions(spread)
    assert all(abs(got - expected) <= 24 for got, expected in zip(result["paper"], (x0, y0, x1, y1)))
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]


def assert_yellowing_survives_crop(spread: np.ndarray, left_box: list[int]) -> None:
    x0, y0, x1, y1 = left_box
    page = spread[y0:y1, x0:x1]
    corrected = correct.whiten_outside_paper(page)
    width = corrected.shape[1]
    assert width >= 0.9 * page.shape[1]
    band = corrected[:, width // 10 : width * 3 // 10]
    assert (np.abs(band.astype(np.int16) - (170, 205, 225)) <= 10).all(axis=2).any()


def test_find_page_regions_with_partly_yellowed_page() -> None:
    spread, (x0, y0, _, y1), gutter = make_spread()
    spread[y0:y1, x0 : x0 + (gutter - 2 - x0) // 3] = (170, 205, 225)
    result = correct.find_page_regions(spread)
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]
    assert x0 - 24 <= result["pages"][0]["box"][0] <= x0
    assert_yellowing_survives_crop(spread, result["pages"][0]["box"])


def test_find_page_regions_with_yellowing_at_left_edge() -> None:
    spread, (x0, y0, _, y1), gutter = make_spread()
    spread[y0:y1, x0 : x0 + (gutter - 2 - x0) // 3] = (170, 205, 225)
    spread = spread[:, x0:]
    result = correct.find_page_regions(spread)
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]
    assert abs(result["pages"][0]["box"][0]) <= 24
    assert_yellowing_survives_crop(spread, result["pages"][0]["box"])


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
    height, width = correct.whiten_outside_paper(spread).shape[:2]
    assert abs(width - (x1 - x0 - 16)) <= 8
    assert abs(height - (y1 - y0 - 16)) <= 8
    result = correct.find_page_regions(spread[:, x0:x1])
    assert all(abs(got - expected) <= 24 for got, expected in zip(result["paper"], (0, y0, x1 - x0, y1)))
    assert [page["id_suffix"] for page in result["pages"]] == ["L", "R"]


def make_curved_lines(count: int) -> tuple[np.ndarray, np.ndarray]:
    page = np.full((1000, 2000, 3), 255, dtype=np.uint8)
    columns = np.arange(300, 1700)
    curve = np.rint(20 * np.linspace(-1, 1, len(columns)) ** 2).astype(int)
    baselines = 100 + 65 * np.arange(count)
    for baseline in baselines:
        rows = baseline + curve + np.arange(-7, 7)[:, None]
        page[rows, columns] = 0
    return page, baselines


def test_straighten_lines() -> None:
    page, baselines = make_curved_lines(12)
    corrected, lines = correct.straighten_lines(page)
    assert lines >= 10
    assert corrected.shape == page.shape
    for baseline in baselines:
        band = slice(baseline - 30, baseline + 32)
        before = np.nonzero(page[band, :, 0] < 128)[0]
        after = np.nonzero(corrected[band, :, 0] < 128)[0]
        assert after.size > 0
        assert np.ptp(after) <= np.ptp(before) / 2, (baseline, np.ptp(before), np.ptp(after))


def test_straighten_lines_with_two_lines() -> None:
    page, _ = make_curved_lines(2)
    corrected, lines = correct.straighten_lines(page)
    assert lines == 0
    assert np.array_equal(corrected, page)


def test_straighten_lines_without_fittable_columns() -> None:
    for positions in (
        ((200, 100), (200, 122), (200, 144)),
        ((10, 100), (210, 250), (410, 420)),
    ):
        page = np.full((600, 600), 255, dtype=np.uint8)
        for x, y in positions:
            page[y:y + 14, x:x + 180] = 0
        scale = correct.LINE_DETECTION_SCALE
        small = cv2.resize(page, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        curves, _ = correct._line_curves(small)
        assert len(curves) == 3
        with np.errstate(divide="raise", invalid="raise"):
            corrected, lines = correct.straighten_lines(page)
        assert lines == 0
        assert np.array_equal(corrected, page)


def test_whiten_outside_paper() -> None:
    page = np.zeros((800, 600, 3), dtype=np.uint8)
    # 四隅を落とした紙を描き、外接矩形の四隅に背景を残す。
    paper = np.array([
        (128, 64), (471, 64), (519, 112), (519, 687),
        (471, 735), (128, 735), (80, 687), (80, 112),
    ], dtype=np.int32)
    cv2.fillConvexPoly(page, paper, (255, 255, 255))
    for figure_value in (80, 0):
        page[310:490, 220:380] = figure_value

        corrected = correct.whiten_outside_paper(page)
        height, width = corrected.shape[:2]
        assert abs(width - (440 - 16)) <= 8
        assert abs(height - (672 - 16)) <= 8
        assert (corrected[[0, 0, -1, -1], [0, -1, 0, -1]] == 255).all()
        figure = corrected[height // 2 - 90:height // 2 + 90, width // 2 - 80:width // 2 + 80]
        assert (figure == figure_value).all()

    background = np.zeros_like(page)
    assert np.array_equal(correct.whiten_outside_paper(background), background)


def test_whiten_outside_paper_keeps_shadow_and_text() -> None:
    page = np.zeros((400, 400, 3), dtype=np.uint8)
    page[40:360, 44:356] = 255
    page[40:360, 44:148] = 140
    for y in (120, 160, 200):
        page[y:y + 4, 64:112] = 0

    corrected = correct.whiten_outside_paper(page)
    assert corrected.shape[1] == 312 - 16
    assert np.array_equal(corrected[:, :96], page[48:352, 52:148])


def test_whiten_outside_paper_removes_dark_edge_pixels() -> None:
    page = np.full((1200, 900, 3), 20, dtype=np.uint8)
    paper = np.array([(116, 96), (780, 121), (755, 1107), (93, 1077)], dtype=np.int32)
    cv2.fillConvexPoly(page, paper, (235, 235, 235))
    page = cv2.GaussianBlur(page, (0, 0), sigmaX=3)
    page[270:275, 240:640] = 0

    corrected = correct.whiten_outside_paper(page)
    dark = corrected.max(axis=2) < 150
    assert np.count_nonzero(dark) == 5 * 400
    assert (corrected[dark] == 0).all()


def test_whiten_outside_paper_keeps_small_mark_at_image_edge() -> None:
    page = np.full((400, 400, 3), 255, dtype=np.uint8)
    page[:4, 80:88] = 0
    assert np.array_equal(correct.whiten_outside_paper(page), page)


def test_parse_pages_checks_bounds_before_expanding() -> None:
    assert cli.parse_pages("1-3") == [1, 2, 3]
    assert cli.parse_pages("5") == [5]
    with patch.object(correct, "range", create=True, side_effect=AssertionError("unexpected range")):
        for spec in ("1-999999999", "0-1", "10000-9999"):
            try:
                cli.parse_pages(spec)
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
    summary = json.loads(stdout.getvalue())
    assert_summary(summary, "correct", args[args.index("--book") + 1], expected_code)
    return summary


def test_write_guide_adds_and_removes_entries(tmp_path) -> None:
    path = tmp_path / "guides.json"
    correct.write_guide(tmp_path, "0001", None)
    assert not path.exists()
    correct.write_guide(tmp_path, "0001", 0.45)
    correct.write_guide(tmp_path, "0002", 0.51)
    assert correct.read_guides(tmp_path, []) == {"0001": 0.45, "0002": 0.51}
    correct.write_guide(tmp_path, "0001", None)
    assert correct.read_guides(tmp_path, []) == {"0002": 0.51}

    with patch.object(Path, "replace", side_effect=AssertionError("unchanged file")):
        correct.write_guide(tmp_path, "0002", 0.51)
        correct.write_guide(tmp_path, "0001", None)


def test_write_guide_preserves_unreadable_file(tmp_path) -> None:
    path = tmp_path / "guides.json"
    for contents in (b'{"0001": 0.51,', b'[]', b'\xff'):
        path.write_bytes(contents)
        with np.testing.assert_raises(ValueError):
            correct.write_guide(tmp_path, "0002", 0.51)
        assert path.read_bytes() == contents
        assert correct.guide_for(tmp_path, "0002") is None


def test_run_retries_guides_after_permission_error(tmp_path, monkeypatch) -> None:
    raw = tmp_path / "sample" / "raw"
    raw.mkdir(parents=True)
    write_jpeg(raw / "0001.jpg", make_spread()[0])
    guides = raw / "guides.json"
    guides.write_text('{"0001": 0.41}', encoding="utf-8")
    read_text = Path.read_text
    attempts = 0

    def blocked_read(path, *args, **kwargs):
        nonlocal attempts
        if path == guides:
            attempts += 1
            if attempts <= 2:
                raise PermissionError
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", blocked_read)
    summary = run_correct(["--book", "sample", "--books-dir", str(tmp_path)])
    metadata = json.loads((raw.parent / "pages" / "pages.json").read_text(encoding="utf-8"))
    assert attempts == 3
    assert not summary["warnings"]
    assert metadata["0001"]["guide"] == 0.41
    assert metadata["0001"]["gutter_source"] == "guide"


def test_run_with_guides(tmp_path) -> None:
    book = tmp_path / "sample"
    raw = book / "raw"
    raw.mkdir(parents=True)
    write_jpeg(raw / "0001.jpg", make_spread()[0])
    write_jpeg(raw / "0002.jpg", make_spread()[0])
    guides = raw / "guides.json"
    metadata = book / "pages" / "pages.json"
    args = ["--book", book.name, "--books-dir", str(tmp_path)]

    # 項目がない古いメタデータは、自動のままなら作り直さない。
    run_correct(args)
    entries = json.loads(metadata.read_text(encoding="utf-8"))
    entries["0002"].pop("guide")
    entries["0002"].pop("gutter_source")
    metadata.write_text(json.dumps(entries), encoding="utf-8")

    for guide in (0.41, 0.63):
        guides.write_text(json.dumps({"0001": guide, "0002": True}), encoding="utf-8")
        assert run_correct(args)["skipped"] == ["0002L", "0002R"]
        entry = json.loads(metadata.read_text(encoding="utf-8"))["0001"]
        assert (entry["guide"], entry["gutter"], entry["gutter_source"]) == (guide, round(guide * 1200), "guide")
        assert run_correct(args)["skipped"] == ["0001L", "0001R", "0002L", "0002R"]

    guides.write_text("{", encoding="utf-8")
    summary = run_correct(args)
    assert any("guides.json" in note for note in summary["warnings"])
    assert summary["skipped"] == ["0002L", "0002R"]
    entry = json.loads(metadata.read_text(encoding="utf-8"))["0001"]
    assert entry["guide"] is None and entry["gutter_source"] == "auto"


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
        assert metadata["0001"]["crop_version"] == correct.CROP_VERSION == 10
        assert metadata["0001"]["complete"] is True
        assert [entry["id"] for entry in metadata["0001"]["pages"]] == page_ids
        for entry in metadata["0001"]["pages"]:
            page_id = entry["id"]
            x0, y0, x1, y1 = entry["box"]
            data = np.fromfile(pages / f"{page_id}.png", dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_COLOR)
            height, width = image.shape[:2]
            assert 0 < width <= x1 - x0 and 0 < height <= y1 - y0
            assert entry["lines"] == 0
            assert summary["sizes"][page_id] == entry["size"] == [width, height]

        summary = run_correct(args)
        assert summary["pages"] == page_ids
        assert summary["skipped"] == page_ids
        assert summary["sizes"] == {}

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
        assert summary["failed"] == [{"page": "0001", "reason": "切り出しに失敗しました（interrupted write）"}]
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
    test_straighten_lines()
    test_straighten_lines_with_two_lines()
    test_straighten_lines_without_fittable_columns()
    test_whiten_outside_paper()
    test_whiten_outside_paper_keeps_shadow_and_text()
    test_whiten_outside_paper_removes_dark_edge_pixels()
    test_whiten_outside_paper_keeps_small_mark_at_image_edge()
    test_parse_pages_checks_bounds_before_expanding()
    test_main()
    test_replaced_shot_with_same_size_and_mtime()
    print("OK")
