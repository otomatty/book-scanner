# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""処理済みの本から確認が必要なページと箇所を拾う。"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parent))

import page_input  # noqa: E402
import rebuild  # noqa: E402

KINDS = (
    "not_rebuilt", "stale", "fallback", "haiku_response_unreadable",
    "code_text_differs", "code_text_missing", "table_text_differs", "equation_latex",
    "unplaced_lines", "unknown_line_ids", "low_confidence", "blur", "page_number_gap",
)
INFO_KINDS = ("code_text_minor", "table_text_minor")
TEXT_DIFF_MIN_RUN = 8
TEXT_DIFF_TRANSLATION = str.maketrans({
    **dict.fromkeys("-‐‑‒–—―ー一", None),
    **dict.fromkeys("1lI|!", "/"),
    **dict.fromkeys("Ooθ", "0"),
})
OCR_TEXT_KINDS = (*rebuild.BODY_KINDS, "heading", "caption", "footnote", "other")
OUTPUT = "review/issues.json"


def _line_item(kind: str, line: dict) -> dict:
    return {
        "kind": kind, "box": line["box"], "line_id": line["id"],
        "text": line["text"], "confidence": line["confidence"],
    }


def _block_box(block: dict, lines: list[dict], scale: float, width: int, height: int) -> list[int] | None:
    if lines:
        left, top, right, bottom = zip(*(line["box"] for line in lines))
        return [min(left), min(top), max(right), max(bottom)]
    if block["box"]:
        x0, y0, x1, y1 = rebuild.source_box(block["box"], scale, width, height)
        return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
    return None


def _text_item(kind: str, ocr: str, haiku: str) -> dict | None:
    ocr_base = rebuild._normalize_code(ocr)
    haiku_base = rebuild._normalize_code(haiku)
    if ocr_base == haiku_base:
        return None

    ocr_canon = ocr_base.translate(TEXT_DIFF_TRANSLATION)
    haiku_canon = haiku_base.translate(TEXT_DIFF_TRANSLATION)
    longest_diff = max(
        (max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in
         SequenceMatcher(None, ocr_canon, haiku_canon, autojunk=False).get_opcodes()
         if tag != "equal"),
        default=0,
    )
    if kind == "code" and not haiku.strip():
        reason = "code_text_missing"
    else:
        reason = f"{kind}_text_differs" if longest_diff >= TEXT_DIFF_MIN_RUN else f"{kind}_text_minor"

    changes = [
        (i1, i2, j1, j2)
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, ocr_base, haiku_base, autojunk=False).get_opcodes()
        if tag != "equal"
    ]
    visible = changes[:20]
    if len(changes) > len(visible):
        longest = max(changes, key=lambda span: max(span[1] - span[0], span[3] - span[2]))
        if longest not in visible:
            visible[-1] = longest
    diff = [
        {
            "ocr": ocr_base[i1:i2], "haiku": haiku_base[j1:j2],
            "before": ocr_base[max(0, i1 - 8):i1], "after": ocr_base[i2:i2 + 8],
        }
        for i1, i2, j1, j2 in visible
    ]
    return {
        "kind": reason, "ocr_chars": len(ocr_base), "haiku_chars": len(haiku_base),
        "ocr_text": ocr, "haiku_text": haiku, "longest_diff": longest_diff, "diff": diff,
    }


def _haiku_items(
    layout: dict, blocks: list[dict], scale: float, width: int, height: int,
) -> tuple[list[dict], list[dict], set[str]]:
    lines = {line["id"]: line for line in layout["lines"]}
    items, info = [], []
    placed, ocr_text_ids, unknown = set(), set(), set()
    for block in blocks:
        block_lines = []
        for line_id in block["line_ids"]:
            if line_id not in lines:
                unknown.add(line_id)
                continue
            if line_id in placed:
                continue
            placed.add(line_id)
            block_lines.append(lines[line_id])
        ids = {line["id"] for line in block_lines}
        kind = block["kind"]
        if kind in OCR_TEXT_KINDS:
            ocr_text_ids.update(ids)
        if kind not in ("code", "table", "equation"):
            continue
        ocr = "\n".join(line["text"] for line in block_lines)
        if kind == "code":
            if not block["text"].strip():
                ocr_text_ids.update(ids)
            item = _text_item(kind, ocr, block["text"])
        elif kind == "table":
            cells = [cell for row in block["table_rows"] for cell in row if cell.strip()]
            if not cells:
                ocr_text_ids.update(ids)
                continue
            item = _text_item(kind, ocr, "\n".join(cells))
        elif block["latex"].strip():
            item = {"kind": "equation_latex", "latex": block["latex"], "ocr_text": ocr}
        else:
            ocr_text_ids.update(ids)
            continue
        if item is None:
            continue
        item["box"] = _block_box(block, block_lines, scale, width, height)
        (info if item["kind"] in INFO_KINDS else items).append(item)

    unplaced = lines.keys() - placed
    items.extend(_line_item("unplaced_lines", line) for line in layout["lines"] if line["id"] in unplaced)
    if unknown:
        items.append({"kind": "unknown_line_ids", "box": None, "count": len(unknown), "line_ids": sorted(unknown)})
    return items, info, ocr_text_ids | unplaced


