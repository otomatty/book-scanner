# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "anthropic",
#   "numpy",
#   "opencv-python",
#   "playwright",
#   "pypdf",
# ]
# ///
"""本の本文を用紙に流し込んで PDF にする。ページごとの印刷にも対応する。"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import sys
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Literal, NamedTuple, Sequence

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from pypdf import PageObject

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli  # noqa: E402
import flow  # noqa: E402
import ledger  # noqa: E402
import page_input  # noqa: E402

PAGE_ID_RE = re.compile(r"[0-9]{4}[LR]?")
PRINT_BATCH_SIZE = 100
PAGE_READY_TIMEOUT_MS = 15_000
MM_PER_POINT = 25.4 / 72
PRINT_MARGIN = dict.fromkeys(("top", "right", "bottom", "left"), "0mm")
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


class PrintPage(NamedTuple):
    page_id: str
    path: Path
    size_mm: tuple[float, float]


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


def select_pages(
    html_ids: list[str], page_ids: set[str], *, book_dir: Path | None = None,
) -> tuple[list[str], list[str], list[str]]:
    missing_ids = page_ids.difference(html_ids)
    all_ids = [*html_ids, *missing_ids]
    ordered = sorted(all_ids, key=page_sort_key) if book_dir is None else ledger.book_order(book_dir, all_ids)
    selected = [page_id for page_id in ordered if page_id in page_ids and page_id not in missing_ids]
    skipped = [page_id for page_id in ordered if page_id not in page_ids]
    missing = [page_id for page_id in ordered if page_id in missing_ids]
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
    command = f"uv run skills/book-scan/scripts/rebuild.py --book={args.book} --pages {numbers} --force"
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


def _page_scale(page_size: tuple[float, float], paper_size: tuple[float, float], tolerance: float) -> float:
    page_width, page_height = page_size
    width, height = paper_size
    if page_width > width + tolerance or page_height > height + tolerance:
        return min(width / page_width, height / page_height)
    return 1.0


def _set_page_boxes(page: PageObject, width: float, height: float) -> None:
    from pypdf.generic import NameObject, RectangleObject

    for name in ("/MediaBox", "/CropBox", "/BleedBox", "/TrimBox", "/ArtBox"):
        if name in page:
            page[NameObject(name)] = RectangleObject((0, 0, width, height))


def normalize_page_sizes(
    pages: Sequence[tuple[str, PageObject]], *, paper_size_mm: tuple[float, float] | None = None,
) -> dict:
    """ページの内容と用紙枠をその場で調整し、要約を返す。"""
    from pypdf import Transformation

    if not pages:
        return {"page_size_mm": None, "scaled_pages": []}

    if paper_size_mm is None:
        width = median(float(page.mediabox.width) for _, page in pages)
        height = median(float(page.mediabox.height) for _, page in pages)
    else:
        width, height = (size / MM_PER_POINT for size in paper_size_mm)
    scaled_pages = []
    for page_id, page in pages:
        box = page.mediabox
        page_width, page_height = float(box.width), float(box.height)
        scale = _page_scale((page_width, page_height), (width, height), 0.5)
        if scale < 1:
            scaled_pages.append({"page_id": page_id, "scale": round(scale, 3)})
        x = (width - page_width * scale) / 2 - float(box.left) * scale
        y = (height - page_height * scale) / 2 - float(box.bottom) * scale
        page.add_transformation(Transformation().scale(scale).translate(x, y))
        _set_page_boxes(page, width, height)

    return {
        "page_size_mm": [round(size * 25.4 / 72, 1) for size in (width, height)],
        "scaled_pages": scaled_pages,
    }


def _batch_html(pages: Sequence[PrintPage], paper_size: tuple[float, float] | None) -> str:
    styles = [
        "@page { margin: 0; }",
        "body { margin: 0; }",
        "section { position: relative; overflow: hidden; }",
        "section + section { break-before: page; }",
        "iframe { position: absolute; border: 0; transform-origin: top left; }",
    ]
    if paper_size is not None:
        styles.append(f"@page {{ size: {paper_size[0]}mm {paper_size[1]}mm; }}")
    sheets = []
    for index, (_, path, size) in enumerate(pages):
        width, height = paper_size or size
        page_width, page_height = size
        sheet_style = f"width:{width}mm;height:{height}mm"
        if paper_size is None:
            name = f"sheet{index}"
            styles.append(f"@page {name} {{ size: {width}mm {height}mm; }}")
            sheet_style += f";page:{name}"
        scale = _page_scale(size, (width, height), 0.5 * MM_PER_POINT)
        x = (width - page_width * scale) / 2
        y = (height - page_height * scale) / 2
        sheets.append(
            f'<section style="{sheet_style}">'
            f'<iframe src="{escape(path.name)}" style="width:{page_width}mm;height:{page_height}mm;'
            f'left:{x:.8f}mm;top:{y:.8f}mm;transform:scale({scale})"></iframe></section>'
        )
    return '<!doctype html><meta charset="utf-8"><style>\n' + "\n".join(styles) + "</style>\n" + "\n".join(sheets)


def _print_batch(
    page: Page, pages: Sequence[PrintPage], paper_size: tuple[float, float] | None,
) -> bytes:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    html = _batch_html(pages, paper_size)
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=pages[0].path.parent,
        prefix="_book_print_", suffix=".html", delete=False,
    )
    path = Path(handle.name)
    try:
        with handle:
            handle.write(html)
        timeout = PAGE_READY_TIMEOUT_MS * len(pages)
        deadline = time.monotonic() + timeout / 1000
        page.goto(path.resolve().as_uri(), timeout=timeout)
        frames = page.main_frame.child_frames
        if len(frames) != len(pages):
            raise PlaywrightTimeoutError("組み立てた文書の iframe を読み込めませんでした")
        for frame in frames:
            # file:// の iframe は親から参照せず、各フレーム内で準備を確認する。
            remaining = max(1, (deadline - time.monotonic()) * 1000)
            frame.wait_for_function("window.__pageReady === true", timeout=remaining)
        width, height = paper_size or pages[0].size_mm
        return page.pdf(
            width=f"{width}mm", height=f"{height}mm",
            prefer_css_page_size=True, print_background=True, margin=PRINT_MARGIN,
        )
    finally:
        path.unlink(missing_ok=True)


def _matches_paper_size(page: PageObject, size_mm: tuple[float, float]) -> bool:
    box = page.mediabox
    # Chromium が用紙寸法をピクセルに丸める際の差を許容する。
    return all(
        abs(float(points) * MM_PER_POINT - expected) <= 0.5
        for points, expected in zip((box.width, box.height), size_mm, strict=True)
    )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("export", description="本の本文を PDF に書き出す")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR または リポジトリ直下の books）")
    parser.add_argument("--force", action="store_true", help="互換用の指定。PDF は毎回作り直す")
    parser.add_argument("--output", default="book.pdf", help="pdf/ に保存するファイル名（既定は book.pdf）")
    parser.add_argument("--layout", choices=("flow", "page"), default="flow", help="印刷の方式（既定は flow）")
    parser.add_argument("--paper", choices=flow.PAPER_SIZES, help="flow の用紙（省略時は book.json の指定か A4）")
    parser.add_argument("--keep-page-size", action="store_true", help="page の用紙寸法をページごとに維持する")
    args = parser.parse_args(argv)
    if args.output in ("", ".", "..") or re.search(r'[/\\:<>"|?*\x00-\x1f]', args.output):
        parser.invalid("--output は pdf/ に保存するファイル名で指定してください")
    if args.layout == "flow" and args.keep_page_size:
        parser.invalid("--keep-page-size は --layout page のときだけ指定できます")
    if args.layout == "page" and args.paper is not None:
        parser.invalid("--paper は --layout flow のときだけ指定できます")
    if args.layout == "flow" and args.output.rstrip(" .").casefold() == Path(flow.OUTPUT).name.casefold():
        parser.invalid(f"--output に {Path(flow.OUTPUT).name} は指定できません")
    return args


def _flow_paper(book: Path, paper: str | None, notes: list[str]) -> str:
    if paper is not None:
        return paper
    try:
        settings = json.loads((book / "book.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return flow.DEFAULT_PAPER
    if isinstance(settings, dict) and "paper" in settings:
        configured = settings["paper"]
        if isinstance(configured, str) and configured in flow.PAPER_SIZES:
            return configured
        notes.append(f"book.json の paper が不正なため {flow.DEFAULT_PAPER} を使いました")
    return flow.DEFAULT_PAPER


def _run_flow(args: argparse.Namespace, book: Path, started: float) -> int:
    notes: list[str] = []
    paper = _flow_paper(book, args.paper, notes)
    html, summary = flow.build_flow_html(book, paper, books_dir=args.books_dir)
    error = summary.pop("error")
    notes.extend(summary["warnings"])
    summary["warnings"] = notes
    summary["layout"] = "flow"
    if error:
        return cli.emit_summary("export", args.book, started, error=error, **summary)

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError:
        notes.append(INSTALL_NOTE)
        return cli.emit_summary("export", args.book, started, error=INSTALL_NOTE, **summary)
    from pypdf import PdfReader

    page_ids = summary["included_pages"]
    summary["pages"] = page_ids
    fallback_ids = {item["page"] for item in summary["fallback"]}
    records = [
        {
            "page": page_id,
            "source": "fallback" if page_id in fallback_ids else "haiku",
            "html_sha256": hashlib.sha256((book / "html" / f"{page_id}.html").read_bytes()).hexdigest(),
        }
        for page_id in page_ids
    ]
    path = book / flow.OUTPUT
    path.parent.mkdir(exist_ok=True)
    output = path.parent / args.output
    record_path = page_input.pages_record_path(output)
    pdf_relative = output.relative_to(book).as_posix()
    timeout = max(PAGE_READY_TIMEOUT_MS, len(page_ids) * 1000)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / output.name
        # 印刷の入力は実行ごとのファイル。同じ本の別の出力が並行して走っても、互いの HTML を印刷しない。
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix="_flow_print_", suffix=".html", delete=False,
        )
        print_html = Path(handle.name)
        published = False
        try:
            with handle:
                handle.write(html)
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch(headless=True)
                except (PlaywrightError, OSError):
                    notes.append(INSTALL_NOTE)
                    return cli.emit_summary("export", args.book, started, error=INSTALL_NOTE, **summary)
                try:
                    page = browser.new_page()
                    page.goto(print_html.resolve().as_uri(), timeout=timeout)
                    page.wait_for_function("window.__pageReady === true", timeout=timeout)
                    scaled = page.evaluate("document.querySelectorAll('.math[data-scaled]').length")
                    if isinstance(scaled, int) and scaled > 0:
                        notes.append(f"本文の幅を超える数式を {scaled} 個縮めて載せました")
                    page.pdf(path=staged, prefer_css_page_size=True, print_background=True)
                except PlaywrightTimeoutError:
                    error = f"{flow.OUTPUT} の準備が {timeout / 1000:g} 秒以内に完了しませんでした"
                    return cli.emit_summary("export", args.book, started, error=error, **summary)
                finally:
                    browser.close()
            print_html.replace(path)
            published = True
        finally:
            if not published:
                with suppress(OSError):
                    print_html.unlink()

        with staged.open("rb") as handle:
            printed = PdfReader(handle).pages
            pdf_pages = len(printed)
            text_chars_total = sum(len(page.extract_text() or "") for page in printed)
        if not pdf_pages:
            error = f"{flow.OUTPUT} を印刷しましたがページがありません"
            return cli.emit_summary("export", args.book, started, error=error, **summary)
        if not text_chars_total:
            notes.append("PDF から文字を抽出できませんでした")
        pdf_bytes = staged.stat().st_size
        staged_record = Path(tmp) / record_path.name
        record = {
            "version": 1,
            "pdf": pdf_relative,
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "layout": "flow",
            "paper": paper,
            "pages": records,
        }
        staged_record.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        staged.replace(output)
        staged_record.replace(record_path)
    return cli.emit_summary(
        "export", args.book, started, pdf=pdf_relative, pdf_bytes=pdf_bytes,
        pages_record=record_path.relative_to(book).as_posix(), pdf_pages=pdf_pages,
        text_chars_total=text_chars_total, **summary,
    )


def _run_page(args: argparse.Namespace, book: Path, started: float) -> int:
    html_files = {
        path.stem: path for path in (book / "html").glob("*.html")
        if PAGE_ID_RE.fullmatch(path.stem) and path.is_file()
    }
    image_ids = {
        path.stem for path in (book / "pages").glob("*.png")
        if PAGE_ID_RE.fullmatch(path.stem) and path.is_file()
    }
    page_ids, skipped, missing = select_pages(list(html_files), image_ids, book_dir=book)
    notes = [f"{page_id}: ページ画像がないため書き出しませんでした" for page_id in skipped]
    notes.extend(f"{page_id}: HTML がないため PDF に入っていません" for page_id in missing)
    targets = ledger.book_order(book, set(page_ids) | set(skipped) | set(missing))
    inputs, records = {}, {}
    stale, unrecorded, clipped = [], [], []
    overflow = []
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

    def emit_error(message: str, *, page: str | None = None) -> int:
        reasons = {}
        for group, reason in (
            (missing, "ページ HTML がありません"),
            (clipped, "有効な差し替え用の画像ページがありません"),
            (stale, "今の入力に対応するページ HTML を確認できません"),
            (unrecorded, "ページ HTML に入力の記録がありません"),
        ):
            reasons.update(dict.fromkeys(group, reason))
        if page is not None:
            reasons[page] = message
        return cli.emit_summary(
            "export", args.book, started, error=message, pages=targets, skipped=skipped,
            missing=missing, stale=stale, unrecorded=unrecorded, clipped=clipped, overflow=overflow,
            failed=[cli.failure(page_id, reasons[page_id]) for page_id in targets if page_id in reasons],
            warnings=notes,
        )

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
        )
    if not can_write_pdf(missing, clipped, stale, unrecorded):
        return emit_error(
            f"ページ HTML の入力を確認できないため PDF を書き出せません。{input_guidance()}",
        )
    if not page_ids:
        return emit_error(
            f"{args.book}/html に書き出すページ HTML がありません",
        )

    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    print_pages = []
    page_size_summary = {"page_size_mm": None, "scaled_pages": []}
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except (PlaywrightError, OSError):
            notes.append(INSTALL_NOTE)
            return emit_error(INSTALL_NOTE)
        try:
            page = browser.new_page()

            def open_page(path: Path) -> None:
                page.goto(path.resolve().as_uri())
                try:
                    page.wait_for_function("window.__pageReady === true", timeout=PAGE_READY_TIMEOUT_MS)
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
                print_pages.append(PrintPage(page_id, path, size))

            if can_write_pdf(missing, clipped, stale, unrecorded):
                paper_size = None
                if not args.keep_page_size:
                    paper_size = (
                        median(item.size_mm[0] for item in print_pages),
                        median(item.size_mm[1] for item in print_pages),
                    )
                    scaled_pages = []
                    for item in print_pages:
                        scale = _page_scale(item.size_mm, paper_size, 0.5 * MM_PER_POINT)
                        if scale < 1:
                            scaled_pages.append({"page_id": item.page_id, "scale": round(scale, 3)})
                    page_size_summary = {
                        "page_size_mm": [round(size, 1) for size in paper_size],
                        "scaled_pages": scaled_pages,
                    }

                named_sizes_supported = True
                for start in range(0, len(print_pages), PRINT_BATCH_SIZE):
                    batch = print_pages[start:start + PRINT_BATCH_SIZE]
                    if named_sizes_supported:
                        label = f"{batch[0].page_id}〜{batch[-1].page_id}"
                        try:
                            pdf = _print_batch(page, batch, paper_size)
                        except PlaywrightTimeoutError:
                            notes.append(f"{label}: iframe の準備が時間内に完了しなかったため個別に印刷しました")
                        else:
                            printed = PdfReader(io.BytesIO(pdf)).pages
                            count = len(printed)
                            if count != len(batch):
                                notes.append(
                                    f"{label}: 一括印刷で {len(batch)} ページが {count} ページになったため"
                                    "個別に印刷しました",
                                )
                            elif args.keep_page_size and not all(
                                _matches_paper_size(pdf_page, item.size_mm)
                                for pdf_page, item in zip(printed, batch, strict=True)
                            ):
                                named_sizes_supported = False
                                notes.append("Chromium がページごとの用紙寸法を維持できなかったため個別に印刷しました")
                            else:
                                for pdf_page in printed:
                                    if paper_size is not None:
                                        _set_page_boxes(pdf_page, *(size / MM_PER_POINT for size in paper_size))
                                    writer.add_page(pdf_page)
                                continue

                    for page_id, path, (width, height) in batch:
                        open_page(path)
                        pdf = page.pdf(
                            width=f"{width}mm", height=f"{height}mm",
                            prefer_css_page_size=False, print_background=True, margin=PRINT_MARGIN,
                        )
                        printed = PdfReader(io.BytesIO(pdf)).pages
                        relative = f"{args.book}/html/{path.name}"
                        count = len(printed)
                        if count == 0:
                            return emit_error(f"{relative} を印刷しましたがページがありません", page=page_id)
                        if count > 1:
                            notes.append(f"{relative} は {count} ページに分かれたため先頭だけ使いました")
                        pdf_page = writer.add_page(printed[0])
                        if paper_size is not None:
                            normalize_page_sizes([(page_id, pdf_page)], paper_size_mm=paper_size)
        finally:
            browser.close()

    if not can_write_pdf(missing, clipped, stale, unrecorded):
        missing_fallbacks = [page_id for page_id in clipped if page_id not in stale and page_id not in unrecorded]
        guidance = rebuild_guidance(args, missing_fallbacks) if missing_fallbacks else ""
        return emit_error(
            f"有効な差し替え用の画像ページがないため PDF を書き出せません。{guidance}{input_guidance()}",
        )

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
            "layout": "page",
            "pages": [records[page_id] for page_id in page_ids],
        }
        staged_record.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        staged.replace(output)
        staged_record.replace(record_path)
    return cli.emit_summary(
        "export", args.book, started, pages=targets, skipped=skipped, missing=missing, overflow=overflow,
        pdf=pdf_relative, pdf_bytes=pdf_bytes, pages_record=record_path.relative_to(book).as_posix(),
        **page_size_summary, text_chars=text_chars, warnings=notes,
        error="PDF を書き出せなかったページがあります" if exit_code(missing, clipped) else None,
    )


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = cli.resolve_books_dir(args.books_dir) / args.book
    if args.layout == "flow":
        return _run_flow(args, book, started)
    return _run_page(args, book, started)


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli("export", argv, parse_args, run)


if __name__ == "__main__":
    sys.exit(main())
