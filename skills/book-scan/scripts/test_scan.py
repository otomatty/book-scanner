# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "cv2-enumerate-cameras",
# ]
# ///
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict, dataclass, field
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ledger  # noqa: E402
import pagenum  # noqa: E402
import scan  # noqa: E402
from test_cli import assert_summary
from test_detect import page as detect_page
import cv2  # noqa: E402
import numpy as np  # noqa: E402


@dataclass
class FakeConfig(scan.detect.Config):
    threshold: float = 0.5


@dataclass
class FakeDecision:
    state: str
    capture: bool = False
    warnings: list[str] = field(default_factory=list)
    features: dict[str, float] = field(default_factory=dict)
    match: str | None = None
    candidate: str | None = None

    def __post_init__(self):
        self.features = {"hand_frac": 0.0, "book_fill": 1.0, "book_sides": 0.0, **self.features}


class FakeDetector:
    def __init__(self, decisions, small_shape=(8, 10, 3)):
        self.decisions = iter(decisions)
        self.undos = 0
        self.small_shape = small_shape
        self.bindings = []
        self.rebindings = []
        self.candidate_lists = []
        self.known = []
        self.needs_better = []
        self.replaced_features = []
        self.order = []

    def update(self, t, small):
        self.order.append("update")
        assert t >= 0
        assert small.shape == self.small_shape
        return next(self.decisions)

    def undo_last(self):
        self.undos += 1

    def bind_last(self, name):
        self.bindings.append(name)

    def rebind(self, old, new):
        self.rebindings.append((old, new))

    def set_candidates(self, names):
        self.candidate_lists.append(list(names))

    def add_known(self, name, features):
        self.order.append(("add_known", name))
        self.known.append((name, features))

    def set_needs_better(self, name, flag):
        self.needs_better.append((name, flag))

    def replace_features(self, name, features):
        self.replaced_features.append((name, features))


class FakeSound:
    def __init__(self):
        self.calls = []
        self.called = threading.Event()

    def Beep(self, frequency, duration):
        self.calls.append((frequency, duration))
        self.called.set()


def frame(level):
    return np.full((64, 80, 3), level, dtype=np.uint8)


def downscale(image):
    return image[::8, ::8]


def decode(data):
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image is not None
    return image


def wait_for_shots(scanner, count):
    with scanner.changed:
        assert scanner.changed.wait_for(lambda: len(scanner.shots) == count or scanner.error, timeout=5)
        assert scanner.error is None


def recorded_rows(scanner):
    log = scanner.record_dir / "frames.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


class FakePagenumReader:
    def __init__(self, *spreads):
        self.spreads = iter(spreads)

    def read(self, bands):
        assert {(band.side, band.position) for band in bands} == {
            ("L", "top"), ("L", "bottom"), ("R", "top"), ("R", "bottom"),
        }
        return {
            side: ledger.make_reading("ok", text=str(number), confidence=0.8, position="bottom")
            for side, number in zip(("L", "R"), next(self.spreads))
        }


def spread():
    image = np.full((480, 700, 3), 170, dtype=np.uint8)
    for left in (30, 352):
        cv2.rectangle(image, (left, 25), (left + 315, 454), (255, 255, 255), -1)
        for y in range(85, 400, 22):
            cv2.line(image, (left + 30, y), (left + 285, y), (0, 0, 0), 2)
    return image


def run_pagenum_scan(scanner, frames, count):
    detector = FakeDetector([FakeDecision("captured", True)] * count, small_shape=downscale(spread()).shape)
    scanner.run(nullcontext(frames), detector, downscale, FakeConfig())
    scanner._close_pagenum()
    assert scanner.error is None, scanner.error


def test_capture_guide_is_saved_before_pagenum_submit(tmp_path):
    scanner = scan.Scanner(tmp_path, record=False, sound=False, pagenum=False)
    scanner.detector = FakeDetector([FakeDecision("captured", True)] * 2)
    image = frame(80)
    # 0001 が保存前に埋まり、新しい撮影は最終的に 0002 になる。
    scanner.raw_dir.mkdir(exist_ok=True)
    (scanner.raw_dir / "0001.jpg").touch()
    guides = scanner.raw_dir / "guides.json"
    guides.write_text('{"0001": 0.45, "0003": 0.52}', encoding="utf-8")
    submitted = []

    class Worker:
        def submit(self, name):
            assert (scanner.raw_dir / f"{name}.jpg").is_file()
            submitted.append((name, json.loads(guides.read_text(encoding="utf-8"))))

        def status(self):
            return {"pending": 0, "unavailable": None}

    scanner.pagenum_worker = Worker()
    scanner.guide = 0.41
    scanner._process(image, downscale(image))
    scanner.guide = None
    scanner._process(image, downscale(image))
    scanner.guide = 0.63
    while scanner.save_queue:
        scanner._save_shots([scanner.save_queue.popleft()], FakeConfig())

    assert submitted == [
        ("0002", {"0001": 0.45, "0002": 0.41, "0003": 0.52}),
        ("0003", {"0001": 0.45, "0002": 0.41}),
    ]
    assert [row["guide"] for row in scanner.summary()["shots"]] == [0.41, None]


def test_capture_keeps_unreadable_guides(tmp_path):
    scanner = scan.Scanner(tmp_path, record=False, sound=False, pagenum=False)
    scanner.detector = FakeDetector([FakeDecision("captured", True)])
    scanner.raw_dir.mkdir(exist_ok=True)
    guides = scanner.raw_dir / "guides.json"
    guides.write_bytes(b'{"0001": 0.51,')
    scanner.guide = 0.46
    image = frame(80)
    scanner._process(image, downscale(image))
    scanner._save_shots([scanner.save_queue.popleft()], FakeConfig())

    assert guides.read_bytes() == b'{"0001": 0.51,'
    assert (scanner.raw_dir / "0001.jpg").is_file()
    assert scanner.notes == ["撮影の中央線を記録できませんでした"]


def test_pagenum_gap():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False,
                               pagenum_reader=FakePagenumReader((22, 23), (26, 27), (50, 51)))
        prefix = "p.24–25 が抜けています（撮影 0001 と 0002 のあいだ）"

        def frames():
            yield spread()
            yield spread()
            yield spread()
            with scanner.changed:
                assert scanner.changed.wait_for(lambda: scanner.ledger_view["messages"], timeout=5)
            messages = scanner.status()["ledger"]["messages"]
            assert len(messages) == 1 and messages[0].startswith(prefix)

        run_pagenum_scan(scanner, frames(), 3)
        saved = ledger.load(book)
        assert [(shot, side, reading["readings"]["capture"]["value"])
                for shot, entry in saved["shots"].items() for side, reading in entry["sides"].items()] == [
            ("0001", "L", 22), ("0001", "R", 23), ("0002", "L", 26), ("0002", "R", 27),
            ("0003", "L", 50), ("0003", "R", 51),
        ]
        summary = scanner.summary()
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}", summary["session"])
        assert all(entry["session"] == summary["session"] for entry in saved["shots"].values())
        assert summary["ledger"] == {**scanner.status()["ledger"], "unread": 0}
        missing, = summary["ledger"]["missing"]
        assert missing["message"].startswith(prefix)
        assert summary["warnings"][-1] == missing["message"]
        skipped, = summary["ledger"]["skipped"]
        assert skipped["label"] == "p.28–49"
        assert summary["ledger"]["skipped_messages"] == [skipped["message"]]
        assert skipped["message"] not in summary["warnings"]
        assert summary["ledger"]["bookmark"]["next_label"] == "52"
        assert summary["ledger"]["sessions"] == [{
            "session": summary["session"], "shots": ["0001", "0002", "0003"], "pages": 6,
            "first_label": "22", "last_label": "51",
        }]
        reopened = scan.Scanner(book, record=False, sound=False)
        for key in ("skipped", "skipped_messages", "read_ranges", "bookmark", "sessions"):
            assert reopened.status()["ledger"][key] == saved["derived"][key]


def test_pagenum_does_not_delay_capture():
    with tempfile.TemporaryDirectory() as tmp:
        reader = FakePagenumReader((22, 23), (24, 25))
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum_reader=reader)
        reading = threading.Event()
        read_completed_at = []
        saved_at = []

        def slow_read(bands):
            reading.set()
            time.sleep(0.3)
            read_completed_at.append(time.monotonic())
            return FakePagenumReader.read(reader, bands)

        def frames():
            yield spread()
            assert reading.wait(5)
            yield spread()
            with scanner.changed:
                assert scanner.changed.wait_for(lambda: len(scanner.shots) == 2, timeout=5)
                saved_at.append(time.monotonic())
            assert scanner.raw_dir.joinpath("0002.jpg").is_file()
            assert scanner.status()["ledger"]["pending"] >= 1

        with patch.object(reader, "read", side_effect=slow_read):
            run_pagenum_scan(scanner, frames(), 2)
        assert len(read_completed_at) == 2
        assert saved_at[0] < read_completed_at[0]


def test_pagenum_unavailable():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        reader = FakePagenumReader()
        scanner = scan.Scanner(book, record=False, sound=False, pagenum_reader=reader)
        reason = "読み取り役の設定がありません"

        def frames():
            yield spread()
            with scanner.changed:
                assert scanner.changed.wait_for(lambda: scanner.status()["ledger"]["unavailable"], timeout=5)
            assert scanner.status()["ledger"]["unavailable"] == reason
            yield spread()

        with patch.object(reader, "read", side_effect=pagenum.ReaderUnavailable(reason)) as read:
            run_pagenum_scan(scanner, frames(), 2)
            read.assert_called_once()
        summary = scanner.summary()
        assert summary["count"] == 2
        assert summary["ledger"]["unavailable"] == reason
        assert summary["warnings"].count(
            "撮影時のページ番号の読み取りは使えませんでした。抜けは処理のあと（process.py）で確かめます"
        ) == 1


def test_pagenum_unread_at_stop():
    with tempfile.TemporaryDirectory() as tmp:
        reader = FakePagenumReader((22, 23))
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum_reader=reader)
        release = threading.Event()

        def blocked_read(bands):
            assert release.wait(5)
            return FakePagenumReader.read(reader, bands)

        with patch.object(reader, "read", side_effect=blocked_read):
            try:
                with patch.object(scan, "PAGENUM_WAIT_S", 0):
                    run_pagenum_scan(scanner, [spread()], 1)
                summary = scanner.summary()
                assert summary["ledger"]["pending"] == summary["ledger"]["unread"] == 1
                assert summary["warnings"][-1] == (
                    "1 枚のページ番号を撮影中に読み終えませんでした。処理のあとで確かめます"
                )
            finally:
                release.set()
                assert scanner.pagenum_worker.close(5) == 0