def _page_number(blocks: list[dict]) -> int | None:
    for block in blocks:
        if block["kind"] == "page_number":
            text = unicodedata.normalize("NFKC", block["text"]).strip()
            if text.isdecimal():
                try:
                    return int(text)
                except ValueError:
                    continue
    return None


def _page_issues(
    book: Path, page: str, selected: bool, min_confidence: float, overflow_html_sha256: str | None,
) -> tuple[list[dict], list[dict], int | None]:
    html_dir = book / "html"
    items, info = [], []
    try:
        html = (html_dir / f"{page}.html").read_bytes()
        meta = rebuild._parse_rebuild_meta(html.decode("utf-8-sig"))
    except FileNotFoundError:
        meta = None
        items.append({"kind": "not_rebuilt", "box": None, "reason": "再現 HTML がありません"})
    except (ValueError, OSError) as exc:
        meta = None
        items.append({"kind": "not_rebuilt", "box": None, "reason": f"再現 HTML を読めません（{rebuild.safe_message(exc)}）"})
    if meta is not None:
        if not meta.haiku:
            items.append({"kind": "fallback", "box": None, "cause": "rebuild"})
        elif overflow_html_sha256 is not None and hashlib.sha256(html).hexdigest() == overflow_html_sha256:
            items.append({"kind": "fallback", "box": None, "cause": "overflow"})

    haiku = meta is not None and meta.haiku
    has_response = haiku or (html_dir / f"{page}.haiku.meta.json").is_file()
    if not selected and not has_response:
        return [], [], None
    try:
        layout, image, read_hash = rebuild._read_page(book, page)
        page_hash = page_input.page_sha256(book / "pages" / f"{page}.png")
        if page_hash != read_hash:
            raise ValueError("確認中にページ画像が変わりました")
        lines = layout["lines"]
        if any(not math.isfinite(line["confidence"]) for line in lines):
            raise ValueError("layout に不正な OCR 信頼度があります")
        rebuild_input = page_input.html_input(page_hash, lines)
    except (ValueError, OSError, cv2.error, OverflowError, RecursionError) as exc:
        reason = rebuild.safe_message(exc)
        existing = next((item for item in items if item["kind"] == "not_rebuilt"), None)
        if existing is None:
            items.append({"kind": "not_rebuilt", "box": None, "reason": reason})
        else:
            existing["reason"] += f"。{reason}"
        return items, info, None

    if meta is not None and meta.rebuild_input != rebuild_input:
        items.append({"kind": "stale", "box": None})
    data, number, ocr_text_ids = None, None, None
    if has_response:
        height, width = image.shape[:2]
        hashes = {"page_sha256": page_hash, "layout_sha256": page_input.layout_sha256(lines)}
        try:
            data, scale, reason = rebuild._read_saved_response(html_dir, page, width, height, hashes)
        except (ValueError, OverflowError, RecursionError) as exc:
            reason = rebuild.safe_message(exc)
        if data is not None:
            number = _page_number(data["blocks"])
        if selected and haiku:
            if data is not None:
                try:
                    found, info, ocr_text_ids = _haiku_items(layout, data["blocks"], scale, width, height)
                except (ValueError, TypeError, OverflowError, RecursionError) as exc:
                    data = None
                    reason = rebuild.safe_message(exc)
                else:
                    items.extend(found)
            if data is None:
                items.append({"kind": "haiku_response_unreadable", "box": None, "reason": reason})
    if selected:
        items.extend(
            _line_item("low_confidence", line) for line in lines
            if line["confidence"] < min_confidence and (ocr_text_ids is None or line["id"] in ocr_text_ids)
        )
    return items, info, number


