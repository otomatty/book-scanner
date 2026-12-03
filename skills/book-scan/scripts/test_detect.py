# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
# ]
# ///
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import detect  # noqa: E402
import numpy as np  # noqa: E402


def page(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    frame = np.zeros((460, 614, 3), dtype=np.uint8)
    frame[50:410, 75:539] = 240
    for _ in range(300):
        x, y = int(rng.integers(90, 510)), int(rng.integers(65, 385))
        w, h = int(rng.integers(3, 15)), int(rng.integers(3, 12))
        frame[y:y + h, x:x + w] = 0
    for y in range(100, 390, 36):
        for x in range(110, 480, 56):
            label = str(rng.integers(1000))
            cv2.putText(frame, label, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1)
    return frame


def hold(
    detector: detect.Detector, frame: np.ndarray, start: float, frames: int = 8
) -> list[detect.Decision]:
    return [detector.update(start + i * 0.125, frame) for i in range(frames)]


def test_first_capture() -> None:
    detector = detect.Detector(detect.Config())
    frame = page()
    decisions = hold(detector, frame, 0, frames=16)
    assert [i for i, decision in enumerate(decisions) if decision.capture] == [5]
    assert all(decision.state == "settling" for decision in decisions[:5])
    assert all(decision.state == "captured" for decision in decisions[5:])
    assert all(decision.features["page_match"] == -1 for decision in decisions)
    assert decisions[-1].features["sharpness"] > 0
    assert detect.downscale(frame, 2).shape == (230, 307, 3)


def test_blur_score() -> None:
    image = np.full((900, 1200, 3), 255, dtype=np.uint8)
    for y in range(180, 720, 24):
        for x in range(240, 960, 32):
            image[y:y + 4, x:x + 16] = 0

    blurred = cv2.GaussianBlur(image, (0, 0), 3)
    blur_max = detect.Config().blur_max
    assert 0.0 <= detect.blur_score(image) < blur_max
    assert blur_max < detect.blur_score(blurred) <= 1.0
    assert 0.0 <= detect.blur_score(np.full_like(image, 255)) <= 1.0


def test_small_book() -> None:
    # 黒い合成背景では平均輝度が低いため、暗さのしきい値だけ下げる。
    config = detect.Config(dark_max=20)
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    frame[40:80, 56:104] = 240
    for y in (48, 56, 64, 72):
        frame[y:y + 2, 62:98] = 0

    decisions = hold(detect.Detector(config), frame, 0)
    assert [i for i, d in enumerate(decisions) if d.capture] == [5]
    features = decisions[5].features
    assert features["paper_frac"] < features["book_area"] == 0.1
    assert features["book_fill"] >= config.book_fill_min
    assert features["book_sides"] == 0


def test_bright_floor() -> None:
    config = detect.Config()
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    wave = 80 + 22 * np.sin(np.linspace(0, 4 * np.pi, frame.shape[1]))
    frame[np.arange(frame.shape[0])[:, None] >= wave] = 240

    decisions = hold(detect.Detector(config), frame, 0)
    assert all(d.state == "no_book" and not d.capture and not d.warnings for d in decisions)
    features = decisions[0].features
    assert features["book_area"] >= config.book_area_min
    assert features["book_fill"] < config.book_fill_min
    assert features["book_sides"] == 3


def test_book_at_frame_edge() -> None:
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    frame[60:, :60] = 240

    decisions = hold(detect.Detector(detect.Config()), frame, 0)
    assert all(d.state == "no_book" and not d.capture and d.warnings == ["edge"] for d in decisions)
    assert decisions[0].features["book_sides"] == 2


def test_measure_book() -> None:
    paper = np.zeros((37, 50), dtype=np.uint8)
    assert detect.measure_book(paper, 1) == (0.0, 0.0, 0)
    paper[12:36, 1] = 255
    assert detect.measure_book(paper, 1) == (24 / paper.size, 0.0, 2)

    paper[12:36, 1:31] = 255
    paper[20:28, 10:20] = 0
    paper[3:8, 38:43] = 255
    area, fill, sides = detect.measure_book(paper, 1)
    expected_area = 24 * 30
    assert area == expected_area / paper.size
    assert np.isclose(fill, expected_area / (23 * 29))
    assert sides == 2


def test_book_beside_bright_floor_band() -> None:
    config = detect.Config(dark_max=20)
    frame = np.zeros((300, 400, 3), dtype=np.uint8)
    frame[30:210, 140:260] = 240
    frame[230:, :] = 240
    paper = frame[:, :, 0]
    area, fill, sides = detect.measure_book(paper, config.book_close_px)
    assert sides == 3
    area, fill, sides = detect.measure_book(
        paper,
        config.book_close_px,
        area_min=config.book_area_min,
        fill_min=config.book_fill_min,
        sides_max=config.book_sides_max,
    )
    assert np.isclose(area, 120 * 180 / (300 * 400))
    assert fill >= 0.9
    assert sides == 0

    decisions = hold(detect.Detector(config), frame, 0)
    assert any(d.capture for d in decisions)

    floor_only = np.zeros_like(frame)
    floor_only[230:, :] = 240
    decisions = hold(detect.Detector(config), floor_only, 0)
    assert all(d.state == "no_book" and not d.capture and d.warnings == ["edge"] for d in decisions)


def test_book_with_dark_figure() -> None:
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    frame[22:98, 42:118] = 255
    frame[41:79, 61:99] = 0

    config = detect.Config()
    book_area, book_fill, book_sides = detect.measure_book(frame[:, :, 0], config.book_close_px)
    assert book_area == 76 ** 2 / (120 * 160)
    assert book_fill >= 0.9
    assert book_sides == 0
    decisions = hold(detect.Detector(config), frame, 0)
    assert [i for i, decision in enumerate(decisions) if decision.capture] == [5]


def test_dark_and_no_book() -> None:
    detector = detect.Detector(detect.Config())
    dark = np.zeros_like(page())
    no_book = np.full_like(dark, 60)
    decisions = hold(detector, dark, 0)
    assert all(d.state == "dark" and not d.capture and d.warnings == ["dark"] for d in decisions)
    decisions = hold(detector, no_book, 1)
    assert all(d.state == "no_book" and not d.capture for d in decisions)

    frame = page()
    assert not any(d.capture for d in hold(detector, frame, 2, frames=5))
    assert detector.update(3, dark).state == "dark"
    assert not any(d.capture for d in hold(detector, frame, 4, frames=6))
    assert detector.update(4.75, frame).capture


def test_hand() -> None:
    detector = detect.Detector(detect.Config())
    center, edge = page(), page()
    skin = (85, 130, 200)
    center[165:295, 240:375] = skin
    edge[165:295, 75:115] = skin
    decisions = hold(detector, center, 0)
    assert all(d.state == "hand" and not d.capture and d.warnings == ["hand"] for d in decisions)
    decisions = hold(detector, edge, 1)
    assert decisions[0].state == "moving"
    assert sum(d.capture for d in decisions) == 1
    assert decisions[-1].features["hand_frac"] == 0


def test_page_after_dark_or_no_book() -> None:
    first, second = page(), page(1)
    for blank, state in ((np.zeros_like(first), "dark"), (np.full_like(first, 60), "no_book")):
        for returned, expected in ((first, "same_page"), (second, "captured")):
            detector = detect.Detector(detect.Config(motion_max=1.0))
            assert sum(d.capture for d in hold(detector, first, 0)) == 1
            assert detector.update(1, blank).state == state
            decisions = hold(detector, returned, 2)
            assert decisions[0].features["motion"] < detector.config.motion_max
            assert decisions[0].state == "settling"
            assert decisions[-1].state == expected
            assert sum(d.capture for d in decisions) == (expected == "captured")


def test_page_change_and_undo() -> None:
    detector = detect.Detector(detect.Config())
    first, second = page(), page(1)
    in_motion = np.roll(first, 45, axis=1)
    shifted = np.roll(first, 5, axis=1)
    assert sum(d.capture for d in hold(detector, first, 0)) == 1
    assert detector.update(1, in_motion).state == "moving"
    decisions = hold(detector, shifted, 1.125)
    assert not any(d.capture for d in decisions)
    assert decisions[-2].state == "same_page"
    assert decisions[-2].features["page_match"] >= detector.config.same_page_min_inliers
    assert decisions[-1].state == "same_page"
    assert decisions[-1].features["page_match"] == -1

    decisions = hold(detector, second, 2.125)
    assert decisions[0].state == "moving"
    captured, = [d for d in decisions if d.capture]
    assert 0 <= captured.features["page_match"] < detector.config.same_page_min_inliers

    detector.undo_last()
    decisions = hold(detector, first, 3.125)
    assert decisions[0].state == "moving"
    assert decisions[-2].features["page_match"] >= detector.config.same_page_min_inliers
    assert decisions[-1].state == "same_page"
    assert not any(d.capture for d in decisions)
    decisions = hold(detector, second, 4.125)
    assert sum(d.capture for d in decisions) == 1

    detector.undo_last()
    detector.undo_last()
    decisions = hold(detector, first, 5.125)
    assert all(d.features["page_match"] == -1 for d in decisions)
    assert sum(d.capture for d in decisions) == 1


def test_dedupe_window() -> None:
    first, second = page(), page(1)
    for config, expected in (
        (detect.Config(), "same_page"),
        (detect.Config(dedupe_window=1), "captured"),
    ):
        detector = detect.Detector(config)
        assert sum(d.capture for d in hold(detector, first, 0)) == 1

        decisions = hold(detector, second, 1.25)
        assert decisions[0].state == "moving"
        assert sum(d.capture for d in decisions) == 1

        decisions = hold(detector, first, 2.5)
        assert decisions[0].state == "moving"
        assert decisions[-1].state == expected
        assert sum(d.capture for d in decisions) == (expected == "captured")
        match, = [d.features["page_match"] for d in decisions if d.features["page_match"] != -1]
        assert (match >= config.same_page_min_inliers) == (expected == "same_page")


def test_exposure_change() -> None:
    detector = detect.Detector(detect.Config())
    frame = page()
    detector.update(0, frame)
    decision = detector.update(0.125, frame + 10)
    assert decision.features["brightness"] > 40
    assert decision.state == "settling"
    assert decision.features["motion"] == 0


def test_min_interval() -> None:
    detector = detect.Detector(detect.Config(still_s=0.25, min_interval_s=1.0))
    first, second = page(), page(1)
    assert hold(detector, first, 0, frames=3)[-1].capture
    decisions = hold(detector, second, 0.375, frames=7)
    assert decisions[0].state == "moving"
    assert decisions[-1].state == "settling"
    assert not any(d.capture for d in decisions)
    matches = [d.features["page_match"] for d in decisions if d.features["page_match"] != -1]
    match, = matches
    assert 0 <= match < detector.config.same_page_min_inliers
    captured = detector.update(1.25, second)
    assert captured.capture
    assert captured.features["page_match"] == -1


def test_load_config() -> None:
    assert detect.load_config() == detect.Config()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.json"
        assert detect.load_config(path) == detect.Config()
        path.write_text(json.dumps({
            "dark_max": 30, "still_s": 1, "same_page_max": 0.35,
            "paper_frac_min": 0.25,
            "same_page_min_inliers": 95, "orb_features": 900, "dedupe_window": 1,
        }), encoding="utf-8")
        config = detect.load_config(path)
        assert not hasattr(config, "paper_frac_min")
        assert config == detect.Config(
            dark_max=30, still_s=1.0, same_page_min_inliers=95, orb_features=900, dedupe_window=1
        )
        for invalid in ('{"dark_max": 40.0}', '{"dark_max": true}', '{"still_s": "0.6"}'):
            path.write_text(invalid, encoding="utf-8")
            try:
                detect.load_config(path)
            except ValueError:
                pass
            else:
                assert False, invalid


def test_replay() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp) / "録画"
        rec.mkdir()
        ok, jpeg = cv2.imencode(".jpg", page())
        assert ok
        rows = []
        for i in range(1, 9):
            filename = f"{i:06d}.jpg"
            (rec / filename).write_bytes(jpeg.tobytes())
            rows.append({
                "i": i, "t": (i - 1) * 0.125, "file": filename,
                "state": "settling", "capture": i == 7, "warnings": [], "features": {},
            })
        (rec / "frames.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in reversed(rows)), encoding="utf-8"
        )
        summary = detect.replay(rec)
        assert summary["frames"] == 8
        assert summary["retakes"] == 0
        assert summary["captures"] == [{"i": 6, "t": 0.625}]
        assert summary["recorded_captures"] == [7]
        assert summary["only_replay"] == [6]
        assert summary["only_recorded"] == [7]
        assert summary["states"] == {"settling": 5, "captured": 3}
        assert summary["features"]["page_match"] is None
        for name in ("paper_frac", "book_area", "book_fill", "book_sides"):
            stats = summary["features"][name]
            assert stats["min"] == stats["median"] == stats["max"]

        (rec / "config.json").write_text('{"still_s": 0.75}', encoding="utf-8")
        summary = detect.replay(rec)
        assert summary["captures"] == [{"i": 7, "t": 0.75}]
        assert summary["only_replay"] == summary["only_recorded"] == []
        config_path = rec / "override.json"
        config_path.write_text('{"still_s": 1.0}', encoding="utf-8")
        assert detect.replay(rec, config_path)["captures"] == []

        ok, shifted = cv2.imencode(".jpg", np.roll(page(), 5, axis=1))
        assert ok
        (rec / "shifted.jpg").write_bytes(shifted.tobytes())
        rows.extend(
            {"i": i, "t": (i - 1) * 0.125, "file": "shifted.jpg", "capture": False}
            for i in range(9, 19)
        )
        with (rec / "frames.jsonl").open("w", encoding="utf-8") as log:
            for row in rows:
                log.write(json.dumps(row) + "\n")
        summary = detect.replay(rec)
        assert summary["captures"] == [{"i": 7, "t": 0.75}]
        assert summary["states"]["same_page"] > 1
        matches = summary["features"]["page_match"]
        assert matches["min"] == matches["median"] == matches["max"]
        assert matches["min"] >= detect.Config().same_page_min_inliers