def test_pagenum_retake_saved():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False,
                               pagenum_reader=FakePagenumReader((22, 23), (26, 27), (24, 25)))

        def frames():
            yield spread()
            yield spread()
            with scanner.changed:
                assert scanner.changed.wait_for(lambda: scanner.ledger_view["missing"], timeout=5)
            assert scanner.retake() == {"retaken": True, "count": 1}
            assert scanner.status()["ledger"]["messages"] == []
            yield spread()

        run_pagenum_scan(scanner, frames(), 3)
        assert (scanner.raw_dir / "_retake" / "0002.jpg").is_file()
        shot = ledger.load(book)["shots"]["0002"]
        retake, = shot["retakes"]
        assert retake["readings"]["L"]["capture"]["value"] == 26
        assert retake["readings"]["R"]["capture"]["value"] == 27
        assert shot["sides"]["L"]["readings"]["capture"]["value"] == 24
        assert scanner.summary()["ledger"]["messages"] == []


def test_capture_and_recording():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "example"
        scanner = scan.Scanner(book, sound=False, pagenum=False)
        decisions = [
            FakeDecision("no_book"),
            FakeDecision("captured", True, features={"sharpness": 2.0}),
            FakeDecision("hand", warnings=["hand"]),
            FakeDecision("captured", True, features={"sharpness": 3.0}),
            FakeDecision("same_page"),
        ]
        scanner.run(nullcontext(map(frame, [10, 20, 30, 40, 50])),
                    FakeDetector(decisions), downscale, FakeConfig())
        assert scanner.error is None
        raw = book / "raw"
        assert sorted(path.name for path in raw.iterdir()) == ["0001.jpg", "0002.jpg"]
        for filename, level in [("0001.jpg", 20), ("0002.jpg", 40)]:
            image = decode((raw / filename).read_bytes())
            assert image.shape == (64, 80, 3)
            assert abs(float(image.mean()) - level) < 1

        result = scanner.summary()
        assert result["book"] == "example"
        assert result["count"] == 2
        assert result["frames"] == 5
        assert result["states"] == {"no_book": 1, "captured": 2, "hand": 1, "same_page": 1}
        assert result["warning_counts"] == {"hand": 1}
        assert result["record_dropped"] == 0
        record = book / result["record"]
        assert record.parent == book / "rec"
        assert re.fullmatch(r"[0-9]{8}-[0-9]{6}", record.name)
        assert json.loads((record / "config.json").read_text(encoding="utf-8")) == asdict(FakeConfig())
        rows = recorded_rows(scanner)
        entries = [row for row in rows if "event" not in row]
        assert len(entries) == 5
        for i, (entry, decision) in enumerate(zip(entries, decisions), 1):
            name = f"{i:06d}.jpg"
            assert entry == {
                "i": i, "file": name, "t": entry["t"], "state": decision.state,
                "capture": decision.capture, "warnings": decision.warnings, "features": decision.features,
            }
            assert decode((record / name).read_bytes()).shape == (8, 10, 3)
        assert result["shots"] == [
            {"file": f"{number:04d}.jpg", "t": entry["t"], "features": entry["features"],
             "blur": 1.0, "blurry": True, "guide": None,
             "quality": {"blur": 1.0, "hand_frac": 0.0, "book_fill": 1.0, "book_sides": 0,
                         "score": 1.0, "good": False}}
            for number, entry in enumerate(entries[1:4:2], 1)
        ]
        assert [(row["i"], row["shot"]) for row in rows if row.get("event") == "quality"] == [
            (2, "0001"), (4, "0002"),
        ]


def test_blurry_shots():
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False, mode="batch")
        sharp = np.full((900, 1200, 3), 255, dtype=np.uint8)
        for y in range(180, 720, 24):
            for x in range(240, 960, 32):
                sharp[y:y + 4, x:x + 16] = 0
        blurred = cv2.GaussianBlur(sharp, (0, 0), 3)
        detector = FakeDetector([FakeDecision("captured", True)] * 3, small_shape=downscale(sharp).shape)

        def frames():
            yield sharp
            yield blurred
            wait_for_shots(scanner, 2)
            summary = scanner.summary()
            assert [shot["blurry"] for shot in summary["shots"]] == [False, True]
            assert summary["blurry"] == ["0002.jpg"]
            assert summary["warnings"] == ["0002 の撮影画像にぶれがあります"]
            assert scanner.status()["warnings"] == ["blur"]
            assert scanner.status()["blurry"] == ["0002.jpg"]
            yield sharp
            wait_for_shots(scanner, 3)
            assert scanner.status()["warnings"] == []
            assert scanner.status()["blurry"] == ["0002.jpg"]

        scanner.run(nullcontext(frames()), detector, downscale, scan.detect.Config())
        assert scanner.error is None


def test_modes():
    assert scan.parse_args(["--book", "example"]).mode == "reading"
    assert scan.parse_args(["--book", "example", "--mode", "batch"]).mode == "batch"
    for options in ({}, {"mode": "batch"}):
        with tempfile.TemporaryDirectory() as tmp:
            scanner = scan.Scanner(Path(tmp), record=False, pagenum=False, **options)
            mode = options.get("mode", "reading")
            detector = FakeDetector([FakeDecision("captured", True)])
            sound = FakeSound()
            with patch.object(scan, "winsound", sound):
                scanner.run(nullcontext([frame(80)]), detector, downscale, FakeConfig())
                assert sound.called.wait(1 if mode == "batch" else 0.05) == (mode == "batch")
            assert scanner.error is None
            assert sound.calls == ([(1200, 120)] if mode == "batch" else [])
            assert scanner.status()["mode"] == scanner.summary()["mode"] == mode


def test_attention():
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, pagenum=False)
        edge = FakeDecision("no_book", warnings=["edge"])
        dark = FakeDecision("dark", warnings=["dark"])
        absent = FakeDecision("no_book")
        steps = [
            (0, absent, []), (10, absent, []),
            (11, edge, []), (12, edge, ["edge"]), (13, edge, ["edge"]),
            (14, dark, []), (15, dark, ["dark"]),
            (16, FakeDecision("captured", True), []),
            (17, absent, []), (18, absent, []), (19, absent, ["lost"]),
            (20, edge, []), (21, edge, ["edge"]), (22, absent, []), (24, absent, ["lost"]),
        ]
        detector = FakeDetector(decision for _, decision, _ in steps)
        sound = FakeSound()
        clock = 0

        def frames():
            nonlocal clock
            for moment, _, attention in steps:
                clock = moment
                yield frame(80)
                assert scanner.status()["attention"] == attention

        with patch.object(scan, "winsound", sound), patch.object(scanner, "_elapsed", lambda: clock):
            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig(attention_s=1, attention_lost_s=2))
            assert sound.called.wait(1)
            deadline = time.monotonic() + 1
            while len(sound.calls) < 5 and time.monotonic() < deadline:
                time.sleep(0.01)
        assert scanner.error is None, scanner.error
        assert sound.calls == [(600, 250)] * 5
        assert scanner.summary()["attention"] == ["lost"]
        assert scanner.summary()["attention_counts"] == {"edge": 2, "dark": 1, "lost": 2}


def assume_same_spread(test):
    """間引いただけの乱数画像では見開きの照合ができないので、同じ見開きとして扱う。"""
    def wrapped():
        with patch.object(scan.detect, "same_spread", return_value=True):
            test()

    wrapped.__name__ = test.__name__
    return wrapped


def run_candidate_on_blurred(first, candidate):
    """ぼけた first を撮影し、鮮明な candidate の候補が置き換えに使われるかを返す。"""
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        detector = FakeDetector([
            FakeDecision("captured", True), FakeDecision("captured", candidate="0001"),
        ], small_shape=first.shape)
        scanner.run(nullcontext([first, candidate]), detector, lambda image: image, scan.detect.Config())
        assert scanner.error is None, scanner.error
        result = scanner.summary()
        assert result["candidates"] == 1
        return result["improved"], result["candidates_rejected"], detector.replaced_features


def test_candidate_of_another_spread_is_not_used():
    sharp = detect_page(1)
    blurred = cv2.GaussianBlur(sharp, (0, 0), 1.5)
    half = sharp.shape[1] // 2
    half_turned = np.hstack([sharp[:, :half], detect_page(2)[:, half:]])
    improved, rejected, replaced = run_candidate_on_blurred(blurred, sharp)
    assert len(improved) == 1 and rejected == 0 and len(replaced) == 1
    # 片側だけ同じ（めくりかけ）のフレームは、鮮明でも置き換えに使わない。
    improved, rejected, replaced = run_candidate_on_blurred(blurred, half_turned)
    assert improved == [] and rejected == 1 and replaced == []


def test_candidate_check_reads_earlier_session_shot():
    sharp = detect_page(1)
    blurred = cv2.GaussianBlur(sharp, (0, 0), 1.5)
    for candidate, count in ((sharp, 1), (detect_page(3), 0)):
        with tempfile.TemporaryDirectory() as tmp:
            scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
            scanner.raw_dir.mkdir()
            # 前の回の撮影は縮小画像の 8 倍の大きさで保存されているものとして、読み直して縮小する。
            earlier = cv2.resize(blurred, None, fx=8, fy=8, interpolation=cv2.INTER_LINEAR)
            scan.capture.save_jpeg(earlier, scanner.raw_dir / "0012.jpg")
            detector = FakeDetector(
                [FakeDecision("same_page", candidate="0012")], small_shape=sharp.shape,
            )
            scanner.run(nullcontext([candidate]), detector, lambda image: image, scan.detect.Config())
            assert scanner.error is None, scanner.error
            result = scanner.summary()
            assert len(result["improved"]) == count and result["candidates_rejected"] == 1 - count


def quality_frames():
    rng = np.random.default_rng(4)
    gray = rng.integers(0, 256, (480, 640), dtype=np.uint8)
    sharp = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    return sharp, cv2.GaussianBlur(sharp, (0, 0), 4)


