# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""一時フォルダと合成 OCR 出力で評価スクリプトを確認する。"""
import json
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from statistics import fmean

sys.dont_write_bytecode = True

from eval_ocr import collect_results, compare_baseline, main, normalize, read_ndlocr_json, score_page


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_normalize() -> None:
    assert normalize(" ＡＢＣ１２８\n　［図］ \r\n $ｘ $\t日　本文 \u2003") == "ABC128x日本文"
    assert normalize("前[図]後\n[図]に続く文字") == "前[図]後[図]に続く文字"


def test_cer() -> None:
    assert score_page("ＡＢＣＤ", "AB CD", [0.9])["cer"] == 0
    assert score_page("ABCD", "ABXD", [0.8]) == {
        "cer": 0.25,
        "distance": 1,
        "ref_chars": 4,
        "ocr_chars": 4,
        "lines": 1,
        "mean_confidence": 0.8,
    }
    assert score_page(" \n[図]\n$", "認識された本文", [0.8]) is None
    assert score_page("Ａ", "", [])["mean_confidence"] is None
    assert score_page("ABCD", "ACD", [0.8])["distance"] == 1
    assert score_page("ABCD", "ABXCD", [0.8])["distance"] == 1


def test_read_ndlocr_json() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "0001.json"
        write_json(path, {"contents": [
            [{"text": "一行目", "confidence": 0.75}, {"text": "二行目", "confidence": 0.5}],
            [{"text": "三行目", "confidence": 1.0}],
        ]})
        text, confidences = read_ndlocr_json(path)
        assert text == "一行目\n二行目\n三行目"
        assert confidences == [0.75, 0.5, 1.0]
        assert fmean(confidences) == 0.75
        assert score_page(text, text, confidences)["mean_confidence"] == 0.75


def test_aggregate() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "test_book"
        draft = book / "gt" / "draft"
        draft.mkdir(parents=True)
        output = Path(tmp) / "out"
        output.mkdir()
        for page_id, reference in {"0001": "ABCD", "0002": "ABCDEFGH", "0004": "[図]"}.items():
            (draft / f"{page_id}.haiku.txt").write_text(reference, encoding="utf-8")
        for page_id, lines in {
            "0001": [("ABXD", 0.5)],
            "0002": [("AYC", 0.75), ("DEZGQ", 1.0)],
            "0003": [("参照なし", 0.25)],
            "0004": [],
        }.items():
            write_json(output / f"{page_id}.json", {"contents": [
                [{"text": text, "confidence": confidence} for text, confidence in lines],
            ]})
        summary, _ = collect_results(book, ["0001", "0002", "0003", "0004", "0005"], output, 10.0)
        assert summary["no_reference"] == ["0003", "0005"]
        assert summary["failed"] == ["0005"]
        assert set(summary["pages"]) == {"0001", "0002"}
        assert summary["overall"] == {
            "cer_total": 4 / 12,
            "cer_median": (1 / 4 + 3 / 8) / 2,
            "mean_confidence": 0.625,
            "pages": 2,
            "ndlocr_seconds": 10.0,
            "seconds_per_page": 2.0,
        }


def test_baseline() -> None:
    current = {"overall": {}, "pages": {
        "0001": {"cer": 0.01}, "0002": {"cer": 0.03}, "0003": {"cer": 0.2},
        "0004": {"cer": 0.105}, "0005": {"cer": 0.095}, "0006": {"cer": 0.1},
        "0007": {"cer": 0.9},
    }}
    baseline = {"overall": {"cer_total": 0.1}, "pages": {
        "0001": {"cer": 0.04}, "0002": {"cer": 0.01},
        **{page_id: {"cer": 0.1} for page_id in ("0003", "0004", "0005", "0006", "0008")},
    }}
    compare_baseline(current, baseline)
    assert current["pages"]["0001"]["delta_cer"] == -0.03
    assert current["pages"]["0002"]["delta_cer"] == 0.02
    assert "delta_cer" not in current["pages"]["0007"]
    assert current["overall"] == {
        "baseline_cer_total": 0.1,
        "improved": 1,
        "worsened": 2,
        "worst": [
            {"page_id": page_id, "delta_cer": delta}
            for page_id, delta in [
                ("0003", 0.1), ("0002", 0.02), ("0004", 0.005), ("0006", 0), ("0005", -0.005),
            ]
        ],
    }


def test_end_to_end() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        books_dir = root / "book_collection"
        book = books_dir / "test_book"
        draft = book / "gt" / "draft"
        draft.mkdir(parents=True)
        pages_dir = root / "images"
        pages_dir.mkdir()
        for name in ("0001L.png", "0001L.jpg", "0001R.jpg", "0003.png", "0008.jpg", "0001X.png"):
            (pages_dir / name).write_bytes(name.encode("ascii"))
        reference = "非公開の参照本文"
        ocr_text = "非公開の認識本文"
        (draft / "0001L.haiku.txt").write_text(reference, encoding="utf-8")
        (draft / "0008.haiku.txt").write_text("[図]", encoding="utf-8")
        baseline_dir = book / "eval" / "base"
        baseline_dir.mkdir(parents=True)
        write_json(baseline_dir / "summary.json", {
            "overall": {"cer_total": 0.5}, "pages": {"0001L": {"cer": 0.5}},
        })
        payload = {"contents": [[{"text": ocr_text, "confidence": 0.8}]]}
        calls = []

        def recognize(source: Path, output: Path) -> None:
            calls.append(source)
            assert source != pages_dir
            assert {path.name for path in source.iterdir()} == {"0001L.png", "0001R.jpg", "0008.jpg"}
            assert (source / "0001L.png").read_bytes() == b"0001L.png"
            write_json(output / "0001L.json", payload)
            write_json(output / "0008.json", {"contents": []})

        argv = [
            "--book", "test_book", "--variant", "corrected", "--pages-dir", str(pages_dir),
            "--books-dir", str(books_dir), "--pages", "1-2,8", "--baseline", "base",
        ]
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(argv, recognize=recognize)
        assert status == 0
        assert len(calls) == 1
        assert stderr.getvalue() == ""
        variant = book / "eval" / "corrected"
        summary = json.loads((variant / "summary.json").read_text(encoding="utf-8"))
        assert json.loads(stdout.getvalue()) == summary["overall"]
        assert ocr_text not in stdout.getvalue() and reference not in stdout.getvalue()
        assert summary["no_reference"] == ["0001R"]
        assert summary["failed"] == ["0001R"]
        assert set(summary["pages"]) == {"0001L"}
        assert summary["overall"]["cer_total"] == 2 / len(reference)
        assert summary["overall"]["baseline_cer_total"] == 0.5
        assert summary["overall"]["improved"] == 1
        assert (variant / "ocr" / "0001L.txt").read_text(encoding="utf-8") == ocr_text
        assert json.loads((variant / "ocr" / "0001L.json").read_text(encoding="utf-8")) == payload

        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(["--unexpected", str(root)], recognize=recognize)
        assert status == 1
        assert len(calls) == 1
        assert stdout.getvalue() == ""
        assert stderr.getvalue().splitlines() == ["引数の指定が不正です。使い方は --help で確認できます"]


if __name__ == "__main__":
    test_normalize()
    test_cer()
    test_read_ndlocr_json()
    test_aggregate()
    test_baseline()
    test_end_to_end()
    print("OK")