def _read_shots(path: Path, notes: list[str]) -> dict[str, dict]:
    shots = {}
    try:
        with path.open("rb") as handle:
            for index, line in enumerate(handle, start=1):
                try:
                    entry = json.loads(line)
                    if not isinstance(entry, dict) or not isinstance(entry.get("shots"), list):
                        raise ValueError
                except (ValueError, RecursionError):
                    notes.append(f"scan_log.jsonl の {index} 行目を読めません")
                    continue
                for shot in entry["shots"]:
                    filename = shot.get("file") if isinstance(shot, dict) else None
                    if isinstance(filename, str) and re.fullmatch(r"[0-9]{4}\.jpg", filename):
                        shots[filename] = shot
    except FileNotFoundError:
        pass
    except OSError as exc:
        notes.append(f"scan_log.jsonl を読めません（{rebuild.safe_message(exc)}）")
    return shots


def _number_gaps(numbers: list[tuple[int, str, int]]) -> dict[str, list[dict]]:
    gaps = defaultdict(list)
    for (a_index, a_page, a), (b_index, b_page, b) in zip(numbers, numbers[1:]):
        distance = b_index - a_index
        if b - a == distance:
            continue
        gaps[a_page].append({
            "kind": "page_number_gap", "box": None, "other_page": b_page,
            "page_number": a, "other_page_number": b, "expected_page_number": b - distance,
        })
        gaps[b_page].append({
            "kind": "page_number_gap", "box": None, "other_page": a_page,
            "page_number": b, "other_page_number": a, "expected_page_number": a + distance,
        })
    return gaps


def _is_page_id(value: object) -> bool:
    return isinstance(value, str) and rebuild.PAGE_ID_RE.fullmatch(value) is not None


def _read_overflow_pages(book: Path, pdf_name: str, notes: list[str]) -> dict[str, str]:
    pdf = Path("pdf") / pdf_name
    path = page_input.pages_record_path(pdf)
    try:
        data = json.loads((book / path).read_text(encoding="utf-8-sig"))
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1 or data.get("pdf") != pdf.as_posix()
                or not isinstance(data.get("generated_at"), str)
                or not isinstance(data.get("pages"), list)):
            raise ValueError
        datetime.fromisoformat(data["generated_at"])
        seen, overflow = set(), {}
        for row in data["pages"]:
            if not isinstance(row, dict):
                raise ValueError
            page, source, digest = row.get("page"), row.get("source"), row.get("html_sha256")
            if (not _is_page_id(page) or page in seen
                    or source not in ("haiku", "fallback", "overflow_fallback")
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise ValueError
            seen.add(page)
            if source == "overflow_fallback":
                overflow[page] = digest
        return overflow
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        notes.append(f"{path.as_posix()} を読めないため無視しました")
        return {}


def _read_previous(path: Path, book_id: str, notes: list[str]) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1 or data.get("book") != book_id
                or not isinstance(data.get("pages_checked"), list)
                or not isinstance(data.get("pages"), list)):
            raise ValueError
        return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        notes.append("既存の review/issues.json を読めないため作り直しました")
        return None


def _valid_row(row: dict, checked: bool) -> bool:
    items, info = row.get("items"), row.get("info")
    if not isinstance(items, list) or not isinstance(info, list) or not (items or info):
        return False
    for entries, kinds in ((items, KINDS), (info, INFO_KINDS)):
        for item in entries:
            if not isinstance(item, dict) or item.get("kind") not in kinds or "box" not in item:
                return False
            box = item["box"]
            if box is not None and (not rebuild._array_of(box, int) or len(box) != 4):
                return False
    reasons = Counter(item["kind"] for item in items)
    # 部分更新では未確認ページにもページ番号の飛びを記録する。
    if not checked and (info or reasons.keys() != {"page_number_gap"}):
        return False
    return row.get("reasons") == reasons


def _previous_rows(data: dict, all_pages: set[str], notes: list[str]) -> tuple[set[str], dict[str, dict]]:
    checked = {page for page in data["pages_checked"] if _is_page_id(page) and page in all_pages}
    rows, discarded = {}, set()
    for index, row in enumerate(data["pages"], start=1):
        page = row.get("page") if isinstance(row, dict) else None
        if not _is_page_id(page):
            notes.append(f"review/issues.json の {index} 番目の結果を読めないため捨てました")
            continue
        if page not in all_pages or page in discarded:
            continue
        if page in rows or not _valid_row(row, page in checked):
            checked.discard(page)
            rows.pop(page, None)
            discarded.add(page)
            notes.append(f"review/issues.json の {page} の結果を読めないため捨てました")
        else:
            rows[page] = row
    return checked, rows