def test_replacement_uses_guide_from_candidate_frame(tmp_path):
    sharp, blurred = quality_frames()
    scanner = scan.Scanner(tmp_path, record=False, sound=False, pagenum=False)
    scanner.detector = FakeDetector([
        FakeDecision("captured", True),
        FakeDecision("captured", match="0001", candidate="0001"),
    ], small_shape=downscale(sharp).shape)
    config = scan.detect.Config()
    scanner.guide = 0.46
    scanner._process(blurred, downscale(blurred))
    scanner._save_shots([scanner.save_queue.popleft()], config)
    scanner.guide = 0.51
    scanner._process(sharp, downscale(sharp))
    scanner.guide = 0.57
    with patch.object(scan.detect, "same_spread", return_value=True):
        scanner._save_shots([scanner.save_queue.popleft()], config)

    assert (scanner.raw_dir / "0001.jpg").read_bytes() == scan.jpeg_bytes(sharp, 95)
    assert scan.correct.guide_for(scanner.raw_dir, "0001") == 0.51
    assert scanner.summary()["shots"][0]["guide"] == 0.51


@assume_same_spread
def test_replace_with_better_candidate():
    sharp, blurred = quality_frames()
    for keep in (True, False):
        with tempfile.TemporaryDirectory() as tmp:
            scanner = scan.Scanner(Path(tmp), sound=False, pagenum=False)
            detector = FakeDetector([
                FakeDecision("captured", True),
                FakeDecision("captured", match="0001", candidate="0001"),
                FakeDecision("captured", match="0001", candidate="0001"),
            ], small_shape=downscale(sharp).shape)
            config = scan.detect.Config(keep_replaced=keep)
            scanner.run(nullcontext([blurred, sharp, blurred]), detector, downscale, config)
            assert scanner.error is None, scanner.error
            raw = scanner.raw_dir
            assert (raw / "0001.jpg").read_bytes() == scan.jpeg_bytes(sharp, 95)
            assert scanner.thumbs["0001.jpg"] == scanner._thumbnail(downscale(sharp))
            if keep:
                assert list((raw / "_replaced").iterdir()) == [raw / "_replaced/0001-1.jpg"]
                assert (raw / "_replaced/0001-1.jpg").read_bytes() == scan.jpeg_bytes(blurred, 95)
            else:
                assert not (raw / "_replaced").exists()
            result = scanner.summary()
            assert result["count"] == 1 and result["candidates"] == 2
            assert result["blurry"] == result["warnings"] == result["visits"] == []
            assert result["shots"][0]["improved"] == 1 and result["shots"][0]["quality"]["good"]
            improvement, = result["improved"]
            assert improvement["file"] == "0001.jpg" and improvement["from"] > improvement["to"]
            assert improvement["blur_from"] > config.blur_max >= improvement["blur_to"]
            assert improvement["replaced"] == ("raw/_replaced/0001-1.jpg" if keep else None)
            assert detector.bindings == ["0001"]
            assert detector.needs_better == [("0001", True), ("0001", False)]
            (name, features), = detector.replaced_features
            assert name == "0001"
            expected = scan.detect.describe_page(downscale(sharp), config)
            assert np.array_equal(features.descriptors, expected.descriptors)
            assert np.array_equal(features.points, expected.points)
            rows = recorded_rows(scanner)
            assert [row["candidate"] for row in rows if "candidate" in row] == ["0001", "0001"]
            quality = [row for row in rows if row.get("event") == "quality"]
            assert [(row["i"], row["shot"], row["replaced"]) for row in quality] == [
                (1, "0001", False), (2, "0001", True), (3, "0001", False),
            ]
            assert quality[1]["score"] == improvement["to"] and quality[1]["blur"] == improvement["blur_to"]


@assume_same_spread
def test_replace_previous_shot():
    sharp, blurred = quality_frames()
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        scanner.raw_dir.mkdir()
        destination = scanner.raw_dir / "0012.jpg"
        scan.capture.save_jpeg(blurred, destination)
        detector = FakeDetector(
            [FakeDecision("same_page", candidate="0012")], small_shape=downscale(sharp).shape,
        )
        assert not scanner.quality
        scanner.run(nullcontext([sharp]), detector, downscale, scan.detect.Config())
        assert scanner.error is None, scanner.error
        assert destination.read_bytes() == scan.jpeg_bytes(sharp, 95)
        assert scanner.summary()["improved"][0]["file"] == "0012.jpg"
        assert scanner.summary()["count"] == 0
        assert detector.needs_better == [("0012", True), ("0012", False)]
        assert [name for name, _ in detector.replaced_features] == ["0012"]


def test_previous_shot_keeps_retry_interval_without_replacement():
    _, blurred = quality_frames()
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        scanner.raw_dir.mkdir()
        scan.capture.save_jpeg(blurred, scanner.raw_dir / "0012.jpg")
        detector = FakeDetector(
            [FakeDecision("same_page", candidate="0012")], small_shape=downscale(blurred).shape,
        )
        config = scan.detect.Config(improve_margin=1.0)
        scanner.run(nullcontext([blurred]), detector, downscale, config)
        assert scanner.error is None, scanner.error
        assert scanner.summary()["improved"] == []
        assert detector.needs_better == [("0012", True)]
        assert detector.replaced_features == []


def test_loaded_blurry_shot_uses_short_retry_interval():
    sharp, blurred = quality_frames()
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        scanner.detector = FakeDetector([])
        scanner.raw_dir.mkdir()
        destination = scanner.raw_dir / "0012.jpg"
        scan.capture.save_jpeg(blurred, destination)

        scanner._load_features(["0012"])
        quality = scanner.quality["0012"]
        assert quality["blur"] > scanner.config.blur_max and not quality["good"]
        assert scanner.detector.needs_better == [("0012", True)]

        scan.capture.save_jpeg(sharp, destination)
        scanner._load_features(["0012"])
        assert scanner.quality["0012"] is quality
        assert scanner.detector.needs_better == [("0012", True)]


@assume_same_spread
def test_replace_keeps_original_during_failed_retries():
    sharp, blurred = quality_frames()
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        detector = FakeDetector([
            FakeDecision("captured", True), FakeDecision("captured", candidate="0001"),
        ], small_shape=downscale(sharp).shape)
        destination = scanner.raw_dir / "0001.jpg"
        replace = os.replace
        attempted = []
        original = scan.jpeg_bytes(blurred, 95)

        def locked_destination(source, target):
            assert source != destination
            if target == destination and source.suffix == ".tmp":
                assert destination.read_bytes() == original
                assert (scanner.raw_dir / "_replaced/0001-1.jpg").read_bytes() == original
                attempted.append(target)
                raise PermissionError("JPEG is locked")
            replace(source, target)

        with patch.object(scan.os, "replace", locked_destination), patch.object(scan.time, "sleep") as sleep:
            scanner.run(nullcontext([blurred, sharp]), detector, downscale, scan.detect.Config())
        assert scanner.error is None, scanner.error
        assert attempted == [destination] * 5 and sleep.call_count == 4
        assert destination.read_bytes() == original
        assert not list((scanner.raw_dir / "_replaced").iterdir())
        assert scanner.summary()["improved"] == []
        assert detector.replaced_features == []


@assume_same_spread
def test_retake_discards_candidates():
    sharp, blurred = quality_frames()
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        candidate = FakeDecision("captured", candidate="0001")
        detector = FakeDetector([
            FakeDecision("captured", True), candidate, candidate, FakeDecision("captured", True),
        ], small_shape=downscale(sharp).shape)
        saving = threading.Event()
        resume = threading.Event()
        save_jpeg = scan.capture.save_jpeg

        def delayed_save(image, path, quality=95):
            if image is sharp:
                saving.set()
                assert resume.wait(5)
            return save_jpeg(image, path, quality)

        def frames():
            yield blurred
            wait_for_shots(scanner, 1)
            yield sharp
            assert saving.wait(5)
            try:
                yield sharp
                assert scanner.retake() == {"retaken": True, "count": 0}
                assert "0001" not in scanner.quality
                assert not scanner.save_queue
                yield blurred
            finally:
                resume.set()

        with patch.object(scan.capture, "save_jpeg", delayed_save):
            scanner.run(nullcontext(frames()), detector, downscale, scan.detect.Config())
        assert scanner.error is None, scanner.error
        assert scanner.summary()["candidates"] == 2 and scanner.summary()["improved"] == []
        assert (scanner.raw_dir / "0001.jpg").read_bytes() == scan.jpeg_bytes(blurred, 95)
        assert not (scanner.raw_dir / "_replaced").exists()


def test_visits_and_ledger_candidates():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        raw = book / "raw"
        raw.mkdir()
        sharp, _ = quality_frames()
        for name, number in (("0001", 12), ("0002", 14)):
            scan.capture.save_jpeg(sharp, raw / f"{name}.jpg")
            ledger.ensure_shot(book, name, ["L"])
            reading = ledger.make_reading("ok", text=str(number), confidence=0.9, position="bottom")
            ledger.record_reading(book, name, "L", "capture", reading)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        decisions = [
            FakeDecision("captured", match="0002"),
            FakeDecision("same_page", match="0001"),
            FakeDecision("same_page", match="0001"),
            FakeDecision("same_page", match="0002"),
            FakeDecision("same_page", match="0001"),
        ]
        detector = FakeDetector(decisions)
        scanner.run(nullcontext([frame(100)] * len(decisions)), detector, downscale, FakeConfig())
        assert scanner.error is None, scanner.error
        bookmark = ledger.bookmark(book)
        assert bookmark["shot"] == "0001" and bookmark["visited"] is True
        # 再開直後は保存済みの最新（0002）への一致を訪問にしない。
        assert scanner.summary()["visits"] == ["0001"]
        assert scanner.status()["ledger"]["bookmark"] == bookmark
        assert detector.candidate_lists[0] == ["0002", "0001"]
        assert detector.candidate_lists[-1] == ["0001", "0002"]
        assert [name for name, _ in detector.known] == ["0002", "0001"]
        assert all(isinstance(features, scan.detect.PageFeatures) for _, features in detector.known)


def test_ledger_candidates_keep_a_previous_shot_outside_the_recent_window():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        raw = book / "raw"
        raw.mkdir()
        image = frame(80)
        for name, number, session in (
            ("0001", 24, "2026-12-05T10:00:00+09:00"),
            ("0002", 25, "2026-12-06T10:00:00+09:00"),
        ):
            scan.capture.save_jpeg(image, raw / f"{name}.jpg")
            ledger.ensure_shot(book, name, ["L"], session=session)
            ledger.record_reading(
                book, name, "L", "capture",
                ledger.make_reading("ok", text=str(number), confidence=0.9, position="bottom"),
            )
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig(ledger_candidates=1)
        scanner.detector = FakeDetector([])
        scanner.shots.append({"file": "0002.jpg"})
        assert ledger.bookmark(book)["shot"] == "0002"
        scanner._update_ledger(scanner.ledger)
        assert scanner.detector.candidate_lists[-1] == ["0002", "0001"]
        assert list(scanner.feature_queue) == ["0001"]


