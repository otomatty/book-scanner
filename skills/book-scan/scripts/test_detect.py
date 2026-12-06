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
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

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
        (detect.Config(dedupe_window=1), "same_page"),
        (detect.Config(dedupe_window=1, ledger_candidates=0), "captured"),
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


def test_batch_matches_only_recent_window() -> None:
    # batch 相当（ledger_candidates=0）では直近 dedupe_window（3）枚より古いページは照合せず撮る。
    frames = [page(seed) for seed in range(1, 5)]
    detector = detect.Detector(detect.Config(ledger_candidates=0), improve=False)
    for i, frame in enumerate(frames, 1):
        captured, = [d for d in hold(detector, frame, i * 1.25) if d.capture]
        detector.bind_last(f"{i:04d}")
    returned = hold(detector, frames[0], 6.25)
    assert not any(d.state == "same_page" for d in returned)
    assert returned[-1].state == "captured" and sum(d.capture for d in returned) == 1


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
    assert detect.Config() == detect.Config(
        improve_interval_s=10.0, improve_retry_s=2.0, improve_max=30, improve_margin=0.01,
        improve_hand_ok=0.001, quality_hand_weight=10.0, quality_shape_weight=0.5,
        ledger_candidates=6, ledger_span_pages=20, keep_replaced=True,
        attention_s=3.0, attention_lost_s=10.0, initial_feature_wait_s=3.0,
    )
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
        for flag in (True, False):
            path.write_text(json.dumps({"keep_replaced": flag}), encoding="utf-8")
            assert detect.load_config(path).keep_replaced is flag
        path.write_text(json.dumps({"initial_feature_wait_s": 1.5}), encoding="utf-8")
        assert detect.load_config(path).initial_feature_wait_s == 1.5
        try:
            detect.Detector(detect.Config(initial_feature_wait_s=-1.0))
        except ValueError:
            pass
        else:
            assert False, "initial_feature_wait_s negative"
        for invalid in (
            '{"dark_max": 40.0}', '{"dark_max": true}', '{"still_s": "0.6"}',
            '{"improve_retry_s": true}', '{"keep_replaced": 1}', '{"keep_replaced": "true"}',
        ):
            path.write_text(invalid, encoding="utf-8")
            try:
                detect.load_config(path)
            except ValueError:
                pass
            else:
                assert False, invalid