def _item_order(item: dict) -> tuple[bool, int, int]:
    box = item["box"]
    return (False, 0, 0) if box is None else (True, box[1], box[0])


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    try:
        numbers = rebuild.parse_pages(args.pages) if args.pages is not None else None
    except ValueError:
        return rebuild.emit_error("pages の指定を解釈できません")
    book = rebuild.resolve_books_dir(args.books_dir) / args.book
    pages_dir = book / "pages"
    if not pages_dir.is_dir():
        return rebuild.emit_error("本の pages フォルダがありません")
    notes: list[str] = []
    all_pages = rebuild._page_ids(pages_dir, None, notes)
    output = book / OUTPUT
    checked, rows = set(), {}
    previous = _read_previous(output, args.book, notes) if numbers is not None else None
    if previous is not None:
        if previous.get("min_confidence") != args.min_confidence:
            numbers = None
            notes.append("しきい値が前回と違うため全ページを調べ直しました")
        elif previous.get("pdf_name") != args.pdf_name:
            numbers = None
            notes.append("印刷記録を読む PDF が前回と違うため全ページを調べ直しました")
        else:
            checked, rows = _previous_rows(previous, set(all_pages), notes)
    selected = set(all_pages if numbers is None else rebuild._page_ids(pages_dir, numbers, notes))
    shots = _read_shots(book / "scan_log.jsonl", notes)
    overflow_pages = _read_overflow_pages(book, args.pdf_name, notes)
    findings_by_page, page_numbers = {}, []
    for position, page in enumerate(all_pages):
        items, info, number = _page_issues(
            book, page, page in selected, args.min_confidence, overflow_pages.get(page) if page in selected else None,
        )
        if number is not None:
            page_numbers.append((position, page, number))
        if page in selected:
            filename = f"{page[:4]}.jpg"
            shot = shots.get(filename, {})
            if shot.get("blurry") is True:
                blur = shot.get("blur")
                if type(blur) not in (int, float) or (type(blur) is float and not math.isfinite(blur)):
                    blur = None
                items.append({"kind": "blur", "box": None, "blur": blur, "file": filename})
            findings_by_page[page] = items, info
    gaps = _number_gaps(page_numbers)
    for page in rows.keys() | findings_by_page.keys() | gaps.keys():
        if page in selected:
            items, info = findings_by_page[page]
        else:
            previous_row = rows.get(page, {})
            items = [item for item in previous_row.get("items", []) if item["kind"] != "page_number_gap"]
            info = previous_row.get("info", [])
        items.extend(gaps.get(page, []))
        if items or info:
            rows[page] = {
                "page": page, "reasons": dict(Counter(item["kind"] for item in items)),
                "items": sorted(items, key=_item_order),
                "info": sorted(info, key=_item_order),
            }
        else:
            rows.pop(page, None)

    counts = dict.fromkeys(KINDS, 0)
    info_counts = dict.fromkeys(INFO_KINDS, 0)
    pages = [rows[page] for page in sorted(rows)]
    for row in pages:
        for kind in row["reasons"]:
            counts[kind] += 1
        for kind in {item["kind"] for item in row["info"]}:
            info_counts[kind] += 1
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "version": 1, "book": args.book, "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "min_confidence": args.min_confidence, "pdf_name": args.pdf_name,
        "pages_checked": sorted(checked | selected), "pages": pages,
    }
    rebuild._write_text(output, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    summary = {
        "book": args.book, "pages": len(report["pages_checked"]),
        "review_pages": [row["page"] for row in pages if row["items"]],
        "counts": counts, "info_counts": info_counts, "output": OUTPUT,
        "notes": notes, "elapsed_s": round(time.perf_counter() - started, 2),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError("引数を解釈できません")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    parser = _ArgumentParser(prog="issues.py", description="確認が必要なページと箇所を一覧にする")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定: BOOK_SCAN_DIR、なければ ./books）")
    parser.add_argument("--pages", help="撮影番号（例: 1,3-5。省略すると全ページ）")
    parser.add_argument("--pdf-name", default="book.pdf", help="印刷記録を読む PDF ファイル名（既定: book.pdf）")
    parser.add_argument("--min-confidence", default=0.7, type=float, help="OCR の信頼度のしきい値（既定: 0.7）")
    try:
        args = parser.parse_args(argv)
        if rebuild.BOOK_ID_RE.fullmatch(args.book) is None:
            return rebuild.emit_error("book は英数字、ハイフン、アンダースコアだけ使えます")
        if args.pdf_name in ("", ".", "..") or re.search(r'[/\\:<>"|?*\x00-\x1f]', args.pdf_name):
            return rebuild.emit_error("pdf-name は pdf/ に保存したファイル名で指定してください")
        if not 0 <= args.min_confidence <= 1:
            return rebuild.emit_error("min-confidence には 0〜1 の数値を指定してください")
        return run(args)
    except Exception as exc:
        return rebuild.emit_error(rebuild.safe_message(exc))


if __name__ == "__main__":
    sys.exit(main())
