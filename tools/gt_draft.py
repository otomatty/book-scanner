# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""撮影画像から正解テキストの下書きを作る。

ページの切り出し、NDLOCR-Lite、Claude Haiku の結果を books/<id>/gt/ に置く。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import anthropic
import cv2
import numpy as np

BOOK_ID_RE = re.compile(r"[0-9A-Za-z_-]+")
PAGE_JPEG_QUALITY = 92
HAIKU_JPEG_QUALITY = 90
# 調査日時点（2026-11-27、TASKS.md 4.6）。プロンプトが 10 万トークン以下の料金。
HAIKU_USD_PER_MTOK_IN = 0.10
HAIKU_USD_PER_MTOK_OUT = 0.50
SYSTEM_PROMPT = """\
この画像は書籍の 1 ページ。印刷されている文字を、そのまま書き起こす。
紙面の読む順に、印刷の 1 行を 1 行として書く。見出し、本文、キャプション、注、柱（ページ上部の章名など）、ページ番号も含める。
数式は LaTeX で書く（文中は $...$、独立した式は $$...$$ を 1 行に）。
コードは空白と記号を紙面どおりに書く。
表は 1 行を 1 行とし、セルをタブで区切る。
図や写真の中の文字は書かず、図の位置に [図] とだけ書く。
読めない文字は 〓 にする。推測で補わない。誤植や表記の揺れも直さず、そのまま書く。
前置き、説明、マークダウンの装飾（見出しの # やコードの囲み）を付けず、書き起こしだけを出力する。
"""
NO_KEY_NOTE = "API キーがないため Haiku の下書きを飛ばした"
LOCAL_FAIL_NOTE = "NDLOCR-Lite を実行できなかったため、ローカルの下書きを作れませんでした"


def find_page_regions(img: np.ndarray) -> dict:
    """紙の範囲と、見開きならのどを、元の解像度の座標で返す。"""
    gray = _to_gray(img)
    height, width = gray.shape[:2]
    small_w = max(1, width // 8)
    small_h = max(1, height // 8)
    small = cv2.resize(gray, (small_w, small_h), interpolation=cv2.INTER_AREA)
    _, binary = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    # ponytail: 核は短辺の約 1/15。これより広いのどや行間は 1 枚の紙にまとまらない。核を広げる。
    kernel_size = max(5, min(small_w, small_h) // 15)
    if kernel_size % 2 == 0:
        kernel_size += 1
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_size, kernel_size))
    closed = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel)
    count, _, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
    if count <= 1:
        left = top = 0
        box_w, box_h = small_w, small_h
    else:
        index = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        left = int(stats[index, cv2.CC_STAT_LEFT])
        top = int(stats[index, cv2.CC_STAT_TOP])
        box_w = int(stats[index, cv2.CC_STAT_WIDTH])
        box_h = int(stats[index, cv2.CC_STAT_HEIGHT])
    x0 = int(np.floor(left * width / small_w))
    y0 = int(np.floor(top * height / small_h))
    x1 = int(np.ceil((left + box_w) * width / small_w))
    y1 = int(np.ceil((top + box_h) * height / small_h))
    x0 = min(max(0, x0), width)
    y0 = min(max(0, y0), height)
    x1 = min(max(x0, x1), width)
    y1 = min(max(y0, y1), height)
    margin_x = (x1 - x0) * 0.01
    margin_y = (y1 - y0) * 0.01
    x0 = max(0, int(np.floor(x0 - margin_x)))
    y0 = max(0, int(np.floor(y0 - margin_y)))
    x1 = min(width, int(np.ceil(x1 + margin_x)))
    y1 = min(height, int(np.ceil(y1 + margin_y)))
    paper = [x0, y0, x1, y1]
    paper_w = x1 - x0
    paper_h = y1 - y0
    if paper_h <= 0 or paper_w < 2 or paper_w / paper_h < 1.1:
        return {"paper": paper, "gutter": None, "pages": [{"id_suffix": "", "box": [x0, y0, x1, y1]}]}
    gutter = _gutter_x(gray, x0, y0, x1, y1)
    return {
        "paper": paper,
        "gutter": gutter,
        "pages": [
            {"id_suffix": "L", "box": [x0, y0, gutter, y1]},
            {"id_suffix": "R", "box": [gutter, y0, x1, y1]},
        ],
    }