def test_frame_features_and_describe_page() -> None:
    frame = page()
    config = detect.Config()
    features, gray, paper = detect.frame_features(frame, config)
    decision = detect.Detector(config).update(0, frame)
    assert features == {name: decision.features[name] for name in features}
    assert np.array_equal(gray, cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    assert paper.shape == gray.shape
    assert 0 < cv2.countNonZero(paper) < gray.size
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [executor.submit(detect.describe_page, frame, config) for _ in range(2)]
        first, second = (result.result() for result in results)
    assert len(first.points) > config.same_page_min_inliers
    assert first.descriptors is not None
    assert np.array_equal(first.points, second.points)
    assert np.array_equal(first.descriptors, second.descriptors)


def test_shot_quality() -> None:
    frame = page()
    blurred = cv2.GaussianBlur(frame, (0, 0), 3)
    skin = frame.copy()
    skin[170:210, 210:265] = (80, 120, 200)
    blur = detect.blur_score(frame)
    blurred_score = detect.blur_score(blurred)
    assert blurred_score > blur
    config = detect.Config(blur_max=(blur + blurred_score) / 2)
    clean_quality = detect.shot_quality(blur, detect.frame_features(frame, config)[0], config)
    blur_quality = detect.shot_quality(blurred_score, detect.frame_features(blurred, config)[0], config)
    skin_quality = detect.shot_quality(blur, detect.frame_features(skin, config)[0], config)
    assert clean_quality["good"]
    assert not blur_quality["good"] and not skin_quality["good"]
    assert skin_quality["hand_frac"] > config.improve_hand_ok
    assert detect.better(clean_quality, blur_quality, config)
    assert detect.better(clean_quality, skin_quality, config)
    assert not detect.better({"score": 0.49}, {"score": 0.5}, config)


def test_improve_candidates() -> None:
    config = detect.Config(improve_interval_s=2.0, improve_retry_s=0.5, improve_max=4)
    detector = detect.Detector(config)
    frame = page()
    captured = hold(detector, frame, 0, frames=6)[-1]
    assert captured.capture and captured.candidate is None
    detector.bind_last("0001")
    decisions = hold(detector, frame, 0.75, frames=32)
    assert all(d.state == "captured" and d.match == "0001" and not d.capture for d in decisions)
    assert [i for i, d in enumerate(decisions) if d.candidate == "0001"] == [15, 31]
    assert all(d.features["match_checked"] == -1 for d in decisions)

    detector.set_needs_better("0001", True)
    decisions = hold(detector, frame, 4.75, frames=4)
    assert [d.candidate for d in decisions] == [None, None, None, "0001"]
    assert detector.update(5.25, np.roll(frame, 45, axis=1)).state == "moving"
    decisions = hold(detector, frame, 5.375, frames=16)
    same = [(i, d) for i, d in enumerate(decisions) if d.state == "same_page"]
    assert same and all(d.match == "0001" for _, d in same)
    assert [(i, d.candidate) for i, d in same if d.candidate is not None] == [(6, "0001")]
    assert [d.features["match_checked"] for _, d in same] == [1] + [-1] * (len(same) - 1)
    assert not any(d.candidate for d in hold(detector, frame, 8, frames=16))


def test_improve_disabled() -> None:
    config = detect.Config(improve_interval_s=2.0, improve_retry_s=0.5, improve_max=4)
    detector = detect.Detector(config, improve=False)
    frame = page()
    assert hold(detector, frame, 0, frames=6)[-1].capture
    detector.bind_last("0001")
    detector.set_needs_better("0001", True)
    decisions = hold(detector, frame, 0.75, frames=48)
    assert all(d.candidate is None for d in decisions)


def test_older_page_matches() -> None:
    frames = [page(seed) for seed in range(1, 6)]
    for extra in (6, 0):
        detector = detect.Detector(detect.Config(ledger_candidates=extra))
        for i, frame in enumerate(frames, 1):
            captured, = [d for d in hold(detector, frame, i * 1.25) if d.capture]
            assert captured.candidate is None
            detector.bind_last(f"{i:04d}")
        returned = hold(detector, frames[0], 7.5)
        checked, = [d for d in returned if d.features["match_checked"] != -1]
        if extra:
            assert checked.features["match_checked"] == 5
            assert returned[-1].state == "same_page" and returned[-1].match == "0001"
        else:
            assert checked.features["match_checked"] == 3
            assert checked.capture and checked.match is None


def test_known_page_matches() -> None:
    config = detect.Config(ledger_candidates=3, improve_interval_s=1)
    detector = detect.Detector(config)
    assert any(d.capture for d in hold(detector, page(1), 0))
    detector.bind_last("0001")
    frame = page(9)
    detector.add_known("0001", detect.describe_page(page(1), config))
    detector.add_known("0009", detect.describe_page(frame, config))
    detector.add_known("0010", detect.describe_page(page(10), config))
    detector.add_known("0011", detect.describe_page(page(11), config))
    detector.set_candidates(["欠番", "0001", "0010", "0010", "0009", "0011"])
    first = hold(detector, frame, 1.25)
    checked, = [d for d in first if d.features["match_checked"] != -1]
    assert checked.features["match_checked"] == 3
    assert first[-1].state == "same_page" and first[-1].match == "0009"
    assert all(d.candidate is None for d in first)
    assert detector.update(3, frame).candidate == "0009"

    detector = detect.Detector(config)
    detector.add_known("0009", detect.describe_page(frame, config))
    detector.set_candidates(["0009"])
    detector.rebind("0009", "0012")
    first = hold(detector, frame, 0)
    assert not any(d.capture for d in first)
    assert first[-1].state == "same_page" and first[-1].match == "0009"


def test_rebind_and_undo_candidates() -> None:
    config = detect.Config(improve_interval_s=10, improve_retry_s=1.5, improve_max=2)
    detector = detect.Detector(config)
    frame = page()
    assert hold(detector, frame, 0, frames=6)[-1].capture
    detector.bind_last("0001")
    detector.set_needs_better("0001", True)
    assert detector.update(2.125, frame).candidate == "0001"
    detector.update(2.25, np.roll(frame, 45, axis=1))
    assert hold(detector, frame, 2.375)[-1].match == "0001"
    detector.rebind("0001", "0012")
    decision = detector.update(3.5, frame)
    assert decision.match == "0012" and decision.candidate is None
    assert decision.features["match_checked"] == -1
    assert detector.update(3.625, frame).candidate == "0012"
    assert detector.update(5.125, frame).candidate is None

    detector.undo_last()
    assert hold(detector, frame, 6, frames=6)[-1].capture
    detector.bind_last("0012")
    assert detector.update(8.125, frame).candidate is None
    detector.set_needs_better("0012", True)
    assert detector.update(8.25, frame).candidate == "0012"


def test_rebind_keeps_known_features() -> None:
    config = detect.Config()
    detector = detect.Detector(config)
    older = detect.describe_page(page(1), config)
    other = detect.describe_page(page(2), config)
    detector.add_known("0001", older)
    detector.add_known("0002", other)
    detector.set_candidates(["0001", "0002"])
    assert hold(detector, page(3), 0, frames=6)[-1].capture
    detector.bind_last("0001")
    current = detector._named_captures["0001"]

    detector.rebind("0001", "0002")
    assert detector._known["0001"] is older
    assert detector._known["0002"] is other
    assert detector._named_captures["0002"] is current
    assert detector._candidate_names == ["0001", "0002"]


def test_known_cache_prefers_current_candidates() -> None:
    detector = detect.Detector(detect.Config())
    features = detect.PageFeatures(np.empty((0, 2)), None)
    names = [f"{i:04d}" for i in range(1, 67)]
    detector.set_candidates([names[0]])
    for name in names[:64]:
        assert detector.add_known(name, features) is None

    assert detector.add_known(names[64], features) == names[1]
    assert len(detector._known) == 64 and names[0] in detector._known
    assert names[1] not in detector._known
    detector.set_candidates(names)
    assert detector.add_known(names[65], features) == names[0]
    assert len(detector._known) == 64 and names[65] in detector._known


def test_replace_features_updates_recent_and_known_matches() -> None:
    config = detect.Config()
    detector = detect.Detector(config)
    original = page(1)
    replacement = page(2)
    new_features = detect.describe_page(replacement, config)
    assert hold(detector, original, 0, frames=6)[-1].capture
    detector.bind_last("0001")
    detector.add_known("0012", detect.describe_page(page(3), config))

    detector.replace_features("0001", new_features)
    detector.replace_features("0012", new_features)
    detector.replace_features("0099", new_features)
    assert detector._captures[-1][2] is new_features
    assert detector._named_captures == {"0001": new_features}
    assert detector._known == {"0012": new_features}
    assert hold(detector, replacement, 1.25)[-1].match == "0001"


def test_recent_window_does_not_use_up_ledger_candidate() -> None:
    config = detect.Config(ledger_candidates=1)
    detector = detect.Detector(config)
    current = page(2)
    previous = page(1)
    assert any(decision.capture for decision in hold(detector, current, 0))
    detector.bind_last("0002")
    detector.add_known("0001", detect.describe_page(previous, config))
    detector.set_candidates(["0002", "0001"])

    returned = hold(detector, previous, 1.25)
    checked = [d for d in returned if d.features["match_checked"] != -1]
    assert checked and checked[0].features["match_checked"] == 2
    assert returned[-1].state == "same_page" and returned[-1].match == "0001"


def test_invalid_detector_limits() -> None:
    for name in ("ledger_candidates", "improve_max"):
        try:
            detect.Detector(detect.Config(**{name: -1}))
        except ValueError as exc:
            assert name in str(exc)
        else:
            assert False, name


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
        assert [(row["i"], row["shot"]) for row in summary["quality"]] == [(3, "0001"), (7, "0001")]
        assert summary["recorded_captures"] == [3, 7]
        assert summary["only_replay"] == summary["only_recorded"] == []


def test_replay_candidates_quality_and_matches() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp)
        (rec / "config.json").write_text(
            '{"still_s": 0.25, "improve_interval_s": 0.5, "improve_retry_s": 0.5}', encoding="utf-8"
        )
        for index in (1, 2):
            ok, jpeg = cv2.imencode(".jpg", page(index))
            assert ok
            (rec / f"{index}.jpg").write_bytes(jpeg.tobytes())
        rows = [
            {"i": i, "t": (i - 1) * 0.125, "file": f"{number}.jpg", "capture": False}
            for i, number in enumerate([1] * 12 + [2] * 8 + [1] * 8, 1)
        ]
        log = rec / "frames.jsonl"
        log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        summary = detect.replay(rec)
        assert summary["candidates"][:2] == [
            {"i": 7, "t": 0.75, "shot": "0001", "recorded_shot": None},
            {"i": 11, "t": 1.25, "shot": "0001", "recorded_shot": None},
        ]
        assert summary["matches"][0] == {"i": 24, "t": 2.875, "shot": "0001", "recorded_shot": None}
        assert all(row["shot"] == "0001" for row in summary["matches"])
        assert all(row["blur_source"] == "small" for row in summary["quality"])
        assert summary["replacements"] == []

        rows.extend({"event": "quality", "i": i, "blur": blur} for i, blur in ((3, 0.4), (7, 0.0)))
        log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        recorded = detect.replay(rec)
        for key in ("captures", "candidates", "matches"):
            assert recorded[key] == summary[key]
        scores = {row["i"]: row for row in recorded["quality"]}
        assert scores[3]["blur_source"] == scores[7]["blur_source"] == "recorded"
        assert scores[3]["blur"] == 0.4 and scores[7]["blur"] == 0.0
        assert scores[11]["blur_source"] == "small"
        assert recorded["replacements"] == [
            {
                "i": 7, "shot": "0001", "from": scores[3]["score"], "to": scores[7]["score"],
                "recorded_shot": None,
            },
        ]


