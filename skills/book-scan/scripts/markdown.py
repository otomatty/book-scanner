# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""再現したページを 1 冊の Markdown にまとめる。"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli  # noqa: E402
import ledger  # noqa: E402
import page_input  # noqa: E402
import rebuild  # noqa: E402

PAGE_ID_RE = re.compile(r"[0-9]{4}[LR]?")
FIGURE_NAME_RE = re.compile(r"[0-9]{4}[LR]?-fig\d+(?:-[0-9a-f]{12})?\.(?:jpg|png)")
FIGURE_SRC_PREFIX = "../figures/"
MARKDOWN_SPECIAL_RE = re.compile(r"[\\`*_\[\]<>&$|~]")
MARKDOWN_LINE_START_RE = re.compile(
    r"^([ \t]*(?:[0-9]{1,9}(?=[.)]))?)([#+=-]|(?<=[0-9])[.)](?=[ \t]|$))", re.MULTILINE,
)
ORDERED_ITEM_RE = re.compile(r"[0-9]+[.)]\s+")
BULLET_MARKS = "・•●○◆◇■□▪‣-*–"
SENTENCE_ENDINGS = "。．.！？!?」』）)：:"
FALLBACK_NOTE = (
    "> [!NOTE]\n"
    "> このページは再現できなかったため、OCR の文字をそのまま載せています。"
)
OUTPUT = "md/book.md"
FAILURE_REASONS = {
    "missing": "ページ HTML がありません",
    "stale": "今の入力に対応するページ HTML を確認できません",
    "unrecorded": "ページ HTML に入力の記録がありません",
    "invalid_input": "ページ画像または layout を確認できません",
}
EMPTY_DETAILS = {
    "output": None, "figures": 0, "fallback": [], "missing": [], "stale": [], "unrecorded": [],
    "unverified": [], "invalid_input": [], "md_bytes": 0,
}


class PageHTMLParser(rebuild.RebuildMetaParser):
    def __init__(self) -> None:
        super().__init__()
        self.figures: dict[str, str] = {}
        self.figure_blocks: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if tag == "figure":
            self.figure_blocks.append(dict(attrs).get("data-block"))
        elif tag == "img" and self.figure_blocks:
            block = self.figure_blocks[-1]
            src = dict(attrs).get("src") or ""
            if block is not None and src.startswith(FIGURE_SRC_PREFIX):
                name = src[len(FIGURE_SRC_PREFIX):]
                if FIGURE_NAME_RE.fullmatch(name):
                    self.figures.setdefault(block, name)

    def handle_endtag(self, tag: str) -> None:
        if tag == "figure" and self.figure_blocks:
            self.figure_blocks.pop()


@dataclass
class PageSource:
    page_id: str
    number: str = ""


@dataclass
class PageBreak:
    offset: int
    source: PageSource


@dataclass
class Block:
    kind: str
    source: PageSource
    text: str = ""
    heading_level: int = 0
    latex: str = ""
    rows: list[list[str]] = field(default_factory=list)
    ocr_lines: list[str] = field(default_factory=list)
    image: str = ""
    alt: str = ""
    page_breaks: list[PageBreak] = field(default_factory=list)


@dataclass
class Page:
    source: PageSource
    body: list[Block] = field(default_factory=list)
    tail: list[Block] = field(default_factory=list)


@dataclass
class BookBlocks:
    page_ids: list[str]
    blocks: list[Block] = field(default_factory=list)
    figures: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)
    fallback: list[dict[str, str]] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    problems: dict[str, list[str]] = field(
        default_factory=lambda: {status: [] for status in FAILURE_REASONS},
    )
    invalid_images: list[str] = field(default_factory=list)
    invalid_layouts: list[str] = field(default_factory=list)
    read_error: str | None = None

    def fail(self, page: str, status: str) -> None:
        self.problems[status].append(page)
        self.failed.append(cli.failure(page, FAILURE_REASONS[status]))