def parse_pages(spec: str) -> list[int]:
    found: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty")
        if "-" in part:
            left, right = part.split("-", 1)
            if not left.strip() or not right.strip():
                raise ValueError("range")
            start, end = int(left), int(right)
            if start > end:
                raise ValueError("order")
            found.extend(range(start, end + 1))
        else:
            found.append(int(part))
    pages: list[int] = []
    seen: set[int] = set()
    for number in found:
        if number < 1 or number > 9999:
            raise ValueError("range")
        if number in seen:
            continue
        seen.add(number)
        pages.append(number)
    if not pages:
        raise ValueError("empty")
    return pages


def resolve_books_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    env = os.environ.get("BOOK_SCAN_DIR")
    if env:
        return Path(env)
    return Path("books")


def emit_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False, indent=2), flush=True)
    return 1


def safe_message(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if len(key) >= 8 and key in text:
        text = text.replace(key, "***")
    if re.search(r"[A-Za-z]:[\\/]|\\\\|^/", text):
        return type(exc).__name__
    return text


def load_dotenv(path: Path = Path(".env")) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is None:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="撮影画像から正解テキストの下書きを作る")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument(
        "--books-dir",
        help="保存先の親フォルダ（既定: 環境変数 BOOK_SCAN_DIR、なければ ./books）",
    )
    parser.add_argument("--pages", help="対象の撮影番号。例: 1-5,8。省略時は raw のすべて")
    parser.add_argument("--no-local", action="store_true", help="ローカルの下書きを作らない")
    parser.add_argument("--no-haiku", action="store_true", help="Haiku の下書きを作らない")
    parser.add_argument("--force", action="store_true", help="既にある切り出しと下書きも作り直す")
    parser.add_argument("--model", default="claude-haiku-5-5", help="Haiku のモデル（既定: claude-haiku-5-5）")
    parser.add_argument(
        "--max-edge",
        type=int,
        default=2576,
        help="Haiku に送る画像の長辺の上限ピクセル（既定: 2576）",
    )
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    book = resolve_books_dir(args.books_dir) / args.book
    if not book.is_dir():
        return emit_error("本のフォルダがありません")
    raw_dir = book / "raw"
    gt_dir = book / "gt"
    pages_dir = gt_dir / "pages"
    draft_dir = gt_dir / "draft"
    try:
        numbers = parse_pages(args.pages) if args.pages else _list_shots(raw_dir)
    except ValueError:
        return emit_error("pages の指定を解釈できません")
    meta_path = gt_dir / "pages.json"
    meta = _load_json_object(meta_path)
    page_ids: list[str] = []
    notes: list[str] = []
    changed = False
    for number in numbers:
        stem = f"{number:04d}"
        ids, shot_notes, did_crop = _prepare_shot(stem, raw_dir, pages_dir, meta, args.force)
        page_ids.extend(ids)
        notes.extend(shot_notes)
        changed = changed or did_crop
    if changed:
        _write_json(meta_path, meta)
    if not numbers and not notes:
        notes.append("撮影画像がありません")
    local = _draft_local(page_ids, pages_dir, draft_dir, enabled=not args.no_local, force=args.force)
    haiku = _draft_haiku(
        page_ids,
        pages_dir,
        draft_dir,
        enabled=not args.no_haiku,
        force=args.force,
        model=args.model,
        max_edge=args.max_edge,
    )
    notes.extend(local["notes"])
    notes.extend(haiku["notes"])
    cost = (
        haiku["input_tokens"] / 1_000_000 * HAIKU_USD_PER_MTOK_IN
        + haiku["output_tokens"] / 1_000_000 * HAIKU_USD_PER_MTOK_OUT
    )
    summary = {
        "pages": page_ids,
        "local": {
            "succeeded": local["succeeded"],
            "skipped": local["skipped"],
            "failed": local["failed"],
        },
        "haiku": {
            "succeeded": haiku["succeeded"],
            "skipped": haiku["skipped"],
            "failed": haiku["failed"],
        },
        "input_tokens": haiku["input_tokens"],
        "output_tokens": haiku["output_tokens"],
        "cost_usd": round(cost, 6),
        "notes": notes,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = parse_args(argv)
    if BOOK_ID_RE.fullmatch(args.book) is None:
        return emit_error("book は英数字、ハイフン、アンダースコアだけ使えます")
    if args.max_edge < 1:
        return emit_error("max-edge は 1 以上にしてください")
    try:
        return run(args)
    except Exception as exc:
        return emit_error(safe_message(exc))


def _to_gray(img: np.ndarray) -> np.ndarray:
    if img.ndim == 2:
        return img
    if img.shape[2] == 4:
        img = img[:, :, :3]
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def _gutter_x(gray: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> int:
    columns = gray[y0:y1, x0:x1]
    if columns.size == 0:
        return x0 + max(1, (x1 - x0) // 2)
    means = columns.astype(np.float64).mean(axis=0)
    smoothed = _smooth(means)
    lo = int(len(smoothed) * 0.30)
    hi = min(len(smoothed), max(lo + 1, int(len(smoothed) * 0.70)))
    gutter = x0 + lo + _darkest_index(smoothed[lo:hi])
    return min(max(int(gutter), x0 + 1), x1 - 1)


def _smooth(values: np.ndarray) -> np.ndarray:
    count = int(values.shape[0])
    if count < 3:
        return values
    kernel_size = max(3, count // 50)
    if kernel_size % 2 == 0:
        kernel_size += 1
    if kernel_size >= count:
        kernel_size = count if count % 2 == 1 else count - 1
    if kernel_size < 3:
        return values
    kernel = np.ones(kernel_size, dtype=np.float64) / kernel_size
    return np.convolve(values, kernel, mode="same")


def _darkest_index(values: np.ndarray) -> int:
    low = float(values.min())
    span = float(values.max()) - low
    tolerance = max(1e-6, span * 0.05)
    indexes = np.flatnonzero(values <= low + tolerance)
    return int((int(indexes[0]) + int(indexes[-1])) // 2)


def _list_shots(raw_dir: Path) -> list[int]:
    if not raw_dir.is_dir():
        return []
    numbers = []
    for path in raw_dir.iterdir():
        if path.is_file() and path.suffix.lower() == ".jpg" and re.fullmatch(r"\d{4}", path.stem):
            numbers.append(int(path.stem))
    return sorted(numbers)


def _existing_ids(pages_dir: Path, stem: str) -> list[str]:
    have_l = (pages_dir / f"{stem}L.jpg").is_file()
    have_r = (pages_dir / f"{stem}R.jpg").is_file()
    if have_l or have_r:
        ids = []
        if have_l:
            ids.append(f"{stem}L")
        if have_r:
            ids.append(f"{stem}R")
        return ids
    if (pages_dir / f"{stem}.jpg").is_file():
        return [stem]
    return []


def _prepare_shot(
    stem: str, raw_dir: Path, pages_dir: Path, meta: dict, force: bool
) -> tuple[list[str], list[str], bool]:
    raw_path = raw_dir / f"{stem}.jpg"
    if not raw_path.is_file():
        return [], [f"{stem}: 撮影画像がありません"], False
    if not force:
        existing = _existing_ids(pages_dir, stem)
        if existing:
            return existing, [], False
    image = _read_bgr(raw_path)
    if image is None:
        return [], [f"{stem}: 画像を読めませんでした"], False
    regions = find_page_regions(image)
    saved: list[str] = []
    pages_out = []
    for page in regions["pages"]:
        page_id = f"{stem}{page['id_suffix']}"
        x0, y0, x1, y1 = page["box"]
        crop = image[y0:y1, x0:x1]
        if crop.size == 0:
            continue
        _write_jpeg(pages_dir / f"{page_id}.jpg", crop, PAGE_JPEG_QUALITY)
        saved.append(page_id)
        pages_out.append({"id": page_id, "box": [int(x0), int(y0), int(x1), int(y1)]})
    if force:
        for suffix in ("", "L", "R"):
            page_id = f"{stem}{suffix}"
            if page_id in saved:
                continue
            stale = pages_dir / f"{page_id}.jpg"
            if stale.is_file():
                stale.unlink()
    if not saved:
        return [], [f"{stem}: ページを切り出せませんでした"], False
    meta[stem] = {"paper": regions["paper"], "gutter": regions["gutter"], "pages": pages_out}
    return saved, [], True


def _draft_local(page_ids: list[str], pages_dir: Path, draft_dir: Path, enabled: bool, force: bool) -> dict:
    if not enabled:
        notes = ["ローカルの下書きを作らない指定のため飛ばした"] if page_ids else []
        return {"succeeded": [], "skipped": list(page_ids), "failed": [], "notes": notes}
    skipped, needs = _split_existing(page_ids, draft_dir, ".local.txt", force)
    if not needs:
        return {"succeeded": [], "skipped": skipped, "failed": [], "notes": []}
    try:
        succeeded, failed, notes = _run_ndlocr(needs, pages_dir, draft_dir)
    except Exception:
        return {"succeeded": [], "skipped": skipped, "failed": needs, "notes": [LOCAL_FAIL_NOTE]}
    return {"succeeded": succeeded, "skipped": skipped, "failed": failed, "notes": notes}


def _run_ndlocr(page_ids: list[str], pages_dir: Path, draft_dir: Path) -> tuple[list[str], list[str], list[str]]:
    missing = [page_id for page_id in page_ids if not (pages_dir / f"{page_id}.jpg").is_file()]
    notes = [f"{page_id}: ページ画像がありません" for page_id in missing]
    ready = [page_id for page_id in page_ids if page_id not in set(missing)]
    if not ready:
        return [], missing, notes
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "in"
        output = Path(tmp) / "out"
        source.mkdir()
        output.mkdir()
        for page_id in ready:
            shutil.copyfile(pages_dir / f"{page_id}.jpg", source / f"{page_id}.jpg")
        try:
            completed = subprocess.run(
                [
                    "uvx",
                    "--from",
                    "ndlocr-lite",
                    "ndlocr-lite",
                    "--sourcedir",
                    str(source),
                    "--output",
                    str(output),
                ],
                capture_output=True,
                check=False,
            )
        except FileNotFoundError:
            return [], missing + ready, notes + [LOCAL_FAIL_NOTE]
        if completed.returncode != 0:
            return [], missing + ready, notes + [LOCAL_FAIL_NOTE]
        succeeded = []
        failed = list(missing)
        draft_dir.mkdir(parents=True, exist_ok=True)
        for page_id in ready:
            produced = output / f"{page_id}.txt"
            if not produced.is_file():
                failed.append(page_id)
                notes.append(f"{page_id}: NDLOCR-Lite のテキストがありません")
                continue
            (draft_dir / f"{page_id}.local.txt").write_bytes(produced.read_bytes())
            succeeded.append(page_id)
    return succeeded, failed, notes


def _draft_haiku(
    page_ids: list[str],
    pages_dir: Path,
    draft_dir: Path,
    enabled: bool,
    force: bool,
    model: str,
    max_edge: int,
) -> dict:
    empty = {"succeeded": [], "skipped": [], "failed": [], "notes": [], "input_tokens": 0, "output_tokens": 0}
    if not enabled:
        notes = ["Haiku の下書きを作らない指定のため飛ばした"] if page_ids else []
        return {**empty, "skipped": list(page_ids), "notes": notes}
    skipped, needs = _split_existing(page_ids, draft_dir, ".haiku.txt", force)
    if not needs:
        return {**empty, "skipped": skipped}
    load_dotenv()
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return {**empty, "skipped": skipped + needs, "notes": [NO_KEY_NOTE]}
    client = anthropic.Anthropic()
    succeeded: list[str] = []
    failed: list[str] = []
    notes: list[str] = []
    input_tokens = 0
    output_tokens = 0
    draft_dir.mkdir(parents=True, exist_ok=True)
    for page_id in needs:
        outcome = _draft_haiku_page(client, page_id, pages_dir, draft_dir, model, max_edge)
        input_tokens += outcome["input_tokens"]
        output_tokens += outcome["output_tokens"]
        if outcome["note"]:
            notes.append(outcome["note"])
        if outcome["ok"]:
            succeeded.append(page_id)
        else:
            failed.append(page_id)
    return {
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        "notes": notes,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


def _draft_haiku_page(client, page_id: str, pages_dir: Path, draft_dir: Path, model: str, max_edge: int) -> dict:
    result = {"ok": False, "note": "", "input_tokens": 0, "output_tokens": 0}
    image = _read_bgr(pages_dir / f"{page_id}.jpg")
    if image is None:
        result["note"] = f"{page_id}: ページ画像を読めませんでした"
        return result
    try:
        encoded = _jpeg_bytes(_shrink_long_edge(image, max_edge), HAIKU_JPEG_QUALITY)
    except RuntimeError:
        result["note"] = f"{page_id}: ページ画像を送れませんでした"
        return result
    try:
        response = client.messages.create(
            model=model,
            max_tokens=16000,
            output_config={"effort": "medium"},
            system=SYSTEM_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/jpeg",
                                "data": base64.standard_b64encode(encoded).decode("ascii"),
                            },
                        },
                        {"type": "text", "text": "書き起こしてください。"},
                    ],
                }
            ],
        )
    except anthropic.RateLimitError:
        result["note"] = f"{page_id}: Haiku のレート制限で失敗した"
        return result
    except anthropic.APIStatusError as exc:
        result["note"] = f"{page_id}: Haiku の API が状態 {exc.status_code} を返した"
        return result
    except anthropic.APIConnectionError:
        result["note"] = f"{page_id}: Haiku に接続できなかった"
        return result
    in_tok, out_tok = _usage_tokens(response)
    result["input_tokens"] = in_tok
    result["output_tokens"] = out_tok
    _append_jsonl(
        draft_dir / "usage.jsonl",
        {
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "page": page_id,
            "model": model,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
        },
    )
    if response.stop_reason in ("refusal", "max_tokens"):
        result["note"] = f"{page_id}: 応答が {response.stop_reason} で止まったため下書きを保存しなかった"
        return result
    text = _response_text(response)
    (draft_dir / f"{page_id}.haiku.txt").write_bytes(text.encode("utf-8"))
    result["ok"] = True
    return result


def _split_existing(page_ids: list[str], draft_dir: Path, suffix: str, force: bool) -> tuple[list[str], list[str]]:
    skipped = []
    needs = []
    for page_id in page_ids:
        if not force and (draft_dir / f"{page_id}{suffix}").is_file():
            skipped.append(page_id)
        else:
            needs.append(page_id)
    return skipped, needs


def _response_text(response) -> str:
    parts = []
    for block in getattr(response, "content", None) or []:
        kind = block["type"] if isinstance(block, dict) else getattr(block, "type", None)
        if kind != "text":
            continue
        parts.append(block["text"] if isinstance(block, dict) else block.text)
    return "".join(parts)


def _usage_tokens(response) -> tuple[int, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0

    def number(name: str) -> int:
        if isinstance(usage, dict):
            return int(usage.get(name) or 0)
        return int(getattr(usage, name, 0) or 0)

    return number("input_tokens"), number("output_tokens")


def _shrink_long_edge(img: np.ndarray, max_edge: int) -> np.ndarray:
    height, width = img.shape[:2]
    long_edge = max(height, width)
    if long_edge <= max_edge:
        return img
    scale = max_edge / long_edge
    size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
    return cv2.resize(img, size, interpolation=cv2.INTER_AREA)


def _read_bgr(path: Path) -> np.ndarray | None:
    if not path.is_file():
        return None
    data = np.frombuffer(path.read_bytes(), dtype=np.uint8)
    return cv2.imdecode(data.copy(), cv2.IMREAD_COLOR)


def _jpeg_bytes(img: np.ndarray, quality: int) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("JPEG に符号化できませんでした")
    return buf.tobytes()


def _write_jpeg(path: Path, img: np.ndarray, quality: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_jpeg_bytes(img, quality))


def _load_json_object(path: Path) -> dict:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("pages.json の形式が不正です")
    return data


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    sys.exit(main())
