# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "cv2-enumerate-cameras",
# ]
# ///
import errno
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import capture  # noqa: E402
from test_cli import assert_summary
import cv2  # noqa: E402
import numpy as np  # noqa: E402


def test_is_settled() -> None:
    assert capture.is_settled([1.0] * 7) is False
    assert capture.is_settled([1.0] * 8) is False
    assert capture.is_settled([19.9] + [20.0] * 7) is False
    assert capture.is_settled([20.0, 20.9] * 4) is True
    assert capture.is_settled([20.0, 21.0] * 4) is False
    assert capture.is_settled([0.0, 100.0] + [50.0] * 8) is True


def test_next_index() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp)
        assert capture.next_index(raw) == 1
        for name in ("0001.jpg", "0007.jpg", "abc.jpg", "12.jpg", "0003.png"):
            (raw / name).write_bytes(b"")
        assert capture.next_index(raw) == 8


def test_save_jpeg() -> None:
    image = np.zeros((8, 10, 3), dtype=np.uint8)
    image[:, :] = (10, 20, 30)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "画像" / "ページ.jpg"
        size = capture.save_jpeg(image, path)
        assert size == path.stat().st_size
        decoded = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
        assert decoded is not None
        assert decoded.shape[:2] == image.shape[:2]


def test_publish_no_overwrite() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        temporary = Path(tmp) / "shot.tmp"
        destination = Path(tmp) / "0001.jpg"
        temporary.write_bytes(b"new image")
        destination.write_bytes(b"existing image")

        try:
            capture.publish_no_overwrite(temporary, destination)
        except FileExistsError:
            pass
        else:
            raise AssertionError("expected FileExistsError")
        assert destination.read_bytes() == b"existing image"
        assert temporary.read_bytes() == b"new image"

        destination.unlink()
        capture.publish_no_overwrite(temporary, destination)
        assert destination.read_bytes() == b"new image"
        assert not temporary.exists()


def test_publish_no_overwrite_without_hard_links() -> None:
    def fail_copy(source, output):
        output.write(source.read(3))
        raise OSError(errno.ENOSPC, "no space left")

    with tempfile.TemporaryDirectory() as tmp, patch.object(
        capture.os, "link", side_effect=OSError(errno.EPERM, "hard links unavailable")
    ):
        temporary = Path(tmp) / "shot.tmp"
        destination = Path(tmp) / "0001.jpg"
        temporary.write_bytes(b"new image")

        capture.publish_no_overwrite(temporary, destination)
        assert destination.read_bytes() == b"new image"
        assert not temporary.exists()

        temporary.write_bytes(b"another image")
        try:
            capture.publish_no_overwrite(temporary, destination)
        except FileExistsError:
            pass
        else:
            raise AssertionError("expected FileExistsError")
        assert destination.read_bytes() == b"new image"
        assert temporary.read_bytes() == b"another image"

        destination.unlink()
        with patch.object(capture.shutil, "copyfileobj", side_effect=fail_copy):
            try:
                capture.publish_no_overwrite(temporary, destination)
            except OSError as exc:
                assert exc.errno == errno.ENOSPC
            else:
                raise AssertionError("expected OSError")
        assert not destination.exists()
        assert temporary.read_bytes() == b"another image"


def test_capture_refuses_locked_book() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "example"
        output = io.StringIO()
        with capture.book_lock(book), redirect_stdout(output), patch.object(capture, "Camera") as camera:
            assert capture.main(["--books-dir", tmp, "--book", "example"]) == 1
            camera.assert_not_called()
            assert not (book / "raw").exists()
        summary = json.loads(output.getvalue())
        assert_summary(summary, "capture", book.name, 1)
        error = summary["error"]
        assert "scan.py または capture.py" in error
        assert "scan.lock を削除" in error and tmp not in error
        assert json.loads((book / "capture_log.jsonl").read_text(encoding="utf-8")) == summary
        assert summary["shots"] == []


if __name__ == "__main__":
    test_is_settled()
    test_next_index()
    test_save_jpeg()
    test_publish_no_overwrite()
    test_publish_no_overwrite_without_hard_links()
    test_capture_refuses_locked_book()
    print("OK")