def ordered_pages(book: Path) -> list[str]:
    """本の順（ページの台帳。読めなければ撮影順）"""
    pages_dir = book / "pages"
    pages = {
        path.stem for path in pages_dir.glob("*.png")
        if PAGE_ID_RE.fullmatch(path.stem) and path.is_file()
    }
    # 補正の記録があれば、画像ファイルがなくなったページも検査する。
    try:
        metadata = json.loads((pages_dir / "pages.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        metadata = None
    if isinstance(metadata, dict):
        for shot, record in metadata.items():
            if not isinstance(record, dict) or record.get("complete") is not True:
                continue
            entries = record.get("pages")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                page = entry.get("id") if isinstance(entry, dict) else None
                if isinstance(page, str) and PAGE_ID_RE.fullmatch(page) and page[:4] == shot:
                    pages.add(page)
    return ledger.book_order(book, pages)


def _png_size(path: Path) -> tuple[int, int]:
    with path.open("rb") as handle:
        header = handle.read(24)
    if len(header) == 24 and header.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"):
        width = int.from_bytes(header[16:20], "big")
        height = int.from_bytes(header[20:24], "big")
        if 0 < width < 2**31 and 0 < height < 2**31:
            return width, height
    raise ValueError("ページ画像の寸法を読めませんでした")


def _read_layout(path: Path, image_sha256: str) -> list[dict]:
    layout = json.loads(path.read_text(encoding="utf-8-sig"))
    source = layout.get("source") if isinstance(layout, dict) else None
    if not isinstance(source, dict) or source.get("sha256") != image_sha256:
        raise ValueError("layout が今のページ画像のものではありません")
    lines = layout.get("lines")
    if not isinstance(lines, list) or any(
        not isinstance(line, dict)
        or not isinstance(line.get("id"), str)
        or not isinstance(line.get("text"), str)
        or not rebuild._array_of(line.get("box"), int)
        or len(line["box"]) != 4
        for line in lines
    ):
        raise ValueError("layout に不正な OCR 行があります")
    return lines


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _escape_inline(text: str) -> str:
    return MARKDOWN_SPECIAL_RE.sub(r"\\\g<0>", _lf(text))


def _escape(text: str) -> str:
    return MARKDOWN_LINE_START_RE.sub(r"\1\\\2", _escape_inline(text))


def _page_marker(source: PageSource) -> str:
    page = source.page_id
    number = " ".join(_lf(source.number).strip().split("\n"))
    if number and "--" not in number and ">" not in number:
        return f"<!-- {page} p.{number} -->"
    return f"<!-- {page} -->"


def list_item_parts(text: str) -> tuple[str, str]:
    """箇条の印と本文を分ける。番号の印は元の表記を残す。"""
    text = _lf(text)
    if text[0] in BULLET_MARKS:
        return "- ", text[1:].lstrip()
    match = ORDERED_ITEM_RE.match(text)
    if match:
        return match[0], text[match.end():]
    return "- ", text


def _list_item(text: str) -> str:
    marker, content = list_item_parts(text)
    return marker + _escape(content)


def _code_block(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    text = _lf(text)
    newline = "" if text.endswith("\n") else "\n"
    return f"{fence}\n{text}{newline}{fence}"


def _table(rows: list[list[str]], texts: list[str]) -> str:
    """GFM の表を作る。結合セルは Haiku の応答で表せないため扱わない。"""
    if not any(cell.strip() for row in rows for cell in row):
        return "<br>".join(_escape(text.strip()) for text in texts)
    width = max(map(len, rows))
    result = []
    for index, row in enumerate(rows):
        cells = [_escape(cell.strip()).replace("\n", "<br>") for cell in row]
        result.append("| " + " | ".join(cells + [""] * (width - len(cells))) + " |")
        if index == 0:
            result.append("| " + " | ".join(["---"] * width) + " |")
    return "\n".join(result)


def _figure_alt(blocks: list[dict], texts: list[str], index: int) -> str:
    for adjacent in (index + 1, index - 1):
        if 0 <= adjacent < len(blocks) and blocks[adjacent]["kind"] == "caption":
            return _lf(texts[adjacent]).replace("\n", " ")
    return ""


def _render_haiku(
    page: str, lines: list[dict], blocks: list[dict], html: PageHTMLParser,
    source_figures: Path, book: BookBlocks, output_name: str,
) -> Page:
    line_texts = {line["id"]: line["text"] for line in lines}
    block_lines = [
        [line_texts.pop(line_id) for line_id in block["line_ids"] if line_id in line_texts]
        for block in blocks
    ]
    texts = [rebuild._join_lines(group) for group in block_lines]
    source = PageSource(page)
    result = Page(source)
    for index, (block, text) in enumerate(zip(blocks, texts)):
        kind = block["kind"]
        if kind == "page_number":
            source.number = block["text"].strip() or text
        if kind in rebuild.RUNNING_KINDS:
            continue
        item = Block(kind, source, text)
        if kind == "heading":
            item.heading_level = block["heading_level"]
            item.text = rebuild.HEADING_NUMBER_RE.sub(r"\1 ", text)
        elif kind == "code":
            item.text = block["text"] if block["text"].strip() else "\n".join(block_lines[index])
        elif kind == "equation":
            item.latex = _lf(block["latex"]).strip()
        elif kind == "table":
            item.rows = block["table_rows"]
            item.ocr_lines = block_lines[index]
        elif kind == "figure":
            name = html.figures.get(str(index))
            if name and (source_figures / name).is_file():
                book.figures.add(name)
                item.alt = _figure_alt(blocks, texts, index)
                item.image = f"figures/{name}"
            elif text:
                book.warnings.append(f"{page}: 図の画像がないため、図の中の OCR の文字を載せました")
            else:
                book.warnings.append(f"{page}: 図の画像がないため {output_name} に入れませんでした")
        if kind == "footnote":
            if text:
                result.tail.append(item)
        else:
            result.body.append(item)
    if line_texts:
        result.tail.append(Block("unplaced", source, rebuild._join_lines(list(line_texts.values()))))
    return result


def _render_fallback(
    book: Path, page: str, lines: list[dict], *, fallback_image: str | None, image_sha256: str,
) -> Page:
    source = PageSource(page)
    jpeg = f"html/{page}.fallback.jpg"
    use_jpeg = fallback_image == page_input.fallback_image_input(image_sha256) and (book / jpeg).is_file()
    image = jpeg if use_jpeg else f"pages/{page}.png"
    block = Block("fallback", source, image=image)
    result = Page(source, [block])
    if not lines:
        return result
    height = median(line["box"][3] - line["box"][1] for line in lines)
    group: list[str] = []
    previous_bottom = lines[0]["box"][1]
    for line in lines:
        if line["box"][1] - previous_bottom > height:
            block.ocr_lines.append(rebuild._join_lines(group))
            group = []
        group.append(line["text"])
        previous_bottom = line["box"][3]
    block.ocr_lines.append(rebuild._join_lines(group))
    return result


def _join_pages(pages: list[Page]) -> list[Block]:
    blocks: list[Block] = []
    paragraph = None
    for page in pages:
        body = page.body
        first = body[0] if body else None
        if (
            paragraph is not None and first is not None and first.kind == "paragraph"
            and first.text and paragraph.text[-1] not in SENTENCE_ENDINGS
        ):
            if rebuild.ALNUM_RE.fullmatch(paragraph.text[-1]) and rebuild.ALNUM_RE.fullmatch(first.text[0]):
                paragraph.text += " "
            paragraph.page_breaks.append(PageBreak(len(paragraph.text), page.source))
            paragraph.text += first.text
            remaining = body[1:]
        else:
            blocks.append(Block("page_marker", page.source))
            remaining = body
            paragraph = None
        blocks.extend(remaining)
        if remaining:
            last = remaining[-1]
            paragraph = last if last.kind == "paragraph" and last.text else None
        blocks.extend(page.tail)
    return blocks


def _markdown_parts(block: Block) -> list[str]:
    kind, text = block.kind, block.text
    if kind == "page_marker":
        return [_page_marker(block.source)]
    if kind == "paragraph":
        parts = []
        start = 0
        for boundary in block.page_breaks:
            parts.extend((_escape(text[start:boundary.offset]), _page_marker(boundary.source)))
            start = boundary.offset
        parts.append(_escape(text[start:]))
        return ["".join(parts)]
    if kind == "heading" and text:
        return ["#" * block.heading_level + " " + _escape_inline(text)]
    if kind == "list_item" and text:
        return [_list_item(text)]
    if kind == "code" and text:
        return [_code_block(text)]
    if kind == "equation" and block.latex:
        return [f"$$\n{block.latex}\n$$"]
    if kind == "table":
        return [_table(block.rows, block.ocr_lines)]
    if kind == "figure" and block.image:
        alt = re.sub(r"[\\\[\]&]", r"\\\g<0>", block.alt)
        return [f"![{alt}]({block.image})"]
    if kind == "footnote":
        return ["\n".join("> " + part for part in _escape(text).split("\n"))]
    if kind == "unplaced":
        return ["<!-- 未配置の OCR 行 -->", _escape(text)]
    if kind == "fallback":
        return [FALLBACK_NOTE, *(_escape(line) for line in block.ocr_lines)]
    return [_escape(text)]


def _book_markdown(blocks: list[Block]) -> str:
    parts = []
    previous_kind = ""
    for block in blocks:
        for text in filter(None, _markdown_parts(block)):
            if parts:
                parts.append("\n" if block.kind == previous_kind == "list_item" else "\n\n")
            parts.append(text)
            previous_kind = block.kind
    return "".join(parts) + "\n"


def _repair_command(args: argparse.Namespace, script: str, page_ids: list[str]) -> str:
    numbers = ",".join(dict.fromkeys(page_id[:4] for page_id in page_ids))
    return f"uv run skills/book-scan/scripts/{script}.py --book={args.book} --pages {numbers} --force"


def rebuild_guidance(args: argparse.Namespace, page_ids: list[str], *, ocr: str = "") -> str:
    command = _repair_command(args, "rebuild", page_ids)
    return f"{ocr}{command} で作り直してください。"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("markdown", description="ページごとの再現結果を Markdown にまとめる")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR または リポジトリ直下の books）")
    parser.add_argument("--force", action="store_true", help="互換用の指定。Markdown は毎回作り直す")
    return parser.parse_args(argv)


def book_blocks(book: Path, *, output_name: str = "Markdown") -> BookBlocks:
    """保存済みの再現結果を検査し、本の順に未エスケープのブロックを返す。"""
    result = BookBlocks(ordered_pages(book))
    html_dir = book / "html"
    source_figures = book / "figures"
    pages: list[Page] = []

    try:
        for page in result.page_ids:
            image = book / "pages" / f"{page}.png"
            try:
                width, height = _png_size(image)
                image_sha256 = page_input.page_sha256(image)
            except (OSError, ValueError):
                result.fail(page, "invalid_input")
                result.invalid_images.append(page)
                continue
            try:
                lines = _read_layout(book / "layout" / f"{page}.json", image_sha256)
                expected_input = page_input.html_input(image_sha256, lines)
            except (OSError, ValueError):
                result.fail(page, "invalid_input")
                result.invalid_layouts.append(page)
                continue

            html_path = html_dir / f"{page}.html"
            try:
                html_text = html_path.read_text(encoding="utf-8-sig")
            except (FileNotFoundError, IsADirectoryError):
                result.fail(page, "missing")
                continue
            except (OSError, ValueError):
                result.fail(page, "stale")
                continue
            html = PageHTMLParser()
            html.feed(html_text)
            html.close()
            if html.rebuild_input is None:
                result.fail(page, "unrecorded")
                continue
            if html.rebuild_input != expected_input:
                result.fail(page, "stale")
                continue

            data, reason = None, "画像のページ"
            if html.haiku:
                hashes = {"page_sha256": image_sha256, "layout_sha256": page_input.layout_sha256(lines)}
                data, _, digest_or_reason = rebuild._read_saved_response(html_dir, page, width, height, hashes)
                if data is None:
                    reason = digest_or_reason
                    result.warnings.append(f"{page}: {reason}。OCR の文字を載せました")
                elif html.haiku_response is None:
                    result.unverified.append(page)
                elif html.haiku_response != digest_or_reason:
                    result.fail(page, "stale")
                    continue
            if data is None:
                result.fallback.append(cli.failure(page, reason))
                pages.append(_render_fallback(
                    book, page, lines, fallback_image=html.fallback_image, image_sha256=image_sha256,
                ))
            else:
                pages.append(_render_haiku(page, lines, data["blocks"], html, source_figures, result, output_name))
        if not result.failed:
            result.blocks = _join_pages(pages)
    except Exception as exc:
        result.read_error = cli.japanese_reason("処理に失敗しました", cli.safe_message(exc))

    if result.unverified:
        result.warnings.append(
            f"{len(result.unverified)} ページの再現 HTML に Haiku の応答の記録がないため、図の対応を確かめていません。"
            "rebuild.py を --force --reuse で実行すると、費用をかけずに記録を付けられます"
        )
    return result


def book_input_error(
    result: BookBlocks, args: argparse.Namespace, *, output_name: str, script: str,
) -> str | None:
    if result.read_error:
        return result.read_error
    if not result.page_ids:
        return f"{args.book}/pages にページ画像がありません"
    if not result.failed:
        return None
    error = f"ページの入力を確認できないため {output_name} を書き出せません。"
    if result.invalid_images:
        command = _repair_command(args, "correct", result.invalid_images)
        error += f"{command} から作り直してください。その後、ocr.py と rebuild.py も実行してください。"
    if result.invalid_layouts:
        error += rebuild_guidance(args, result.invalid_layouts, ocr="ocr.py からやり直し、")
    invalid = set(result.problems["invalid_input"])
    invalid_html = [item["page"] for item in result.failed if item["page"] not in invalid]
    if invalid_html:
        error += rebuild_guidance(args, invalid_html)
    error += "元の実行で --no-haiku や --llm を指定していた場合は、rebuild.py に同じ指定を付けてください。"
    if args.books_dir is not None:
        error += f"{script} と同じ --books-dir を付けてください。"
    return error


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = cli.resolve_books_dir(args.books_dir) / args.book
    result = book_blocks(book)
    error = book_input_error(result, args, output_name="Markdown", script="markdown")
    output = None
    md_bytes = 0
    try:
        if error is None:
            markdown = _book_markdown(result.blocks)
            path = book / OUTPUT
            destination = path.parent / "figures"
            destination.mkdir(parents=True, exist_ok=True)
            for name in sorted(result.figures):
                target = destination / name
                data = (book / "figures" / name).read_bytes()
                if not target.is_file() or target.read_bytes() != data:
                    rebuild._write_bytes(target, data)
            rebuild._write_text(path, markdown)
            output = OUTPUT
            md_bytes = len(markdown.encode("utf-8"))
            for target in destination.iterdir():
                if FIGURE_NAME_RE.fullmatch(target.name) and target.name not in result.figures and target.is_file():
                    target.unlink(missing_ok=True)
    except Exception as exc:
        error = cli.japanese_reason("処理に失敗しました", cli.safe_message(exc))

    return cli.emit_summary(
        "markdown", args.book, started, pages=result.page_ids, failed=result.failed, warnings=result.warnings,
        error=error, output=output, figures=len(result.figures) if output else 0,
        fallback=result.fallback, unverified=result.unverified, md_bytes=md_bytes, **result.problems,
    )


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli("markdown", argv, parse_args, run, failure_details=EMPTY_DETAILS)


if __name__ == "__main__":
    sys.exit(main())