def test_batch_does_not_replace_with_candidates():
    sharp, blurred = quality_frames()
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), sound=False, pagenum=False, mode="batch")
        detector = FakeDetector([
            FakeDecision("captured", True),
            FakeDecision("captured", match="0001", candidate="0001"),
        ], small_shape=downscale(sharp).shape)
        config = scan.detect.Config()
        scanner.run(nullcontext([blurred, sharp]), detector, downscale, config)
        assert scanner.error is None, scanner.error
        assert (scanner.raw_dir / "0001.jpg").read_bytes() == scan.jpeg_bytes(blurred, 95)
        assert not (scanner.raw_dir / "_replaced").exists()
        result = scanner.summary()
        assert result["count"] == 1 and result["candidates"] == 0 and result["improved"] == []


def test_batch_does_not_use_ledger_candidates():
    for mode, expected in (("batch", []), ("reading", ["0001"])):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            raw = book / "raw"
            raw.mkdir()
            scan.capture.save_jpeg(frame(80), raw / "0001.jpg")
            ledger.ensure_shot(book, "0001", ["L"], session="2026-12-05T10:00:00+09:00")
            ledger.record_reading(
                book, "0001", "L", "capture",
                ledger.make_reading("ok", text="24", confidence=0.9, position="bottom"),
            )
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=False, mode=mode)
            detector = FakeDetector([FakeDecision("no_book")])
            scanner.run(nullcontext([frame(0)]), detector, downscale, FakeConfig())
            assert scanner.error is None, scanner.error
            assert detector.candidate_lists
            assert all(names == expected for names in detector.candidate_lists)
            assert [name for name, _ in detector.known] == expected


def make_resumed_book(book, mode_session="2026-12-05T10:00:00+09:00"):
    raw = book / "raw"
    raw.mkdir()
    scan.capture.save_jpeg(frame(80), raw / "0001.jpg")
    ledger.ensure_shot(book, "0001", ["L"], session=mode_session)
    ledger.record_reading(
        book, "0001", "L", "capture",
        ledger.make_reading("ok", text="24", confidence=0.9, position="bottom"),
    )


def slow_read_shot(delay):
    original = scan.Scanner._read_shot

    def read(self, name):
        time.sleep(delay)
        return original(self, name)

    return read


def test_resume_waits_for_initial_features():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        make_resumed_book(book)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        detector = FakeDetector([FakeDecision("no_book"), FakeDecision("no_book")])
        with patch.object(scan.Scanner, "_read_shot", slow_read_shot(0.5)):
            scanner.run(nullcontext([frame(0)] * 2), detector, downscale, FakeConfig())
        assert scanner.error is None, scanner.error
        assert detector.order[0] == ("add_known", "0001"), detector.order
        assert detector.order[1:] == ["update", "update"]
        assert not scanner.notes


def test_resume_proceeds_when_initial_features_are_late():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        make_resumed_book(book)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        updated = threading.Event()

        class SignalingDetector(FakeDetector):
            def update(self, t, small):
                result = super().update(t, small)
                updated.set()
                return result

        detector = SignalingDetector([FakeDecision("no_book")])
        original = scan.Scanner._read_shot

        def read(self, name):
            # 最初の判定が終わるまで読み込みを待たせ、順序を決まったものにする。
            assert updated.wait(5)
            return original(self, name)

        with patch.object(scan.Scanner, "_read_shot", read):
            scanner.run(nullcontext([frame(0)]), detector, downscale, FakeConfig(initial_feature_wait_s=0.2))
        assert scanner.error is None, scanner.error
        assert detector.order[0] == "update", detector.order
        assert detector.order.index("update") < detector.order.index(("add_known", "0001"))
        assert any("間に合わないまま" in note for note in scanner.notes)
        assert any("間に合わないまま" in w for w in scanner.summary()["warnings"])


def test_batch_does_not_wait_for_features():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        make_resumed_book(book)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False, mode="batch")
        detector = FakeDetector([FakeDecision("no_book")])
        scanner.run(nullcontext([frame(0)]), detector, downscale,
                    FakeConfig(initial_feature_wait_s=0.2))
        assert scanner.initial_features.is_set()
        assert scanner.error is None, scanner.error
        assert not scanner.notes
        assert detector.known == []


def test_ledger_update_reads_newer_visit():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        ledger.ensure_shot(book, "0001", ["L"])
        old = ledger.ensure_shot(book, "0002", ["L"])
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        assert "visit" not in old
        ledger.record_visit(book, "0001")

        scanner._update_ledger(old)

        assert scanner.ledger_view["bookmark"]["visited"]
        assert scanner.ledger_view["bookmark"]["shot"] == "0001"


def test_ledger_update_retries_after_load_failure():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        ledger.ensure_shot(book, "0001", ["L"])
        old = ledger.ensure_shot(book, "0002", ["L"])
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        new = ledger.record_visit(book, "0001")

        with patch.object(ledger, "load", side_effect=[OSError, new]) as load:
            with patch.object(scan.time, "sleep") as sleep:
                scanner._update_ledger(old)

        assert load.call_count == 2
        sleep.assert_called_once_with(0.05)
        assert scanner.ledger is new
        assert scanner.ledger_view["bookmark"] == new["derived"]["bookmark"]


def test_ledger_update_keeps_published_visit_after_load_failures():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        ledger.ensure_shot(book, "0001", ["L"])
        old = ledger.ensure_shot(book, "0002", ["L"])
        ledger.record_visit(book, "0001")
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        published = scanner.ledger
        bookmark = scanner.ledger_view["bookmark"]
        assert bookmark["shot"] == "0001" and bookmark["visited"]

        with patch.object(ledger, "load", side_effect=OSError) as load:
            scanner._update_ledger(old)

        assert load.call_count == 2
        assert scanner.ledger is published
        assert scanner.ledger_view["bookmark"] is bookmark


def test_ledger_update_uses_fallback_when_nothing_is_published():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        data = ledger.ensure_shot(book, "0001", ["L"])

        with patch.object(ledger, "load", side_effect=ValueError) as load:
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
            assert scanner.ledger is None
            load.reset_mock()
            scanner._update_ledger(data)

        assert load.call_count == 2
        assert scanner.ledger is data
        assert scanner.ledger_view["bookmark"] == data["derived"]["bookmark"]


def test_visit_only_when_match_differs_from_last_shot():
    for match in ("0002", "0001"):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            raw = book / "raw"
            raw.mkdir()
            scan.capture.save_jpeg(frame(80), raw / "0001.jpg")
            ledger.ensure_shot(book, "0001", ["L"])
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
            detector = FakeDetector([FakeDecision("captured", True), FakeDecision("same_page", match=match)])

            def frames():
                yield frame(120)
                wait_for_shots(scanner, 1)
                ledger.ensure_shot(book, "0002", ["L"])
                yield frame(120 if match == "0002" else 80)

            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
            assert scanner.error is None, scanner.error
            data = ledger.load(book)
            if match == "0002":
                assert "visit" not in data
                assert scanner.summary()["visits"] == []
                assert data["derived"]["bookmark"]["visited"] is False
            else:
                assert data["visit"]["shot"] == "0001"
                assert scanner.summary()["visits"] == ["0001"]
                assert data["derived"]["bookmark"]["visited"] is True


def test_return_to_last_shot_clears_visit_after_delayed_registration():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.raw_dir.mkdir()
        scan.capture.save_jpeg(frame(80), scanner.raw_dir / "0001.jpg")
        scanner._update_ledger(ledger.ensure_shot(book, "0001", ["L"]))
        detector = FakeDetector([
            FakeDecision("captured", True), FakeDecision("same_page", match="0001"),
            FakeDecision("same_page", match="0002"),
        ])

        def frames():
            yield frame(120)
            yield frame(80)
            with scanner.changed:
                assert scanner.changed.wait_for(lambda: scanner.visits == ["0001"], timeout=5)
            assert ledger.load(book)["visit"]["latest"] == "0002"
            scanner._update_ledger(ledger.ensure_shot(book, "0002", ["L"]))
            assert scanner.status()["ledger"]["bookmark"]["visited"]
            yield frame(120)

        scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
        assert scanner.error is None, scanner.error
        assert "visit" not in ledger.load(book)
        bookmark = scanner.status()["ledger"]["bookmark"]
        assert bookmark["shot"] == "0002" and not bookmark["visited"]


def test_batch_never_creates_visits():
    for mode, queued in (("batch", []), ("reading", [scan.PendingVisit("0001", "0002")])):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=False, mode=mode)
            scanner.phase = "running"
            scanner.config = FakeConfig()
            scanner.detector = FakeDetector([FakeDecision("same_page", match="0001")])
            scanner.last_shot_name = "0002"
            image = frame(80)
            scanner._process(image, downscale(image))
            assert list(scanner.save_queue) == queued
            assert (scanner.last_visit is not None) == bool(queued)


def test_resume_does_not_visit_newest_saved_shot():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.phase = "running"
        scanner.config = FakeConfig()
        for shot in ("0001", "0002"):
            ledger.ensure_shot(book, shot, ["L"])
        scanner._update_ledger(ledger.record_visit(book, "0001"))
        scanner.previous_latest = "0002"
        scanner.detector = FakeDetector([FakeDecision("same_page", match="0002"), FakeDecision("same_page", match="0001")])
        image = frame(80)
        scanner._process(image, downscale(image))
        # 最新の撮影に戻ったので、前の回の訪問を解く。新しい訪問は作らない。
        assert list(scanner.save_queue) == [scan.ClearVisit()] and scanner.last_visit is None
        scanner.save_queue.clear()
        scanner._process(image, downscale(image))
        assert list(scanner.save_queue) == [scan.PendingVisit("0001", None)]


