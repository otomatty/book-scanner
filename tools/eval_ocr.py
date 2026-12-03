# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""ページ画像を認識し、Haiku の書き起こしを参照に補正方式を評価する。"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from statistics import fmean, median

NAME_RE = re.compile(r"[0-9A-Za-z_-]+")
PAGE_ID_RE = re.compile(r"[0-9]{4}[LR]?")
CER_THRESHOLD = Decimal("0.005")


class EvalError(Exception):
    """標準エラーに出せる評価エラー。"""


def normalize(text: str) -> str:
    lines = unicodedata.normalize("NFKC", text).splitlines()
    kept = "".join(line for line in lines if line.strip() != "[図]")
    return "".join(kept.replace("$", "").split())


def edit_distance(left: str, right: str) -> int:
    if left == right:
        return 0
    if len(left) < len(right):
        left, right = right, left
    # 挿入・削除・置換の最小コストを、直前と現在の行だけで求める。
    previous = list(range(len(right) + 1))
    for row, left_char in enumerate(left, start=1):
        current = [row]
        for column, right_char in enumerate(right, start=1):
            current.append(min(
                previous[column] + 1,
                current[column - 1] + 1,
                previous[column - 1] + (left_char != right_char),
            ))
        previous = current
    return previous[-1]


def score_page(reference: str, text: str, confidences: Sequence[float]) -> dict | None:
    ref = normalize(reference)
    if not ref:
        return None
    ocr = normalize(text)
    distance = edit_distance(ref, ocr)
    return {
        "cer": distance / len(ref),
        "distance": distance,
        "ref_chars": len(ref),
        "ocr_chars": len(ocr),
        "lines": len(confidences),
        "mean_confidence": fmean(confidences) if confidences else None,
    }


def read_ndlocr_json(path: Path) -> tuple[str, list[float]]:
    contents = json.loads(path.read_text(encoding="utf-8-sig"))["contents"]
    if not isinstance(contents, list) or any(not isinstance(block, list) for block in contents):
        raise ValueError("NDLOCR-Lite のブロックの形式が不正です")
    texts: list[str] = []
    confidences: list[float] = []
    for block in contents:
        for line in block:
            text, confidence = line["text"], line["confidence"]
            if not isinstance(text, str) or not is_finite_number(confidence):
                raise ValueError("NDLOCR-Lite の行の形式が不正です")
            texts.append(text)
            confidences.append(confidence)
    return "\n".join(texts), confidences


def is_finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def aggregate(
    pages: dict[str, dict], confidences: Sequence[float], ndlocr_seconds: float, image_count: int,
) -> dict:
    ref_chars = sum(page["ref_chars"] for page in pages.values())
    distance = sum(page["distance"] for page in pages.values())
    return {
        "cer_total": distance / ref_chars if ref_chars else None,
        "cer_median": median(page["cer"] for page in pages.values()) if pages else None,
        "mean_confidence": fmean(confidences) if confidences else None,
        "pages": len(pages),
        "ndlocr_seconds": ndlocr_seconds,
        "seconds_per_page": ndlocr_seconds / image_count if image_count else None,
    }


def compare_baseline(summary: dict, baseline: dict) -> None:
    total = baseline["overall"]["cer_total"]
    baseline_pages = baseline["pages"]
    if (total is not None and not is_finite_number(total)) or not isinstance(baseline_pages, dict):
        raise ValueError("基準の集計形式が不正です")
    deltas = []
    for page_id, page in summary["pages"].items():
        if page_id not in baseline_pages:
            continue
        base_cer = baseline_pages[page_id]["cer"]
        if not is_finite_number(base_cer):
            raise ValueError("基準の CER が不正です")
        # 小数の境界値を、浮動小数点数の引き算による丸めで超えないようにする。
        delta = Decimal(str(page["cer"])) - Decimal(str(base_cer))
        page["delta_cer"] = float(delta)
        deltas.append((page_id, delta))
    worst = sorted(deltas, key=lambda item: (-item[1], item[0]))[:5]
    summary["overall"].update({
        "baseline_cer_total": total,
        "improved": sum(delta < -CER_THRESHOLD for _, delta in deltas),
        "worsened": sum(delta > CER_THRESHOLD for _, delta in deltas),
        "worst": [{"page_id": page_id, "delta_cer": float(delta)} for page_id, delta in worst],
    })


def resolve_books_dir(arg: str | None) -> Path:
    return Path(arg or os.environ.get("BOOK_SCAN_DIR") or "books")


def parse_pages(spec: str) -> set[int]:
    numbers = set()
    for part in spec.split(","):
        match = re.fullmatch(r"([0-9]{1,4})(?:\s*-\s*([0-9]{1,4}))?", part.strip())
        if match is None:
            raise EvalError("--pages は 1-5,8 のように指定してください")
        start = int(match[1])
        end = int(match[2]) if match[2] is not None else start
        if start > end:
            raise EvalError("--pages の範囲は小さい番号から指定してください")
        numbers.update(range(start, end + 1))
    return numbers


def select_images(directory: Path, numbers: set[int] | None) -> dict[str, Path]:
    images = {}
    for path in sorted(directory.iterdir()):
        if path.suffix not in (".jpg", ".png") or not PAGE_ID_RE.fullmatch(path.stem):
            continue
        if (numbers is None or int(path.stem[:4]) in numbers) and path.is_file():
            # 同じページ ID では、並べ替えで後に来る PNG を使う。
            images[path.stem] = path
    return images