def test_replay_retries_until_quality_improves() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp)
        ok, jpeg = cv2.imencode(".jpg", page())
        assert ok
        (rec / "1.jpg").write_bytes(jpeg.tobytes())
        rows = [
            {"i": i, "t": (i - 1) * 0.125, "file": "1.jpg", "capture": i == 3}
            for i in range(1, 57)
        ]
        rows.extend({"event": "quality", "i": i, "blur": blur} for i, blur in ((6, 0.3), (22, 0.31), (38, 0.0)))
        (rec / "frames.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        summary = detect.replay(rec)
        assert summary["captures"] == [{"i": 6, "t": 0.625}]
        assert summary["candidates"] == [
            {"i": 22, "t": 2.625, "shot": "0001", "recorded_shot": None},
            {"i": 38, "t": 4.625, "shot": "0001", "recorded_shot": None},
        ]
        assert [row["i"] for row in summary["replacements"]] == [38]


def test_replay_replaces_features_with_accepted_candidate() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp)
        original = page()
        candidate = np.roll(original, 5, axis=1)
        for filename, frame in (("original.jpg", original), ("candidate.jpg", candidate)):
            ok, jpeg = cv2.imencode(".jpg", frame)
            assert ok
            (rec / filename).write_bytes(jpeg.tobytes())
        rows = [
            {
                "i": i, "t": (i - 1) * 0.125, "capture": i == 6,
                "file": "original.jpg" if i <= 6 else "candidate.jpg",
            }
            for i in range(1, 23)
        ]
        rows.extend((
            {"event": "quality", "i": 6, "blur": 0.3},
            {"event": "quality", "i": 22, "blur": 0.0},
        ))
        (rec / "frames.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        with patch.object(detect.Detector, "replace_features") as replace_features:
            summary = detect.replay(rec)

        assert [row["i"] for row in summary["replacements"]] == [22]
        assert summary["replacements"][0]["recorded_shot"] is None
        replace_features.assert_called_once()
        shot, actual = replace_features.call_args.args
        assert shot == "0001"
        expected = detect.describe_page(cv2.imdecode(np.frombuffer((rec / "candidate.jpg").read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR), detect.Config())
        np.testing.assert_array_equal(actual.points, expected.points)
        np.testing.assert_array_equal(actual.descriptors, expected.descriptors)


def test_replay_recorded_shot_comes_only_from_quality_events() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp)
        (rec / "config.json").write_text(
            '{"still_s": 0.25, "improve_interval_s": 0.5, "improve_retry_s": 0.5}', encoding="utf-8"
        )
        for index in (1, 2):
            ok, jpeg = cv2.imencode(".jpg", page(index))
            assert ok
            (rec / f"{index}.jpg").write_bytes(jpeg.tobytes())
        rows = [
            {"i": i, "t": (i - 1) * 0.125, "file": f"{number}.jpg", "capture": i == 3}
            for i, number in enumerate([1] * 12 + [2] * 8 + [1] * 8, 1)
        ]
        rows.extend((
            {"event": "quality", "i": 1, "shot": "9999", "blur": 0.2},
            {"event": "quality", "i": 3, "shot": "0012", "blur": 0.4},
            {"event": "quality", "i": 7, "shot": "0013", "blur": 0.0},
        ))
        (rec / "frames.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        summary = detect.replay(rec)
        groups = ("quality", "candidates", "matches", "replacements")
        assert all(summary[name] for name in groups)
        for name in groups:
            for row in summary[name]:
                assert row["recorded_shot"] == ("0012" if row["shot"] == "0001" else None), (name, row)
        assert summary["replacements"][0]["shot"] == "0001"
        assert any(row["shot"] == "0002" and row["recorded_shot"] is None for row in summary["quality"])
        assert all(row["recorded_shot"] != "9999" for name in groups for row in summary[name])
        assert all(row["recorded_shot"] != "0013" for name in groups for row in summary[name])


def test_replay_recorded_shot_not_mapped_from_candidate_frames() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp)
        (rec / "config.json").write_text(
            '{"still_s": 0.25, "improve_interval_s": 0.5, "improve_retry_s": 0.5}', encoding="utf-8"
        )
        ok, jpeg = cv2.imencode(".jpg", page(1))
        assert ok
        (rec / "1.jpg").write_bytes(jpeg.tobytes())
        # 再生は 3 フレーム目で撮影し、7・11 フレーム目は候補にする。録画は 11 フレーム目で別の撮影をした。
        rows = [
            {"i": i, "t": (i - 1) * 0.125, "file": "1.jpg", "capture": i == 11}
            for i in range(1, 13)
        ]
        rows.append({"event": "quality", "i": 11, "shot": "0005", "blur": 0.1})
        (rec / "frames.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        summary = detect.replay(rec)
        assert any(row["i"] == 11 for row in summary["candidates"])
        assert summary["quality"]
        for name in ("quality", "candidates", "matches", "replacements"):
            assert all(row["recorded_shot"] is None for row in summary[name])


def test_replay_batch_config_makes_no_candidates() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Path(tmp)
        (rec / "config.json").write_text(
            '{"still_s": 0.25, "improve_interval_s": 0.5, "improve_retry_s": 0.5,'
            ' "ledger_candidates": 0, "improve_max": 0}', encoding="utf-8",
        )
        ok, jpeg = cv2.imencode(".jpg", page(1))
        assert ok
        (rec / "1.jpg").write_bytes(jpeg.tobytes())
        rows = [{"i": i, "t": (i - 1) * 0.125, "file": "1.jpg", "capture": i == 3} for i in range(1, 41)]
        (rec / "frames.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        summary = detect.replay(rec)
        assert summary["captures"] and summary["candidates"] == [] and summary["replacements"] == []


def test_replay_rejects_candidate_of_another_spread() -> None:
    first = page(1)
    half = first.shape[1] // 2
    half_turned = np.hstack([first[:, :half], page(2)[:, half:]])
    for candidate, replaced, rejected in ((first, 1, 0), (half_turned, 0, 1)):
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp)
            (rec / "config.json").write_text(
                '{"still_s": 0.25, "improve_interval_s": 0.5, "improve_retry_s": 0.5}', encoding="utf-8"
            )
            for name, image in (("1.jpg", first), ("c.jpg", candidate)):
                ok, jpeg = cv2.imencode(".jpg", image)
                assert ok
                (rec / name).write_bytes(jpeg.tobytes())
            rows = [
                {"i": i, "t": (i - 1) * 0.125, "file": "1.jpg" if i < 7 else "c.jpg", "capture": i == 3}
                for i in range(1, 13)
            ]
            rows.extend({"event": "quality", "i": i, "blur": blur} for i, blur in [(3, 0.4), *((i, 0.0) for i in range(7, 13))])
            (rec / "frames.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            summary = detect.replay(rec)
            assert summary["candidates"]
            assert len(summary["replacements"]) == replaced
            assert summary["candidates_rejected"] == rejected


def test_same_spread() -> None:
    config = detect.Config()
    first, second = page(1), page(2)
    assert detect.same_spread(first, first.copy(), config)
    assert not detect.same_spread(first, second, config)
    half = first.shape[1] // 2
    composite = np.hstack([first[:, :half], second[:, half:]])
    assert not detect.same_spread(composite, first, config)
    assert not detect.same_spread(first, composite, config)
    # 紙面がない側どうしは許す。片側だけ紙面があるときは許さない。
    single = first.copy()
    single[:, half:] = 0
    assert detect.same_spread(single, single.copy(), config)
    assert not detect.same_spread(single, first, config)
    # 紙面がどちらの側にもなければ、照合できないので同じ見開きとは判定しない。
    blank = np.zeros_like(first)
    assert not detect.same_spread(blank, blank.copy(), config)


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
    test_batch_matches_only_recent_window()
    test_exposure_change()
    test_min_interval()
    test_load_config()
    test_frame_features_and_describe_page()
    test_shot_quality()
    test_improve_candidates()
    test_improve_disabled()
    test_older_page_matches()
    test_known_page_matches()
    test_rebind_and_undo_candidates()
    test_rebind_keeps_known_features()
    test_known_cache_prefers_current_candidates()
    test_replace_features_updates_recent_and_known_matches()
    test_recent_window_does_not_use_up_ledger_candidate()
    test_invalid_detector_limits()
    test_replay()
    test_replay_missing_config()
    test_replay_retake()
    test_replay_candidates_quality_and_matches()
    test_replay_retries_until_quality_improves()
    test_replay_replaces_features_with_accepted_candidate()
    test_replay_recorded_shot_comes_only_from_quality_events()
    test_replay_recorded_shot_not_mapped_from_candidate_frames()
    test_replay_batch_config_makes_no_candidates()
    test_replay_rejects_candidate_of_another_spread()
    test_same_spread()
    print("OK")