def test_small_cache_is_bounded_and_skipped_in_batch():
    small = frame(80)
    scanner = scan.Scanner(Path("unused"), record=False, sound=False, pagenum=False)
    for number in range(scan.SMALL_CACHE_SIZE + 8):
        scanner._remember_small(f"{number:04d}", small)
    assert len(scanner.smalls) == scan.SMALL_CACHE_SIZE and "0000" not in scanner.smalls
    assert f"{scan.SMALL_CACHE_SIZE + 7:04d}" in scanner.smalls
    batch = scan.Scanner(Path("unused"), record=False, sound=False, pagenum=False, mode="batch")
    batch._remember_small("0001", small)
    assert not batch.smalls


def test_batch_same_page_never_queues_clear_but_new_shot_clears():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False, mode="batch")
        scanner.phase = "running"
        scanner.config = FakeConfig()
        for shot in ("0001", "0002"):
            ledger.ensure_shot(book, shot, ["L"])
        scanner._update_ledger(ledger.record_visit(book, "0001"))
        scanner.last_shot_name = "0002"
        scanner.previous_latest = "0002"
        scanner.detector = FakeDetector([
            FakeDecision("same_page", match="0002"), FakeDecision("same_page", match="0001"),
            FakeDecision("captured", True),
        ])
        image = frame(80)
        for _ in range(2):
            scanner._process(image, downscale(image))
            assert not scanner.save_queue and scanner.last_visit is None
        assert ledger.load(book)["visit"]["shot"] == "0001"
        scanner._process(image, downscale(image))
        scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
        assert "visit" not in ledger.load(book)


def test_visit_waiting_for_registration_is_reported_in_the_summary():
    class FakeWorker:
        def close(self, timeout):
            return 0

        def status(self):
            return {"pending": 0, "unavailable": None}

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        scanner.pagenum_worker = FakeWorker()
        visit = scan.PendingVisit("0001", "0002")
        scanner.last_visit = scanner.visit_pending = visit
        scanner._close_pagenum()
        warning = "撮影を止めたあとに戻ったページを栞に残せませんでした（0001）"
        assert scanner.visit_pending is None and scanner.summary()["warnings"].count(warning) == 1
        # 要約のあとに撮影が登録されても、警告は重複せず、訪問も保存先のないキューに積まない。
        scanner._update_ledger(ledger.ensure_shot(book, "0001", ["L"]))
        assert not scanner.save_queue and scanner.summary()["warnings"].count(warning) == 1


def test_visit_registered_after_final_drain_is_reported():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        visit = scan.PendingVisit("0001", "0002")
        scanner.last_visit = scanner.visit_pending = visit
        scanner._close_pagenum()
        assert scanner.saves_closed
        scanner._update_ledger(ledger.ensure_shot(book, "0001", ["L"]))
        assert not scanner.save_queue and scanner.unsaved_visits == ["0001"]
        assert "撮影を止めたあとに戻ったページを栞に残せませんでした（0001）" in scanner.summary()["warnings"]

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        scanner.last_visit = scanner.visit_pending = visit
        scanner._update_ledger(ledger.ensure_shot(book, "0001", ["L"]))
        assert list(scanner.save_queue) == [visit] and not scanner.unsaved_visits


def test_stale_targeted_clear_keeps_newer_visit():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        ledger.ensure_shot(book, "0001", ["L"])
        old_at = ledger.record_visit(book, "0001")["visit"]["at"]
        # 同じ番号への新しい訪問が記録されたあとに、古い訪問への解除が届く。
        scanner._update_ledger(ledger.record_visit(book, "0001"))
        new_at = ledger.load(book)["visit"]["at"]
        assert new_at != old_at
        scanner._clear_visit(scan.ClearVisit("0001", old_at))
        assert ledger.load(book)["visit"]["at"] == new_at
        assert scanner.clear_targets == set()
        scanner._clear_visit(scan.ClearVisit("0001", new_at))
        assert "visit" not in ledger.load(book)

        ledger.record_visit(book, "0001")
        with patch.object(ledger, "clear_visit", side_effect=OSError("書けない")):
            scanner._clear_visit(scan.ClearVisit("0001", old_at))
        assert scanner.clear_targets == {("0001", old_at)}
        scanner._update_ledger(ledger.load(book))
        assert scanner.clear_targets == set()


def test_stop_retries_pending_clears_once():
    for fail in (False, True):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
            scanner.config = FakeConfig()
            ledger.ensure_shot(book, "0001", ["L"])
            scanner._update_ledger(ledger.record_visit(book, "0001"))
            scanner.clear_pending = True
            with patch.object(
                ledger, "clear_visit", side_effect=OSError("書けない") if fail else ledger.clear_visit
            ) as clear:
                scanner._close_pagenum()
                assert clear.call_count == 1
            warning = "栞を最新の撮影に戻せませんでした。次の撮影で直ります"
            assert (warning in scanner.notes) is fail
            assert (warning in scanner.summary()["warnings"]) is fail
            assert ("visit" in ledger.load(book)) is fail

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        ledger.ensure_shot(book, "0001", ["L"])
        scanner._update_ledger(ledger.record_visit(book, "0001"))
        scanner.clear_targets = {("0001", ledger.load(book)["visit"]["at"])}
        scanner._close_pagenum()
        assert "visit" not in ledger.load(book) and not scanner.clear_targets and not scanner.notes


def test_initial_feature_read_failure_is_retried_once():
    original = scan.Scanner._read_shot
    for always_fail in (False, True):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            make_resumed_book(book)
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
            detector = FakeDetector([FakeDecision("no_book")])
            reads = []

            def read(self, name):
                reads.append(name)
                if always_fail or len(reads) == 1:
                    return None
                return original(self, name)

            with patch.object(scan.Scanner, "_read_shot", read):
                scanner.run(nullcontext([frame(0)]), detector, downscale, FakeConfig(initial_feature_wait_s=5))
            assert scanner.error is None, scanner.error
            assert reads[:2] == ["0001", "0001"]
            notes = [note for note in scanner.notes if "間に合わないまま" in note]
            if always_fail:
                assert len(notes) == 1 and scanner.initial_failed == {"0001"}
                assert detector.known == []
            else:
                assert notes == [] and not scanner.initial_failed
                assert detector.order[0] == ("add_known", "0001"), detector.order
        assert always_fail or len(reads) == 2


def test_return_to_last_shot_retries_failed_clear_after_five_seconds():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        scanner.raw_dir.mkdir()
        image = frame(80)
        scan.capture.save_jpeg(image, scanner.raw_dir / "0001.jpg")
        ledger.ensure_shot(book, "0001", ["L"])
        scanner._update_ledger(ledger.ensure_shot(book, "0002", ["L"]))
        scanner.last_shot_name = "0002"
        same_page = FakeDecision("same_page", match="0002")
        scanner.detector = FakeDetector([FakeDecision("same_page", match="0001"), *([same_page] * 4)])
        clear_visit = ledger.clear_visit

        def fail_once(book_dir, *, shot=None, at=None):
            assert shot is None
            if clear.call_count == 1:
                raise OSError("一時的に台帳を書けない")
            return clear_visit(book_dir, shot=shot, at=at)

        with (
            patch.object(scanner, "_elapsed", side_effect=[0.0, 1.0, 3.0, 5.99, 6.0]),
            patch.object(ledger, "clear_visit", side_effect=fail_once) as clear,
        ):
            scanner._process(image, downscale(image))
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert ledger.bookmark(book)["visited"]

            scanner._process(image, downscale(image))
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert clear.call_count == 1 and scanner.clear_pending
            assert ledger.bookmark(book)["visited"]

            for _ in range(2):
                scanner._process(image, downscale(image))
                assert not scanner.save_queue

            scanner._process(image, downscale(image))
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert clear.call_count == 2 and not scanner.clear_pending

        assert "visit" not in ledger.load(book)
        bookmark = scanner.ledger_view["bookmark"]
        assert bookmark["shot"] == "0002" and not bookmark["visited"]


def test_failed_clear_retries_while_captured():
    def fail_once(clear_visit):
        def wrapped(book_dir, *, shot=None, at=None):
            if clear.call_count == 1:
                raise OSError("一時的に台帳を書けない")
            return clear_visit(book_dir, shot=shot, at=at)

        return wrapped

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        ledger.ensure_shot(book, "0001", ["L"])
        ledger.record_visit(book, "0001")
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        image = frame(80)
        small = downscale(image)
        now = [0.0]
        scanner.detector = FakeDetector([
            FakeDecision("captured", True), FakeDecision("captured"), FakeDecision("captured"),
        ])
        with (
            patch.object(scanner, "_elapsed", side_effect=lambda: now[0]),
            patch.object(ledger, "clear_visit", side_effect=fail_once(ledger.clear_visit)) as clear,
        ):
            scanner._process(image, small)
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert clear.call_count == 1 and scanner.clear_pending and scanner.state == "captured"
            assert ledger.bookmark(book)["visited"]

            now[0] = 4.9
            scanner._process(image, small)
            assert scanner.state == "captured" and not scanner.save_queue

            now[0] = 5.0
            scanner._process(image, small)
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert clear.call_count == 2 and not scanner.clear_pending
        assert "visit" not in ledger.load(book)
        assert scanner.ledger_view["bookmark"]["visited"] is False

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        ledger.ensure_shot(book, "0001", ["L"])
        ledger.record_visit(book, "0001")
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        image = frame(80)
        small = downscale(image)
        now = [0.0]
        scanner.detector = FakeDetector([FakeDecision("captured", True), FakeDecision("captured")])
        with (
            patch.object(scanner, "_elapsed", side_effect=lambda: now[0]),
            patch.object(ledger, "clear_visit", side_effect=fail_once(ledger.clear_visit)) as clear,
        ):
            scanner._process(image, small)
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert clear.call_count == 1 and scanner.clear_pending
            scanner.last_visit = scan.PendingVisit("0001", "0002")
            now[0] = 5.0
            scanner._process(image, small)
            assert scanner.state == "captured" and not scanner.save_queue
            assert scanner.clear_pending is False and clear.call_count == 1
        assert ledger.load(book)["visit"]["shot"] == "0001"