def run_ndlocr(source: Path, output: Path) -> None:
    try:
        subprocess.run(
            [
                "uvx", "--from", "ndlocr-lite", "ndlocr-lite",
                "--sourcedir", str(source), "--output", str(output),
            ],
            capture_output=True,
            check=True,
        )
    except OSError as exc:
        raise EvalError("NDLOCR-Lite を起動できませんでした") from exc
    except subprocess.CalledProcessError as exc:
        raise EvalError(f"NDLOCR-Lite が終了コード {exc.returncode} で失敗しました") from exc


def collect_results(
    book: Path, page_ids: Sequence[str], output: Path, seconds: float,
) -> tuple[dict, dict[str, str]]:
    pages = {}
    no_reference = []
    failed = []
    all_confidences = []
    texts = {}
    for page_id in page_ids:
        reference_path = book / "gt" / "draft" / f"{page_id}.haiku.txt"
        has_reference = reference_path.is_file()
        if not has_reference:
            no_reference.append(page_id)
        json_path = output / f"{page_id}.json"
        if not json_path.is_file():
            failed.append(page_id)
            continue
        try:
            text, confidences = read_ndlocr_json(json_path)
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            raise EvalError(f"{page_id}.json の OCR 結果を読めませんでした") from exc
        texts[page_id] = text
        all_confidences.extend(confidences)
        if has_reference:
            try:
                reference = reference_path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError) as exc:
                raise EvalError(f"gt/draft/{reference_path.name} を読めませんでした") from exc
            score = score_page(reference, text, confidences)
            if score is not None:
                pages[page_id] = score
    return {
        "overall": aggregate(pages, all_confidences, seconds, len(page_ids)),
        "pages": pages,
        "no_reference": no_reference,
        "failed": failed,
    }, texts


def evaluate(args: argparse.Namespace, recognize: Callable[[Path, Path], None]) -> dict:
    book = resolve_books_dir(args.books_dir) / args.book
    numbers = parse_pages(args.pages) if args.pages is not None else None
    try:
        images = select_images(Path(args.pages_dir), numbers)
    except OSError as exc:
        raise EvalError("--pages-dir の画像フォルダを読めませんでした") from exc
    if not images:
        raise EvalError("--pages-dir に対象のページ画像がありません")

    variant_dir = book / "eval" / args.variant
    with tempfile.TemporaryDirectory() as tmp:
        source, output = Path(tmp) / "in", Path(tmp) / "out"
        source.mkdir()
        output.mkdir()
        for path in images.values():
            try:
                shutil.copyfile(path, source / path.name)
            except OSError as exc:
                raise EvalError(f"--pages-dir の {path.name} をコピーできませんでした") from exc
        started = time.perf_counter()
        recognize(source, output)
        seconds = time.perf_counter() - started
        summary, texts = collect_results(book, list(images), output, seconds)

        if args.baseline is not None:
            relative = Path("eval") / args.baseline / "summary.json"
            try:
                baseline = json.loads((book / relative).read_text(encoding="utf-8-sig"))
                compare_baseline(summary, baseline)
            except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                name = relative.as_posix()
                raise EvalError(f"基準の {name} を読めませんでした") from exc

        ocr_dir = variant_dir / "ocr"
        try:
            ocr_dir.mkdir(parents=True, exist_ok=True)
            for page_id, text in texts.items():
                name = f"{page_id}.json"
                shutil.copyfile(output / name, ocr_dir / name)
                (ocr_dir / f"{page_id}.txt").write_text(text, encoding="utf-8", newline="\n")
            # 集計を書き終えてから、同じファイルシステム上で公開する。
            with tempfile.TemporaryDirectory(dir=variant_dir) as stage:
                staged_summary = Path(stage) / "summary.json"
                staged_summary.write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8",
                )
                staged_summary.replace(variant_dir / "summary.json")
        except (OSError, ValueError) as exc:
            raise EvalError(f"eval/{args.variant} に評価結果を保存できませんでした") from exc
    return summary["overall"]


class EvalArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse のメッセージには入力したパスが含まれる場合がある。
        raise EvalError("引数の指定が不正です。使い方は --help で確認できます")


def main(
    argv: list[str] | None = None, *, recognize: Callable[[Path, Path], None] = run_ndlocr,
) -> int:
    parser = EvalArgumentParser(description="Haiku の書き起こしを参照に OCR の結果を評価する")
    parser.add_argument("--book", required=True, help="本の ID")
    parser.add_argument("--variant", required=True, help="比較する補正方式の名前")
    parser.add_argument("--pages-dir", required=True, help="ページ画像フォルダ")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR または ./books）")
    parser.add_argument("--pages", help="撮影番号で絞り込む（例 1-5,8）")
    parser.add_argument("--baseline", help="基準にする補正方式の名前")
    try:
        args = parser.parse_args(argv)
        for option in ("book", "variant", "baseline"):
            value = getattr(args, option)
            if value is not None and not NAME_RE.fullmatch(value):
                raise EvalError(f"--{option} には英数字、ハイフン、アンダースコアだけ使えます")
        overall = evaluate(args, recognize)
    except EvalError as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError:
        print("評価に必要なファイルを読み書きできませんでした", file=sys.stderr)
        return 1
    print(json.dumps(overall, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