def test_replay_missing_config() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp)
        (rec / "frames.jsonl").write_text("", encoding="utf-8")
        missing = rec / "missing.json"
        try:
            detect.replay(rec, missing)
        except FileNotFoundError as exc:
            assert exc.args == (missing,)
        else:
            assert False, "missing config accepted"

        with redirect_stdout(io.StringIO()) as stdout:
            assert detect.main(["replay", "--rec", str(rec), "--config", str(missing)]) == 1
        assert json.loads(stdout.getvalue()) == {"error": "設定または録画ファイルを読み込めませんでした"}


def test_replay_retake() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp)
        (rec / "config.json").write_text('{"still_s": 0.25}', encoding="utf-8")
        ok, jpeg = cv2.imencode(".jpg", page())
        assert ok
        with (rec / "frames.jsonl").open("w", encoding="utf-8") as log:
            for index in range(1, 9):
                t = (index - 1) * 0.125
                if index == 5:
                    log.write(json.dumps({"event": "retake", "before_i": index, "t": t}) + "\n")
                filename = f"{index:06d}.jpg"
                (rec / filename).write_bytes(jpeg.tobytes())
                log.write(json.dumps({
                    "i": index, "t": t, "file": filename, "capture": index in (3, 7),
                }) + "\n")
        summary = detect.replay(rec)
        assert summary["frames"] == 8
        assert summary["retakes"] == 1
        assert summary["captures"] == [{"i": 3, "t": 0.25}, {"i": 7, "t": 0.75}]
        assert summary["recorded_captures"] == [3, 7]
        assert summary["only_replay"] == summary["only_recorded"] == []


if __name__ == "__main__":
    test_first_capture()
    test_blur_score()
    test_small_book()
    test_bright_floor()
    test_book_at_frame_edge()
    test_measure_book()
    test_book_beside_bright_floor_band()
    test_book_with_dark_figure()
    test_dark_and_no_book()
    test_hand()
    test_page_after_dark_or_no_book()
    test_page_change_and_undo()
    test_dedupe_window()
    test_exposure_change()
    test_min_interval()
    test_load_config()
    test_replay()
    test_replay_missing_config()
    test_replay_retake()
    print("OK")