def test_new_capture_clears_visit_even_when_reusing_number():
    for retake in (False, True):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            raw = book / "raw"
            raw.mkdir()
            scan.capture.save_jpeg(frame(80), raw / "0001.jpg")
            ledger.ensure_shot(book, "0001", ["L"])
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
            detector = FakeDetector([
                FakeDecision("captured", True), FakeDecision("same_page", match="0001"),
                FakeDecision("captured", True),
            ])
            latest = "0002" if retake else "0003"

            def frames():
                yield frame(120)
                wait_for_shots(scanner, 1)
                scanner._update_ledger(ledger.ensure_shot(book, "0002", ["L"]))
                yield frame(80)
                with scanner.changed:
                    assert scanner.changed.wait_for(lambda: scanner.visits == ["0001"], timeout=5)
                assert scanner.status()["ledger"]["bookmark"]["visited"]
                if retake:
                    assert scanner.retake() == {"retaken": True, "count": 0}
                yield frame(150)

            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
            assert scanner.error is None, scanner.error
            assert scanner.shots[-1]["file"] == f"{latest}.jpg"
            assert "visit" not in ledger.load(book)
            data = ledger.ensure_shot(book, latest, ["L"])
            assert data["derived"]["bookmark"]["shot"] == latest
            assert not data["derived"]["bookmark"]["visited"]


def test_new_capture_clears_visit_from_previous_session():
    for latest in ("0002", "0003"):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            raw = book / "raw"
            raw.mkdir()
            for name in ("0001", "0002"):
                scan.capture.save_jpeg(frame(80), raw / f"{name}.jpg")
                ledger.ensure_shot(book, name, ["L"])
            ledger.record_visit(book, "0001", latest=latest)
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
            assert scanner.status()["ledger"]["bookmark"]["visited"] == (latest == "0002")
            detector = FakeDetector([FakeDecision("captured", True)])
            scanner.run(nullcontext([frame(120)]), detector, downscale, FakeConfig())
            assert scanner.error is None, scanner.error
            assert scanner.visits == []
            assert "visit" not in ledger.load(book)
            assert not scanner.status()["ledger"]["bookmark"]["visited"]


def test_visit_retries_once_when_missing_shot_is_registered():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        visit = FakeDecision("same_page", match="0001")
        detector = FakeDetector([FakeDecision("captured", True)] * 2 + [visit] * 4)

        def frames():
            yield frame(80)
            yield frame(120)
            yield frame(80)
            with scanner.changed:
                assert scanner.changed.wait_for(lambda: scanner.visit_pending is not None, timeout=5)
            yield frame(80)
            yield frame(80)
            record_visit.assert_called_once_with(book, "0001", session=scanner.session, latest="0002")
            assert not scanner.save_queue
            ledger.ensure_shot(book, "0001", ["L"])
            scanner._update_ledger(ledger.ensure_shot(book, "0002", ["L"]))
            yield frame(80)

        with patch.object(ledger, "record_visit", wraps=ledger.record_visit) as record_visit:
            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
        assert scanner.error is None, scanner.error
        assert record_visit.call_count == 2
        assert scanner.visits == ["0001"] and scanner.visit_pending is None
        assert ledger.bookmark(book)["visited"]


def test_visit_can_be_retried_during_pagenum_shutdown():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        reader = FakePagenumReader((22, 23), (24, 25))
        scanner = scan.Scanner(book, record=False, sound=False, pagenum_reader=reader)
        image = spread()
        detector = FakeDetector([
            FakeDecision("captured", True), FakeDecision("captured", True),
            FakeDecision("same_page", match="0001"),
        ], small_shape=downscale(image).shape)
        release = threading.Event()

        def delayed_read(bands):
            assert release.wait(5)
            return FakePagenumReader.read(reader, bands)

        with patch.object(reader, "read", side_effect=delayed_read):
            try:
                scanner.run(nullcontext([image] * 3), detector, downscale, FakeConfig())
                assert scanner.visit_pending is not None
            finally:
                release.set()
                scanner._close_pagenum()
        assert scanner.error is None, scanner.error
        assert scanner.visits == ["0001"]
        assert ledger.bookmark(book)["shot"] == "0001" and ledger.bookmark(book)["visited"]


def test_failed_and_evicted_features_can_be_requested_again():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.config = FakeConfig()
        scanner.detector = scan.detect.Detector(scanner.config)
        scanner.raw_dir.mkdir()
        data = ledger.record_reading(book, "0065", "L", "capture", ledger.make_reading("ok", text="20"))
        scanner._update_ledger(data)
        assert scanner.feature_queue.popleft() == "0065"
        scanner._load_features(["0065"])
        assert "0065" not in scanner.feature_requested

        features = scan.detect.PageFeatures(np.empty((0, 2)), None)
        for index in range(1, 65):
            name = f"{index:04d}"
            scanner.detector.add_known(name, features)
            scanner.feature_requested.add(name)
        scan.capture.save_jpeg(frame(80), scanner.raw_dir / "0065.jpg")
        scanner._update_ledger(data)
        assert scanner.feature_queue.popleft() == "0065"
        scanner._load_features(["0065"])
        assert "0065" in scanner.feature_requested and "0001" not in scanner.feature_requested

        data = ledger.record_reading(book, "0001", "L", "capture", ledger.make_reading("ok", text="18"))
        scanner._update_ledger(data)
        assert list(scanner.feature_queue) == ["0001"]


def test_retake_saved():
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        raw = scanner.raw_dir
        raw.mkdir()
        (raw / "0003.jpg").write_bytes(b"older scan")
        detector = FakeDetector([FakeDecision("captured", True)] * 3)

        def frames():
            for level in (35, 80):
                yield frame(level)
                wait_for_shots(scanner, 1)
                assert scanner.retake() == {"retaken": True, "count": 0}
                assert scanner.last_shot_name is None
                assert not (raw / "0004.jpg").exists()
            yield frame(140)

        scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
        assert scanner.error is None
        assert detector.undos == 2
        assert (raw / "0003.jpg").read_bytes() == b"older scan"
        archive = raw / "_retake"
        assert abs(float(decode((archive / "0004.jpg").read_bytes()).mean()) - 35) < 1
        backed_up = list(archive.glob("*/0004.jpg"))
        assert len(backed_up) == 1
        assert abs(float(decode(backed_up[0].read_bytes()).mean()) - 80) < 1
        assert abs(float(decode((raw / "0004.jpg").read_bytes()).mean()) - 140) < 1
        assert scanner.summary()["retaken"] == ["0004.jpg", "0004.jpg"]
        assert scanner.status()["shots"] == ["0004.jpg"]
        assert scanner.summary()["record"] is None
        assert not (Path(tmp) / "rec").exists()


def test_retake_discards_visits_to_removed_shot():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.phase = "running"
        scanner.config = FakeConfig()
        scanner.detector = FakeDetector([FakeDecision("captured", True)])
        image = frame(80)
        scanner._process(image, downscale(image))
        scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
        scanner._update_ledger(ledger.ensure_shot(book, "0001", ["L"]))
        visit = scan.PendingVisit("0001", "0002")
        other_visit = scan.PendingVisit("0002", "0002")
        scanner.last_visit = scanner.visit_pending = visit
        scanner.save_queue.extend((visit, other_visit))

        assert scanner.retake() == {"retaken": True, "count": 0}
        assert list(scanner.save_queue) == [other_visit]
        assert scanner.last_visit is None and scanner.visit_pending is None

        with patch.object(ledger, "record_visit", wraps=ledger.record_visit) as record_visit:
            scanner._save_visit(visit)
        record_visit.assert_not_called()
        assert "visit" not in ledger.load(book)


def test_retake_clears_saved_visit():
    for pagenum in (True, False):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            reader = FakePagenumReader((22, 23), (24, 25)) if pagenum else None
            scanner = scan.Scanner(book, record=False, sound=False, pagenum=pagenum, pagenum_reader=reader)
            image = spread()
            detector = FakeDetector([
                FakeDecision("captured", True), FakeDecision("captured", True),
                FakeDecision("same_page", match="0001"),
            ], small_shape=downscale(image).shape)

            def frames():
                yield image
                yield image
                wait_for_shots(scanner, 2)
                if pagenum:
                    with scanner.changed:
                        assert scanner.changed.wait_for(
                            lambda: scanner.ledger is not None and "0002" in scanner.ledger["shots"], timeout=5,
                        )
                else:
                    ledger.ensure_shot(book, "0001", ["L"])
                    scanner._update_ledger(ledger.ensure_shot(book, "0002", ["L"]))

                yield image
                with scanner.changed:
                    assert scanner.changed.wait_for(lambda: scanner.visits == ["0001"], timeout=5)
                assert ledger.load(book)["visit"]["shot"] == "0001"
                assert ledger.bookmark(book)["visited"] is True
                assert scanner.retake() == {"retaken": True, "count": 1}
                assert ledger.load(book)["visit"]["shot"] == "0001"
                assert scanner.retake() == {"retaken": True, "count": 0}

            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
            scanner._close_pagenum()
            assert scanner.error is None, scanner.error
            assert scanner.summary()["retaken"] == ["0002.jpg", "0001.jpg"]
            assert (scanner.raw_dir / "_retake" / "0001.jpg").is_file()
            assert "visit" not in ledger.load(book), pagenum
            bookmark = ledger.bookmark(book)
            assert bookmark["visited"] is False
            assert scanner.status()["ledger"]["bookmark"] == bookmark


def test_retake_does_not_clear_a_newer_visit_to_another_shot():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.phase = "running"
        scanner.config = FakeConfig()
        scanner.detector = FakeDetector([
            *([FakeDecision("captured", True)] * 3), FakeDecision("same_page", match="0001"),
        ])
        image = frame(80)
        small = downscale(image)
        for _ in range(3):
            scanner._process(image, small)
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
        for shot in ("0001", "0002", "0003"):
            ledger.ensure_shot(book, shot, ["L"])
        scanner._update_ledger(ledger.record_visit(book, "0002"))
        visit_at = ledger.load(book)["visit"]["at"]

        scanner._process(image, small)
        assert ledger.load(book)["visit"]["shot"] == "0002"
        assert scanner.retake() == {"retaken": True, "count": 2}
        assert scanner.retake() == {"retaken": True, "count": 1}
        assert scanner.retaken == ["0003.jpg", "0002.jpg"]
        assert list(scanner.save_queue) == [scan.PendingVisit("0001", "0003"), scan.ClearVisit("0002", visit_at)]

        scanner.input_done = True
        scanner._write(scanner.save_queue, lambda items: scanner._save_shots(items, scanner.config))
        assert scanner.error is None, scanner.error
        assert ledger.load(book)["visit"]["shot"] == "0001"
        bookmark = scanner.ledger_view["bookmark"]
        assert bookmark["shot"] == "0001" and bookmark["visited"] is True


