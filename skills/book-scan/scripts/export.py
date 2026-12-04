# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "playwright",
#   "pypdf",
# ]
# ///
"""ページごとの HTML を印刷して 1 冊の PDF にまとめる。"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Literal, Sequence

if TYPE_CHECKING:
    from pypdf import PageObject

sys.path.insert(0, str(Path(__file__).resolve().parent))

import page_input  # noqa: E402

BOOK_ID_RE = re.compile(r"[0-9A-Za-z_-]+")
PAGE_ID_RE = re.compile(r"[0-9]{4}[LR]?")
PAGE_OVERFLOW_JS = """\
() => {
  if (document.querySelector('meta[name="rebuild"][content="fallback"]')) return false;
  if (document.body.dataset.overflow === "1") return true;
  const page = document.querySelector(".page");
  if (!page) return false;
  const overflowsWidth = element => element.scrollWidth > element.clientWidth + 1;
  return page.scrollHeight > page.clientHeight + 1 ||
    overflowsWidth(page) ||
    Array.from(page.querySelectorAll("pre, table")).some(overflowsWidth);
}
"""
INSTALL_NOTE = (
    "Chromium を起動できませんでした。"
    "uv run --with playwright python -m playwright install chromium を実行してください"
)


class MetaContentParser(HTMLParser):
    def __init__(self, name: str) -> None:
        super().__init__()
        self.name = name
        self.content: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta" and self.content is None:
            meta = dict(attrs)
            if meta.get("name") == self.name:
                self.content = meta.get("content") or ""


def page_sort_key(page_id: str) -> tuple[int, str]:
    return int(page_id[:4]), page_id[4:]


def select_pages(html_ids: list[str], page_ids: set[str]) -> tuple[list[str], list[str], list[str]]:
    selected, skipped = [], []
    for page_id in sorted(html_ids, key=page_sort_key):
        (selected if page_id in page_ids else skipped).append(page_id)
    missing = sorted(page_ids.difference(html_ids), key=page_sort_key)
    return selected, skipped, missing


def overflow_action(overflowed: bool, fallback_exists: bool) -> Literal["print", "fallback", "clipped"]:
    if not overflowed:
        return "print"
    return "fallback" if fallback_exists else "clipped"


def can_write_pdf(
    missing: list[str], clipped: list[str], stale: Sequence[str] = (), unrecorded: Sequence[str] = (),
) -> bool:
    return not (missing or clipped or stale or unrecorded)


def exit_code(missing: list[str], clipped: list[str]) -> int:
    return 0 if can_write_pdf(missing, clipped) else 1


def _read_meta_content(html_text: str, name: str) -> str | None:
    parser = MetaContentParser(name)
    parser.feed(html_text)
    parser.close()
    return parser.content


def check_html_input(html_text: str, expected: str) -> Literal["ok", "stale", "unrecorded"]:
    recorded = _read_meta_content(html_text, "rebuild-input")
    if recorded is None:
        return "unrecorded"
    return "ok" if recorded == expected else "stale"


def _check_fallback_input(
    html: str, jpg_path: Path, expected: str, image_sha256: str,
) -> Literal["ok", "stale", "unrecorded"]:
    status = check_html_input(html, expected)
    if status == "ok" and (
        not jpg_path.is_file()
        or _read_meta_content(html, "fallback-image") != page_input.fallback_image_input(image_sha256)
    ):
        return "stale"
    return status


def _check_fallback_file(
    path: Path, jpg_path: Path, expected: str, image_sha256: str,
) -> Literal["ok", "stale", "unrecorded"]:
    try:
        return _check_fallback_input(path.read_text(encoding="utf-8-sig"), jpg_path, expected, image_sha256)
    except (OSError, ValueError):
        return "stale"


def rebuild_guidance(args: argparse.Namespace, page_ids: list[str], *, ocr: str = "") -> str:
    numbers = ",".join(dict.fromkeys(page_id[:4] for page_id in page_ids))
    command = f"uv run skills/book-scan/scripts/rebuild.py --book {args.book} --pages {numbers} --force"
    guidance = f"{ocr}{command} で作り直してください。"
    if args.books_dir is not None:
        guidance += "export と同じ --books-dir を付けてください。"
    return guidance


def read_page_size_mm(html_text: str) -> tuple[float, float] | None:
    try:
        width, height = map(float, (_read_meta_content(html_text, "page-size-mm") or "").split())
    except ValueError:
        return None
    if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0):
        return None
    return width, height


def normalize_page_sizes(pages: Sequence[tuple[str, PageObject]]) -> dict:
    """ページの内容と用紙枠をその場で調整し、要約を返す。"""
    from pypdf import Transformation
    from pypdf.generic import NameObject, RectangleObject

    if not pages:
        return {"page_size_mm": None, "scaled_pages": []}

    width = median(float(page.mediabox.width) for _, page in pages)
    height = median(float(page.mediabox.height) for _, page in pages)
    scaled_pages = []
    for page_id, page in pages:
        box = page.mediabox
        page_width, page_height = float(box.width), float(box.height)
        scale = 1.0
        if page_width > width + 0.5 or page_height > height + 0.5:
            scale = min(width / page_width, height / page_height)
            scaled_pages.append({"page_id": page_id, "scale": round(scale, 3)})
        x = (width - page_width * scale) / 2 - float(box.left) * scale
        y = (height - page_height * scale) / 2 - float(box.bottom) * scale
        page.add_transformation(Transformation().scale(scale).translate(x, y))
        for name in ("/MediaBox", "/CropBox", "/BleedBox", "/TrimBox", "/ArtBox"):
            if name in page:
                page[NameObject(name)] = RectangleObject((0, 0, width, height))

    return {
        "page_size_mm": [round(size * 25.4 / 72, 1) for size in (width, height)],
        "scaled_pages": scaled_pages,
    }


def resolve_books_dir(arg: str | None) -> Path:
    return Path(arg or os.environ.get("BOOK_SCAN_DIR") or "books")


def emit_error(
    message: str, notes: list[str] | None = None, *, skipped: list[str] | None = None,
    missing: list[str] | None = None, overflow: list[str] | None = None, clipped: list[str] | None = None,
    stale: list[str] | None = None, unrecorded: list[str] | None = None,
) -> int:
    summary = {"error": message}
    if notes is not None:
        summary["notes"] = notes
    if skipped:
        summary["skipped"] = skipped
    if missing is not None:
        summary["missing"] = missing
    if overflow is not None:
        summary["overflow"] = overflow
    if clipped is not None:
        summary["clipped"] = clipped
    if stale is not None:
        summary["stale"] = stale
    if unrecorded is not None:
        summary["unrecorded"] = unrecorded
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 1


def safe_message(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    if re.search(r"[A-Za-z]:[\\/]|\\\\|/[^\s]", text):
        return type(exc).__name__
    return text


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ページごとの HTML を PDF にまとめる")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR または ./books）")
    parser.add_argument("--force", action="store_true", help="互換用の指定。PDF は毎回作り直す")
    parser.add_argument("--output", default="book.pdf", help="pdf/ に保存するファイル名（既定は book.pdf）")
    parser.add_argument("--keep-page-size", action="store_true", help="ページごとの用紙寸法を維持する")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = resolve_books_dir(args.books_dir) / args.book
    html_files = {
        path.stem: path for path in (book / "html").glob("*.html")
        if PAGE_ID_RE.fullmatch(path.stem) and path.is_file()
    }
    image_ids = {
        path.stem for path in (book / "pages").glob("*.png")
        if PAGE_ID_RE.fullmatch(path.stem) and path.is_file()
    }
    page_ids, skipped, missing = select_pages(list(html_files), image_ids)
    notes = [f"{page_id}: ページ画像がないため書き出しませんでした" for page_id in skipped]
    notes.extend(f"{page_id}: HTML がないため PDF に入っていません" for page_id in missing)
    inputs, records = {}, {}
    stale, unrecorded, clipped = [], [], []
    for page_id in page_ids:
        try:
            layout = json.loads((book / "layout" / f"{page_id}.json").read_text(encoding="utf-8-sig"))
            lines = layout["lines"]
            if not isinstance(lines, list):
                raise ValueError("layout の lines が配列ではありません")
            image_sha256 = page_input.page_sha256(book / "pages" / f"{page_id}.png")
            expected = page_input.html_input(image_sha256, lines)
        except (OSError, ValueError, KeyError, TypeError):
            stale.append(page_id)
            notes.append(f"{page_id}: ページ画像または layout の入力を確認できませんでした")
            continue
        path = html_files[page_id]
        try:
            html_bytes = path.read_bytes()
            html = html_bytes.decode("utf-8-sig")
            source = "haiku" if _read_meta_content(html, "rebuild") == "haiku" else "fallback"
            if source == "haiku":
                status = check_html_input(html, expected)
            else:
                status = _check_fallback_input(html, path.with_suffix(".fallback.jpg"), expected, image_sha256)
        except (OSError, ValueError):
            status = "stale"
        if status == "stale":
            stale.append(page_id)
        elif status == "unrecorded":
            unrecorded.append(page_id)
        else:
            inputs[page_id] = (expected, image_sha256)
            records[page_id] = {
                "page": page_id, "source": source, "html_sha256": hashlib.sha256(html_bytes).hexdigest(),
            }

    def input_guidance() -> str:
        guidance = []
        if missing:
            guidance.append(rebuild_guidance(args, missing, ocr="ocr.py からやり直し、"))
        if stale:
            guidance.append(rebuild_guidance(
                args, stale, ocr="layout が今のページ画像と合わない場合は ocr.py からやり直し、",
            ))
        if unrecorded:
            guidance.append(rebuild_guidance(args, unrecorded))
        return "".join(guidance)

    if not html_files:
        return emit_error(
            f"{args.book}/html にページ HTML がありません。{input_guidance()}",
            notes, missing=missing, stale=stale, unrecorded=unrecorded,
        )
    if not can_write_pdf(missing, clipped, stale, unrecorded):
        return emit_error(
            f"ページ HTML の入力を確認できないため PDF を書き出せません。{input_guidance()}",
            notes, skipped=skipped, missing=missing, stale=stale, unrecorded=unrecorded,
        )
    if not page_ids:
        return emit_error(
            f"{args.book}/html に書き出すページ HTML がありません", notes, skipped=skipped, missing=missing,
        )

    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    overflow = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except (PlaywrightError, OSError):
            return emit_error(INSTALL_NOTE, [*notes, INSTALL_NOTE], skipped=skipped, missing=missing)
        try:
            page = browser.new_page()

            def open_page(path: Path) -> None:
                page.goto(path.resolve().as_uri())
                try:
                    page.wait_for_function("window.__pageReady === true", timeout=15_000)
                except PlaywrightTimeoutError:
                    notes.append(f"{args.book}/html/{path.name} の準備が 15 秒以内に完了しませんでした")

            for page_id in page_ids:
                path = html_files[page_id]
                open_page(path)
                overflowed = records[page_id]["source"] == "haiku" and page.evaluate(PAGE_OVERFLOW_JS)
                fallback = path.with_suffix(".fallback.html")
                fallback_valid = False
                if overflowed:
                    overflow.append(page_id)
                    if fallback.is_file():
                        status = _check_fallback_file(fallback, path.with_suffix(".fallback.jpg"), *inputs[page_id])
                        fallback_valid = status == "ok"
                        if status == "stale":
                            stale.append(page_id)
                        elif status == "unrecorded":
                            unrecorded.append(page_id)
                action = overflow_action(overflowed, fallback_valid)
                if action == "fallback":
                    notes.append(f"{page_id}: 縮小しても収まらないため画像のページに差し替えた")
                    records[page_id]["source"] = "overflow_fallback"
                    path = fallback
                    open_page(path)
                elif action == "clipped":
                    clipped.append(page_id)
                    notes.append(f"{page_id}: 縮小しても収まらず、有効な差し替え用の画像ページがありません")
                if not can_write_pdf(missing, clipped, stale, unrecorded):
                    continue
                relative = f"{args.book}/html/{path.name}"
                size = read_page_size_mm(path.read_text(encoding="utf-8-sig"))
                if size is None:
                    size = (148.0, 210.0)
                    notes.append(f"{relative} の用紙寸法を読めなかったため A5 で印刷しました")
                width, height = size
                pdf = page.pdf(
                    width=f"{width}mm",
                    height=f"{height}mm",
                    print_background=True,
                    margin={"top": "0mm", "right": "0mm", "bottom": "0mm", "left": "0mm"},
                    prefer_css_page_size=False,
                )
                printed = PdfReader(io.BytesIO(pdf)).pages
                count = len(printed)
                if count == 0:
                    return emit_error(
                        f"{relative} を印刷しましたがページがありません", notes,
                        skipped=skipped, missing=missing, overflow=overflow,
                    )
                if count > 1:
                    notes.append(f"{relative} は {count} ページに分かれたため先頭だけ使いました")
                writer.add_page(printed[0])
        finally:
            browser.close()

    if not can_write_pdf(missing, clipped, stale, unrecorded):
        missing_fallbacks = [page_id for page_id in clipped if page_id not in stale and page_id not in unrecorded]
        guidance = rebuild_guidance(args, missing_fallbacks) if missing_fallbacks else ""
        return emit_error(
            f"有効な差し替え用の画像ページがないため PDF を書き出せません。{guidance}{input_guidance()}",
            notes, skipped=skipped, missing=missing, overflow=overflow, clipped=clipped,
            stale=stale, unrecorded=unrecorded,
        )

    page_size_summary = {"page_size_mm": None, "scaled_pages": []}
    if not args.keep_page_size:
        page_size_summary = normalize_page_sizes(list(zip(page_ids, writer.pages, strict=True)))

    output = book / "pdf" / args.output
    record_path = page_input.pages_record_path(output)
    pdf_relative = output.relative_to(book).as_posix()
    output.parent.mkdir(exist_ok=True)
    text_chars = {}
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / output.name
        writer.write(staged)
        with staged.open("rb") as handle:
            for page_id, printed_page in zip(page_ids, PdfReader(handle).pages, strict=True):
                count = len(printed_page.extract_text() or "")
                text_chars[page_id] = count
                if count == 0:
                    notes.append(f"{page_id} の PDF から文字を抽出できませんでした")
        pdf_bytes = staged.stat().st_size
        staged_record = Path(tmp) / record_path.name
        record = {
            "version": 1,
            "pdf": pdf_relative,
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "pages": [records[page_id] for page_id in page_ids],
        }
        staged_record.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        staged.replace(output)
        staged_record.replace(record_path)
    summary = {
        "pages": page_ids,
        "skipped": skipped,
        "missing": missing,
        "overflow": overflow,
        "failed": [],
        "pdf": pdf_relative,
        "pdf_bytes": pdf_bytes,
        "pages_record": record_path.relative_to(book).as_posix(),
        **page_size_summary,
        "text_chars": text_chars,
        "notes": notes,
        "elapsed_s": round(time.perf_counter() - started, 3),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return exit_code(missing, clipped)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = parse_args(argv)
    if BOOK_ID_RE.fullmatch(args.book) is None:
        return emit_error("book は英数字、ハイフン、アンダースコアだけ使えます")
    if args.output in ("", ".", "..") or re.search(r'[/\\:<>"|?*\x00-\x1f]', args.output):
        return emit_error("output は pdf/ に保存するファイル名で指定してください")
    try:
        return run(args)
    except Exception as exc:
        return emit_error(safe_message(exc))


if __name__ == "__main__":
    sys.exit(main())
