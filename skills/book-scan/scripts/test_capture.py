# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "cv2-enumerate-cameras",
# ]
# ///
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import capture  # noqa: E402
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


if __name__ == "__main__":
    test_is_settled()
    test_next_index()
    test_save_jpeg()
    print("OK")