def test_retake_clears_visit_when_record_retake_fails():
    class FakeWorker:
        def __init__(self, book):
            self.book = book
            self.shots = []

        def retake(self, shot):
            self.shots.append(shot)
            try:
                ledger.record_retake(self.book, shot)
            except OSError:
                return

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.phase = "running"
        scanner.config = FakeConfig()
        scanner.detector = FakeDetector([FakeDecision("captured", True)])
        image = frame(80)
        scanner._process(image, downscale(image))
        scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
        ledger.ensure_shot(book, "0001", ["L"])
        scanner._update_ledger(ledger.record_visit(book, "0001"))
        visit_at = ledger.load(book)["visit"]["at"]
        worker = FakeWorker(book)
        scanner.pagenum_worker = worker
        with patch.object(ledger, "record_retake", side_effect=OSError("台帳を更新できない")):
            assert scanner.retake() == {"retaken": True, "count": 0}
        assert worker.shots == ["0001"]
        assert ledger.load(book)["visit"]["shot"] == "0001"
        assert list(scanner.save_queue) == [scan.ClearVisit("0001", visit_at)]
        scanner.input_done = True
        scanner._write(scanner.save_queue, lambda items: scanner._save_shots(items, scanner.config))
        assert scanner.error is None, scanner.error
        assert "visit" not in ledger.load(book)
        assert scanner.ledger_view["bookmark"]["visited"] is False

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.phase = "running"
        scanner.config = FakeConfig()
        image = frame(80)
        small = downscale(image)
        scanner.detector = FakeDetector([FakeDecision("captured", True)])
        scanner._process(image, small)
        scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
        ledger.ensure_shot(book, "0001", ["L"])
        scanner._update_ledger(ledger.record_visit(book, "0001"))
        visit_at = ledger.load(book)["visit"]["at"]
        scanner.pagenum_worker = FakeWorker(book)
        now = [0.0]
        clear_visit = ledger.clear_visit

        def fail_once(book_dir, *, shot=None, at=None):
            if clear.call_count == 1:
                raise OSError("一時的に台帳を書けない")
            return clear_visit(book_dir, shot=shot, at=at)

        with (
            patch.object(scanner, "_elapsed", side_effect=lambda: now[0]),
            patch.object(ledger, "record_retake", side_effect=OSError("台帳を更新できない")),
            patch.object(ledger, "clear_visit", side_effect=fail_once) as clear,
        ):
            assert scanner.retake()["retaken"] is True
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert clear.call_count == 1 and scanner.clear_targets == {("0001", visit_at)}
            assert ledger.load(book)["visit"]["shot"] == "0001"
            scanner.detector = FakeDetector([FakeDecision("captured"), FakeDecision("captured")])

            now[0] = 4.9
            scanner._process(image, small)
            assert scanner.state == "captured" and not scanner.save_queue

            now[0] = 5.0
            scanner._process(image, small)
            assert list(scanner.save_queue) == [scan.ClearVisit("0001", visit_at)]
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert clear.call_count == 2 and not scanner.clear_targets
        assert "visit" not in ledger.load(book)

    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, record=False, sound=False, pagenum=False)
        scanner.phase = "running"
        scanner.config = FakeConfig()
        image = frame(80)
        small = downscale(image)
        scanner.detector = FakeDetector([FakeDecision("captured", True), FakeDecision("captured")])
        scanner._process(image, small)
        scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
        ledger.ensure_shot(book, "0001", ["L"])
        ledger.ensure_shot(book, "0002", ["L"])
        scanner._update_ledger(ledger.record_visit(book, "0001"))
        visit_at = ledger.load(book)["visit"]["at"]
        scanner.pagenum_worker = FakeWorker(book)
        now = [0.0]
        with (
            patch.object(scanner, "_elapsed", side_effect=lambda: now[0]),
            patch.object(ledger, "record_retake", side_effect=OSError("台帳を更新できない")),
            patch.object(ledger, "clear_visit", side_effect=OSError("一時的に台帳を書けない")),
        ):
            assert scanner.retake()["retaken"] is True
            assert list(scanner.save_queue) == [scan.ClearVisit("0001", visit_at)]
            scanner._save_shots([scanner.save_queue.popleft()], scanner.config)
            assert scanner.clear_targets == {("0001", visit_at)}
            scanner._update_ledger(ledger.record_visit(book, "0002"))
            assert scanner.clear_targets == set()
            now[0] = 5.0
            scanner._process(image, small)
            assert scanner.state == "captured" and not scanner.save_queue
            assert ledger.load(book)["visit"]["shot"] == "0002"


def test_retake_during_save():
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        detector = FakeDetector([FakeDecision("captured", True)] * 3)
        saving = threading.Event()
        resume = threading.Event()
        save_jpeg = scan.capture.save_jpeg

        def delayed_save(image, path, quality=95):
            if not saving.is_set():
                saving.set()
                assert resume.wait(5)
            return save_jpeg(image, path, quality)

        def frames():
            yield frame(30)
            assert saving.wait(5)
            yield frame(60)
            assert scanner.retake() == {"retaken": True, "count": 0}
            assert scanner.last_shot_name == "0001"
            assert scanner.retake() == {"retaken": True, "count": 0}
            yield frame(90)
            resume.set()

        with patch.object(scan.capture, "save_jpeg", delayed_save):
            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
        assert scanner.error is None
        assert scanner.summary()["retaken"] == ["0002.jpg", "0001.jpg"]
        assert scanner.status()["shots"] == ["0001.jpg"]
        assert detector.undos == 2
        assert [path.name for path in scanner.raw_dir.iterdir()] == ["0001.jpg"]
        image = decode((scanner.raw_dir / "0001.jpg").read_bytes())
        assert abs(float(image.mean()) - 90) < 1


def test_recording_retake():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, sound=False, pagenum=False)
        detector = FakeDetector([FakeDecision("captured", True)] * 2)

        def frames():
            yield frame(30)
            wait_for_shots(scanner, 1)
            assert scanner.retake() == {"retaken": True, "count": 0}
            yield frame(80)

        scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
        assert scanner.error is None and detector.undos == 1
        first, event, second = [row for row in recorded_rows(scanner) if row.get("event") != "quality"]
        assert first["i"] == 1 and first["capture"]
        assert second["i"] == 2 and second["capture"]
        assert event == {"event": "retake", "before_i": second["i"], "t": event["t"]}
        assert first["t"] <= event["t"] <= second["t"]


def test_recording_overflow():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, sound=False, pagenum=False)
        count = scan.RECORD_QUEUE_SIZE + 4
        detector = FakeDetector([FakeDecision("no_book")] * count)
        saving = threading.Event()
        resume = threading.Event()
        save_jpeg = scan.capture.save_jpeg

        def delayed_save(image, path, quality=95):
            if path.name == "000001.jpg":
                saving.set()
                assert resume.wait(5)
            return save_jpeg(image, path, quality)

        def frames():
            yield frame(0)
            assert saving.wait(5)
            for level in range(1, count):
                yield frame(level)
            resume.set()

        with patch.object(scan.capture, "save_jpeg", delayed_save):
            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
        assert scanner.error is None
        result = scanner.summary()
        assert result["frames"] == count
        assert result["record_dropped"] == 3
        log = book / result["record"] / "frames.jsonl"
        assert [json.loads(line)["i"] for line in log.read_text(encoding="utf-8").splitlines()] == [
            1, *range(5, count + 1),
        ]


def test_recording_overflow_preserves_captures():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        scanner = scan.Scanner(book, sound=False, pagenum=False)
        captured = FakeDecision("captured", True)
        ordinary = FakeDecision("settling")
        detector = FakeDetector([ordinary, captured, ordinary, captured, ordinary, captured])
        saving = threading.Event()
        resume = threading.Event()
        save_jpeg = scan.capture.save_jpeg

        def delayed_save(image, path, quality=95):
            if path.name == "000001.jpg":
                saving.set()
                assert resume.wait(5)
            return save_jpeg(image, path, quality)

        def frames():
            yield frame(0)
            assert saving.wait(5)
            for level in range(1, 6):
                yield frame(level)
            resume.set()

        with patch.object(scan, "RECORD_QUEUE_SIZE", 2), patch.object(scan.capture, "save_jpeg", delayed_save):
            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
        assert scanner.error is None
        result = scanner.summary()
        assert result["frames"] == 6 and result["record_dropped"] == 2
        entries = [row for row in recorded_rows(scanner) if "event" not in row]
        assert [entry["i"] for entry in entries] == [1, 2, 4, 6]
        assert [entry["i"] for entry in entries if entry["capture"]] == [2, 4, 6]


def test_scan_lock():
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "example"
        lock = book / "scan.lock"
        with scan.capture.book_lock(book):
            content = lock.read_text(encoding="utf-8")
            metadata = json.loads(content)
            assert metadata["pid"] == os.getpid()
            assert datetime.fromisoformat(metadata["started_at"]).tzinfo is not None
            output = io.StringIO()
            with redirect_stdout(output), patch.object(scan, "make_server") as make_server:
                assert scan.main(["--books-dir", tmp, "--book", "example", "--no-browser"]) == 1
                make_server.assert_not_called()
            summary = json.loads(output.getvalue())
            assert_summary(summary, "scan", book.name, 1)
            error = summary["error"]
            assert error.startswith("この本は別の撮影（scan.py または capture.py）で使用中です（scan.lock）。")
            assert "scan.lock を削除" in error and tmp not in error
            assert json.loads((book / "scan_log.jsonl").read_text(encoding="utf-8")) == summary
            assert summary["shots"] == []
            assert lock.read_text(encoding="utf-8") == content
        assert not lock.exists()

        for interruption in (RuntimeError, KeyboardInterrupt):
            try:
                with scan.capture.book_lock(book):
                    raise interruption
            except interruption:
                pass
            assert not lock.exists()


