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
from collections import Counter, defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli  # noqa: E402
import ledger  # noqa: E402
import page_input  # noqa: E402
import rebuild  # noqa: E402

PAGE_NUMBER_KINDS = ("page_number_gap", "page_number_duplicate", "page_number_mismatch")
KINDS = (
    "not_rebuilt", "stale", "fallback", "haiku_response_unreadable",
    "code_text_differs", "code_text_missing", "table_text_differs", "equation_latex",
    "unplaced_lines", "unknown_line_ids", "low_confidence", "blur", *PAGE_NUMBER_KINDS,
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


def _page_issues(
    book: Path, page: str, min_confidence: float, overflow_html_sha256: str | None,
) -> tuple[list[dict], list[dict]]:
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
        items.append({"kind": "not_rebuilt", "box": None, "reason": f"再現 HTML を読めません（{cli.safe_message(exc)}）"})
    if meta is not None:
        if not meta.haiku:
            items.append({"kind": "fallback", "box": None, "cause": "rebuild"})
        elif overflow_html_sha256 is not None and hashlib.sha256(html).hexdigest() == overflow_html_sha256:
            items.append({"kind": "fallback", "box": None, "cause": "overflow"})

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
        reason = cli.safe_message(exc)
        existing = next((item for item in items if item["kind"] == "not_rebuilt"), None)
        if existing is None:
            items.append({"kind": "not_rebuilt", "box": None, "reason": reason})
        else:
            existing["reason"] += f"。{reason}"
        return items, info

    if meta is not None and meta.rebuild_input != rebuild_input:
        items.append({"kind": "stale", "box": None})
    ocr_text_ids = None
    if meta is not None and meta.haiku:
        height, width = image.shape[:2]
        hashes = {"page_sha256": page_hash, "layout_sha256": page_input.layout_sha256(lines)}
        try:
            data, scale, reason = rebuild._read_saved_response(html_dir, page, width, height, hashes)
            if data is not None:
                found, info, ocr_text_ids = _haiku_items(layout, data["blocks"], scale, width, height)
                items.extend(found)
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            data = None
            reason = cli.safe_message(exc)
        if data is None:
            items.append({"kind": "haiku_response_unreadable", "box": None, "reason": reason})
    items.extend(
        _line_item("low_confidence", line) for line in lines
        if line["confidence"] < min_confidence and (ocr_text_ids is None or line["id"] in ocr_text_ids)
    )
    return items, info


def _html_sha256(book: Path, page: str) -> str | None:
    """確認する html 全体（補正を除く前）の sha256。読めなければ None。"""
    try:
        return hashlib.sha256((book / "html" / f"{page}.html").read_bytes()).hexdigest()
    except OSError:
        return None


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
        notes.append(f"scan_log.jsonl を読めません（{cli.safe_message(exc)}）")
    return shots


def _page_number_items(derived: dict) -> dict[str, list[dict]]:
    items = defaultdict(list)
    for gap in derived["missing"]:
        after, before = gap["after_page"], gap["before_page"]
        for page, other in ((after, before), (before, after)):
            items[page].append({
                "kind": "page_number_gap", "box": None, "other_page": other,
                **{key: gap[key] for key in ("first", "last", "label", "count", "cause", "message")},
            })
    for duplicate in derived["duplicates"]:
        for page in duplicate["pages"]:
            items[page].append({
                "kind": "page_number_duplicate", "box": None,
                "other_pages": [other for other in duplicate["pages"] if other != page],
                **{key: duplicate[key] for key in ("number", "label", "message")},
            })
    for mismatch in derived["mismatches"]:
        items[mismatch["page"]].append({
            "kind": "page_number_mismatch", "box": None,
            **{key: mismatch[key] for key in ("number", "expected", "message")},
        })
    return items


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
    # 部分更新では未確認ページにもページ番号の項目を記録する。
    if not checked and (info or any(kind not in PAGE_NUMBER_KINDS for kind in reasons)):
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
    numbers = args.pages
    book = cli.resolve_books_dir(args.books_dir) / args.book
    pages_dir = book / "pages"
    if not pages_dir.is_dir():
        return cli.emit_summary("issues", args.book, started, error="本の pages フォルダがありません")
    notes: list[str] = []
    all_pages = rebuild._page_ids(pages_dir, None, notes)
    output = book / OUTPUT
    ledger_summary = {key: [] for key in (
        "missing", "duplicates", "mismatches", "messages", "skipped", "skipped_messages", "read_ranges",
    )}
    ledger_summary["bookmark"] = None
    ledger_failed = False
    try:
        data, ledger_notes = ledger.refresh_from_results(book)
    except Exception as exc:
        ledger_failed = True
        notes.append(f"ページの台帳を更新できませんでした（{cli.safe_message(exc)}）")
    else:
        notes.extend(ledger_notes)
        ledger_summary = {key: data["derived"][key] for key in ledger_summary}
    number_items = _page_number_items(ledger_summary)

    checked, rows = set(), {}
    previous = _read_previous(output, args.book, notes) if numbers is not None or ledger_failed else None
    if previous is not None:
        if numbers is not None:
            if previous.get("min_confidence") != args.min_confidence:
                numbers = None
                notes.append("しきい値が前回と違うため全ページを調べ直しました")
            elif previous.get("pdf_name") != args.pdf_name:
                numbers = None
                notes.append("印刷記録を読む PDF が前回と違うため全ページを調べ直しました")
        if numbers is not None or ledger_failed:
            previous_checked, previous_rows = _previous_rows(previous, set(all_pages), notes)
            if numbers is not None:
                checked, rows = previous_checked, previous_rows
            if ledger_failed:
                number_items = {
                    page: [item for item in row["items"] if item["kind"] in PAGE_NUMBER_KINDS]
                    for page, row in previous_rows.items()
                }
    selected = set(all_pages if numbers is None else rebuild._page_ids(pages_dir, numbers, notes))
    shots = _read_shots(book / "scan_log.jsonl", notes)
    overflow_pages = _read_overflow_pages(book, args.pdf_name, notes)
    findings_by_page = {}
    html_hashes = {}
    for page in sorted(selected):
        # 確認の前に識別を取る。確認の途中で html が変わっても、記録は今の html と一致せず「済み」にならない。
        digest = _html_sha256(book, page)
        if digest is not None:
            html_hashes[page] = digest
        items, info = _page_issues(
            book, page, args.min_confidence, overflow_pages.get(page),
        )
        filename = f"{page[:4]}.jpg"
        shot = shots.get(filename, {})
        if shot.get("blurry") is True:
            blur = shot.get("blur")
            if type(blur) not in (int, float) or (type(blur) is float and not math.isfinite(blur)):
                blur = None
            items.append({"kind": "blur", "box": None, "blur": blur, "file": filename})
        findings_by_page[page] = items, info
    for page in rows.keys() | findings_by_page.keys() | (number_items.keys() & set(all_pages)):
        if page in selected:
            items, info = findings_by_page[page]
        else:
            previous_row = rows.get(page, {})
            items = [item for item in previous_row.get("items", []) if item["kind"] not in PAGE_NUMBER_KINDS]
            info = previous_row.get("info", [])
        items.extend(number_items.get(page, []))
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
    pages = [rows[page] for page in ledger.book_order(book, rows)]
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
    return cli.emit_summary(
        "issues", args.book, started, pages=sorted(selected),
        review_pages=[row["page"] for row in pages if row["items"]],
        counts=counts, info_counts=info_counts, output=OUTPUT, html_sha256=html_hashes,
        ledger=ledger_summary, warnings=notes + ledger_summary["messages"],
    )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("issues", description="確認が必要なページと箇所を一覧にする")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定: BOOK_SCAN_DIR、なければリポジトリ直下の books）")
    parser.add_argument("--pages", type=cli.page_numbers, help="撮影番号（例: 1,3-5。省略すると全ページ）")
    parser.add_argument("--pdf-name", default="book.pdf", help="印刷記録を読む PDF ファイル名（既定: book.pdf）")
    parser.add_argument("--min-confidence", default=0.7, type=float, help="OCR の信頼度のしきい値（既定: 0.7）")
    args = parser.parse_args(argv)
    if args.pdf_name in ("", ".", "..") or re.search(r'[/\\:<>"|?*\x00-\x1f]', args.pdf_name):
        parser.invalid("--pdf-name は pdf/ に保存したファイル名で指定してください")
    if not 0 <= args.min_confidence <= 1:
        parser.invalid("--min-confidence には 0〜1 の数値を指定してください")
    return args


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli("issues", argv, parse_args, run)


if __name__ == "__main__":
    sys.exit(main())