def test_shot_does_not_overwrite():
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        detector = FakeDetector([FakeDecision("captured", True)] * 2)
        collision = scanner.raw_dir / "0001.jpg"
        existing_image = scan.jpeg_bytes(frame(120), 95)
        publish = scan.capture.publish_no_overwrite
        save_jpeg = scan.capture.save_jpeg
        saving = threading.Event()
        resume = threading.Event()
        attempted = []

        def delayed_save(image, path, quality=95):
            if not saving.is_set():
                saving.set()
                assert resume.wait(5)
            return save_jpeg(image, path, quality)

        def frames():
            try:
                yield frame(30)
                assert saving.wait(5)
                yield frame(80)
                with scanner.changed:
                    assert scanner.changed.wait_for(lambda: 2 in scanner.pending, timeout=5)
            finally:
                resume.set()

        def publish_with_collision(temporary, destination):
            attempted.append(destination.name)
            if len(attempted) == 1:
                assert destination == collision
                with destination.open("xb") as image:
                    image.write(existing_image)
            publish(temporary, destination)

        with (
            patch.object(scan.capture, "publish_no_overwrite", publish_with_collision),
            patch.object(scan.capture, "save_jpeg", delayed_save),
        ):
            scanner.run(nullcontext(frames()), detector, downscale, FakeConfig())
        assert scanner.error is None and collision.read_bytes() == existing_image
        assert attempted == ["0001.jpg", "0002.jpg", "0003.jpg"]
        result = scanner.summary()
        assert [shot["file"] for shot in result["shots"]] == ["0002.jpg", "0003.jpg"]
        assert scanner.last_shot_name == "0003"
        assert detector.rebindings == [("0002", "0003"), ("0001", "0002")]
        assert any("0001.jpg" in note and "0002.jpg" in note for note in result["warnings"])
        for filename, level in [("0002.jpg", 30), ("0003.jpg", 80)]:
            assert abs(float(decode((scanner.raw_dir / filename).read_bytes()).mean()) - level) < 1


def test_scan_page_hides_ledger():
    html = scan.PAGE_HTML
    poll = html.split("async function poll()", 1)[1].split("async function action", 1)[0]
    assert 'id="ledger"' not in html and 'id="ledger-unavailable"' not in html
    assert "#ledger" not in html and "status.ledger" not in poll
    assert "status.attention.map" in poll
    assert "previousAttentionCounts" not in html and "playTone(600" not in html


def test_make_detector_by_mode() -> None:
    config = scan.detect.Config(ledger_candidates=6)
    detector, used = scan.make_detector(config, "batch")
    assert used.ledger_candidates == 0 and detector.config.ledger_candidates == 0
    assert used.improve_max == 0 and detector.config.improve_max == 0
    assert detector.improve is False
    assert config.ledger_candidates == 6
    detector, used = scan.make_detector(config, "reading")
    assert used is config and detector.config.ledger_candidates == 6 and used.improve_max == 30
    assert detector.improve is True


def test_http():
    with tempfile.TemporaryDirectory() as tmp:
        scanner = scan.Scanner(Path(tmp), record=False, sound=False, pagenum=False)
        streaming = threading.Event()
        detector = FakeDetector([FakeDecision("captured", True, features={"sharpness": 2.0})])

        def frames():
            yield frame(120)
            assert streaming.wait(5)

        reader = threading.Thread(
            target=scanner.run, args=(nullcontext(frames()), detector, downscale, FakeConfig()),
        )
        with scan.make_server(scanner, 0) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()

            def request(method, path, **headers):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request(method, path, headers=headers)
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()

            try:
                assert request("GET", "/api/status", Host=f"wrong.test:{server.server_port}")[0] == 403
                assert request("POST", "/api/stop")[0] == 403
                assert request("POST", "/api/retake", **{"X-Scan-Token": "wrong"})[0] == 403
                assert request("GET", "/preview.jpg")[0] == 503
                assert request("GET", "/thumb/abc.jpg")[0] == 404
                code, body = request("GET", "/", Host=f"localhost:{server.server_port}")
                assert code == 200
                html = body.decode("utf-8")
                assert '<body data-mode="reading">' in html
                assert "本を内側に動かしてください" in html and "照明が暗すぎます" in html
                assert "続けるときは本をカメラの下に置いてください" in html
                warning_labels = html.split("const warningLabels = {", 1)[1].split("};", 1)[0]
                assert 'edge: "本が画面の端にかかっています"' in warning_labels
                assert 'blur: "直前のページがぼけています。撮り直してください"' in warning_labels
                assert "撮影状態を確認できません（再試行中）" in html
                poll = html.split("async function poll()", 1)[1].split("async function action", 1)[0]
                failure = poll.split("} catch {", 1)[1].split("} finally {", 1)[0]
                assert "let pollFailures = 0;" in html
                assert "pollFailures = 0;" in poll.split("} catch {", 1)[0]
                assert "pollFailures += 1;" in failure
                assert "pollFailures >= 5" in failure
                assert (
                    "撮影状態を確認できません。撮影が終了した可能性があります。"
                    "ターミナルを確認してください（再試行中）"
                ) in failure
                assert "finish()" not in failure
                assert "setTimeout(poll, delay)" in poll
                token_match = re.search(rb'const token = "([A-Za-z0-9_-]+)";', body)
                assert token_match is not None
                token = token_match[1].decode("ascii")
                code, body = request("GET", "/api/status")
                assert code == 200
                assert json.loads(body) == {
                    "mode": "reading", "attention": [], "attention_counts": {}, "improvements": 0,
                    "phase": "starting", "state": None, "warnings": [], "count": 0, "shots": [],
                    "blurry": [], "fps": 0.0, "features": {}, "elapsed_s": 0.0,
                    "ledger": {
                        "messages": [], "missing": [], "duplicates": [], "mismatches": [],
                        "skipped": [], "skipped_messages": [], "read_ranges": [], "bookmark": None, "sessions": [],
                        "pending": 0, "unavailable": None,
                    },
                }

                reader.start()
                wait_for_shots(scanner, 1)
                code, body = request("GET", "/api/status")
                assert code == 200
                status = json.loads(body)
                assert status["phase"] == "running" and status["state"] == "captured"
                assert status["count"] == 1 and status["shots"] == ["0001.jpg"]
                assert status["warnings"] == [] and status["blurry"] == ["0001.jpg"]
                assert status["features"] == {
                    "sharpness": 2.0, "hand_frac": 0.0, "book_fill": 1.0, "book_sides": 0.0,
                }
                code, body = request("GET", "/preview.jpg?v=1")
                assert code == 200 and decode(body).shape == (8, 10, 3)
                code, body = request("GET", "/thumb/0001.jpg")
                assert code == 200 and decode(body).shape[1] == 240

                code, body = request("POST", "/api/retake", **{"X-Scan-Token": token})
                assert code == 200 and json.loads(body) == {"retaken": True, "count": 0}
                code, body = request("GET", "/api/status")
                assert code == 200
                status = json.loads(body)
                assert status["warnings"] == [] and status["blurry"] == []
                assert request("GET", "/thumb/0001.jpg")[0] == 404
                code, body = request("POST", "/api/stop", **{"X-Scan-Token": token})
                assert code == 200 and json.loads(body) == {"phase": "stopping"}
                assert scanner.stop_event.is_set()
                assert scanner.summary()["stopped_by"] == "button"
            finally:
                streaming.set()
                if reader.ident is not None:
                    reader.join(5)
                server.shutdown()
                thread.join()
        assert scanner.done.is_set() and scanner.error is None


def test_cli_invalid_book_exits():
    script = Path(__file__).resolve().with_name("scan.py")
    result = subprocess.run(
        [sys.executable, str(script), "--book", "a b"],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 2 and result.stderr == ""
    assert_summary(json.loads(result.stdout), "scan", None, 2)


def test_terminate_flushes_output():
    script_dir = Path(__file__).resolve().parent
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import scan\n"
        "print('terminating')\n"
        "scan._terminate(3)\n"
    )
    result = subprocess.run(
        [sys.executable, "-E", "-B", "-c", code, str(script_dir)],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 3, result.stderr
    assert result.stdout == "terminating\n"


if __name__ == "__main__":
    test_pagenum_gap()
    test_pagenum_does_not_delay_capture()
    test_pagenum_unavailable()
    test_pagenum_unread_at_stop()
    test_pagenum_retake_saved()
    test_capture_and_recording()
    test_blurry_shots()
    test_modes()
    test_attention()
    test_replace_with_better_candidate()
    test_replace_previous_shot()
    test_candidate_of_another_spread_is_not_used()
    test_candidate_check_reads_earlier_session_shot()
    test_previous_shot_keeps_retry_interval_without_replacement()
    test_loaded_blurry_shot_uses_short_retry_interval()
    test_replace_keeps_original_during_failed_retries()
    test_retake_discards_candidates()
    test_visits_and_ledger_candidates()
    test_ledger_candidates_keep_a_previous_shot_outside_the_recent_window()
    test_batch_does_not_use_ledger_candidates()
    test_resume_waits_for_initial_features()
    test_resume_proceeds_when_initial_features_are_late()
    test_initial_feature_read_failure_is_retried_once()
    test_stale_targeted_clear_keeps_newer_visit()
    test_batch_never_creates_visits()
    test_resume_does_not_visit_newest_saved_shot()
    test_small_cache_is_bounded_and_skipped_in_batch()
    test_batch_same_page_never_queues_clear_but_new_shot_clears()
    test_visit_waiting_for_registration_is_reported_in_the_summary()
    test_visit_registered_after_final_drain_is_reported()
    test_stop_retries_pending_clears_once()
    test_batch_does_not_wait_for_features()
    test_batch_does_not_replace_with_candidates()
    test_ledger_update_reads_newer_visit()
    test_ledger_update_retries_after_load_failure()
    test_ledger_update_keeps_published_visit_after_load_failures()
    test_ledger_update_uses_fallback_when_nothing_is_published()
    test_visit_only_when_match_differs_from_last_shot()
    test_return_to_last_shot_clears_visit_after_delayed_registration()
    test_return_to_last_shot_retries_failed_clear_after_five_seconds()
    test_failed_clear_retries_while_captured()
    test_new_capture_clears_visit_even_when_reusing_number()
    test_new_capture_clears_visit_from_previous_session()
    test_visit_retries_once_when_missing_shot_is_registered()
    test_visit_can_be_retried_during_pagenum_shutdown()
    test_failed_and_evicted_features_can_be_requested_again()
    test_retake_saved()
    test_retake_discards_visits_to_removed_shot()
    test_retake_clears_saved_visit()
    test_retake_does_not_clear_a_newer_visit_to_another_shot()
    test_retake_clears_visit_when_record_retake_fails()
    test_retake_during_save()
    test_recording_retake()
    test_recording_overflow()
    test_recording_overflow_preserves_captures()
    test_scan_lock()
    test_shot_does_not_overwrite()
    test_scan_page_hides_ledger()
    test_make_detector_by_mode()
    test_http()
    test_cli_invalid_book_exits()
    test_terminate_flushes_output()
    print("OK")
