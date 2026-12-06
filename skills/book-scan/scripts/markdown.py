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
class Page:
    marker: str
    body: list[tuple[str, str]] = field(default_factory=list)
    tail: list[tuple[str, str]] = field(default_factory=list)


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


def _page_marker(page: str, number: str = "") -> str:
    number = " ".join(_lf(number).strip().split("\n"))
    if number and "--" not in number and ">" not in number:
        return f"<!-- {page} p.{number} -->"
    return f"<!-- {page} -->"


def _list_item(text: str) -> str:
    text = _lf(text)
    if text[0] in BULLET_MARKS:
        return "- " + _escape(text[1:].lstrip())
    match = ORDERED_ITEM_RE.match(text)
    if match:
        return match[0] + _escape(text[match.end():])
    return "- " + _escape(text)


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
            return re.sub(r"[\\\[\]&]", r"\\\g<0>", _lf(texts[adjacent]).replace("\n", " "))
    return ""


def _render_haiku(
    page: str, lines: list[dict], blocks: list[dict], html: PageHTMLParser,
    source_figures: Path, figures: set[str], warnings: list[str],
) -> Page:
    line_texts = {line["id"]: line["text"] for line in lines}
    block_lines = [
        [line_texts.pop(line_id) for line_id in block["line_ids"] if line_id in line_texts]
        for block in blocks
    ]
    texts = [rebuild._join_lines(group) for group in block_lines]
    result = Page(_page_marker(page))
    for index, (block, text) in enumerate(zip(blocks, texts)):
        kind = block["kind"]
        if kind == "page_number":
            result.marker = _page_marker(page, block["text"].strip() or text)
        if kind in rebuild.RUNNING_KINDS:
            continue
        if kind == "footnote":
            if text:
                quote = "\n".join("> " + part for part in _escape(text).split("\n"))
                result.tail.append(("footnote", quote))
            continue
        if kind == "heading":
            number_spaced = rebuild.HEADING_NUMBER_RE.sub(r"\1 ", text)
            text = "#" * block["heading_level"] + " " + _escape_inline(number_spaced) if text else ""
        elif kind == "list_item":
            text = _list_item(text) if text else ""
        elif kind == "code":
            code = block["text"] if block["text"].strip() else "\n".join(block_lines[index])
            text = _code_block(code) if code else ""
        elif kind == "equation" and block["latex"].strip():
            text = f"$$\n{_lf(block['latex']).strip()}\n$$"
        elif kind == "table":
            text = _table(block["table_rows"], block_lines[index])
        elif kind == "figure":
            name = html.figures.get(str(index))
            if name and (source_figures / name).is_file():
                figures.add(name)
                alt = _figure_alt(blocks, texts, index)
                text = f"![{alt}](figures/{name})"
            elif text:
                text = _escape(text)
                warnings.append(f"{page}: 図の画像がないため、図の中の OCR の文字を載せました")
            else:
                warnings.append(f"{page}: 図の画像がないため Markdown に入れませんでした")
        elif kind != "paragraph":
            text = _escape(text)
        result.body.append((kind, text))
    if line_texts:
        result.tail.append(("comment", "<!-- 未配置の OCR 行 -->"))
        result.tail.append(("unplaced", _escape(rebuild._join_lines(list(line_texts.values())))))
    return result


def _render_fallback(page: str, lines: list[dict]) -> Page:
    result = Page(_page_marker(page), [("note", FALLBACK_NOTE)])
    if not lines:
        return result
    height = median(line["box"][3] - line["box"][1] for line in lines)
    group: list[str] = []
    previous_bottom = lines[0]["box"][1]
    for line in lines:
        if line["box"][1] - previous_bottom > height:
            result.body.append(("ocr", _escape(rebuild._join_lines(group))))
            group = []
        group.append(line["text"])
        previous_bottom = line["box"][3]
    result.body.append(("ocr", _escape(rebuild._join_lines(group))))
    return result


def _book_markdown(pages: list[Page]) -> str:
    blocks: list[tuple[str, str]] = []
    previous = ("", "")
    # 脚注などを追加した後でも、次ページから続く段落を元の位置で伸ばせるようにする。
    paragraph_index = None
    for page in pages:
        body = page.body
        prev_kind, prev_text = previous
        first_kind, first_text = body[0] if body else ("", "")
        if (
            paragraph_index is not None and first_kind == prev_kind == "paragraph"
            and first_text and prev_text[-1] not in SENTENCE_ENDINGS
        ):
            separator = (
                " " if rebuild.ALNUM_RE.fullmatch(prev_text[-1])
                and rebuild.ALNUM_RE.fullmatch(first_text[0]) else ""
            )
            kind, text = blocks[paragraph_index]
            blocks[paragraph_index] = (kind, text + separator + page.marker + _escape(first_text))
            remaining = body[1:]
        else:
            blocks.append(("comment", page.marker))
            remaining = body
            paragraph_index = None
        for kind, text in remaining:
            if text:
                blocks.append((kind, _escape(text) if kind == "paragraph" else text))
        previous = body[-1] if body else ("", "")
        if remaining:
            paragraph_index = len(blocks) - 1 if previous[0] == "paragraph" and previous[1] else None
        blocks.extend((kind, text) for kind, text in page.tail if text)

    parts = []
    previous_kind = ""
    for kind, text in blocks:
        if parts:
            parts.append("\n" if kind == previous_kind == "list_item" else "\n\n")
        parts.append(text)
        previous_kind = kind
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


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = cli.resolve_books_dir(args.books_dir) / args.book
    page_ids = ordered_pages(book)
    html_dir = book / "html"
    source_figures = book / "figures"
    failed, warnings, fallback, unverified = [], [], [], []
    problems = {status: [] for status in FAILURE_REASONS}
    invalid_images, invalid_layouts = [], []
    pages: list[Page] = []
    figures: set[str] = set()
    output = None
    md_bytes = 0
    error = None

    def fail(page: str, status: str) -> None:
        problems[status].append(page)
        failed.append(cli.failure(page, FAILURE_REASONS[status]))

    try:
        for page in page_ids:
            image = book / "pages" / f"{page}.png"
            try:
                width, height = _png_size(image)
                image_sha256 = page_input.page_sha256(image)
            except (OSError, ValueError):
                fail(page, "invalid_input")
                invalid_images.append(page)
                continue
            try:
                lines = _read_layout(book / "layout" / f"{page}.json", image_sha256)
                expected_input = page_input.html_input(image_sha256, lines)
            except (OSError, ValueError):
                fail(page, "invalid_input")
                invalid_layouts.append(page)
                continue

            html_path = html_dir / f"{page}.html"
            try:
                html_text = html_path.read_text(encoding="utf-8-sig")
            except (FileNotFoundError, IsADirectoryError):
                fail(page, "missing")
                continue
            except (OSError, ValueError):
                fail(page, "stale")
                continue
            html = PageHTMLParser()
            html.feed(html_text)
            html.close()
            if html.rebuild_input is None:
                fail(page, "unrecorded")
                continue
            if html.rebuild_input != expected_input:
                fail(page, "stale")
                continue

            data, reason = None, "画像のページ"
            if html.haiku:
                hashes = {"page_sha256": image_sha256, "layout_sha256": page_input.layout_sha256(lines)}
                data, _, digest_or_reason = rebuild._read_saved_response(html_dir, page, width, height, hashes)
                if data is None:
                    reason = digest_or_reason
                    warnings.append(f"{page}: {reason}。OCR の文字を載せました")
                elif html.haiku_response is None:
                    unverified.append(page)
                elif html.haiku_response != digest_or_reason:
                    fail(page, "stale")
                    continue
            if data is None:
                fallback.append(cli.failure(page, reason))
                pages.append(_render_fallback(page, lines))
            else:
                pages.append(_render_haiku(page, lines, data["blocks"], html, source_figures, figures, warnings))

        if not page_ids:
            error = f"{args.book}/pages にページ画像がありません"
        elif failed:
            error = "ページの入力を確認できないため Markdown を書き出せません。"
            if invalid_images:
                command = _repair_command(args, "correct", invalid_images)
                error += f"{command} から作り直してください。その後、ocr.py と rebuild.py も実行してください。"
            if invalid_layouts:
                error += rebuild_guidance(args, invalid_layouts, ocr="ocr.py からやり直し、")
            invalid = set(problems["invalid_input"])
            invalid_html = [item["page"] for item in failed if item["page"] not in invalid]
            if invalid_html:
                error += rebuild_guidance(args, invalid_html)
            error += "元の実行で --no-haiku や --llm を指定していた場合は、rebuild.py に同じ指定を付けてください。"
            if args.books_dir is not None:
                error += "markdown と同じ --books-dir を付けてください。"
        else:
            markdown = _book_markdown(pages)
            path = book / OUTPUT
            destination = path.parent / "figures"
            destination.mkdir(parents=True, exist_ok=True)
            for name in sorted(figures):
                target = destination / name
                data = (source_figures / name).read_bytes()
                if not target.is_file() or target.read_bytes() != data:
                    rebuild._write_bytes(target, data)
            rebuild._write_text(path, markdown)
            output = OUTPUT
            md_bytes = len(markdown.encode("utf-8"))
            for target in destination.iterdir():
                if FIGURE_NAME_RE.fullmatch(target.name) and target.name not in figures and target.is_file():
                    target.unlink(missing_ok=True)
    except Exception as exc:
        error = cli.japanese_reason("処理に失敗しました", cli.safe_message(exc))

    if unverified:
        warnings.append(
            f"{len(unverified)} ページの再現 HTML に Haiku の応答の記録がないため、図の対応を確かめていません。"
            "rebuild.py を --force --reuse で実行すると、費用をかけずに記録を付けられます"
        )
    return cli.emit_summary(
        "markdown", args.book, started, pages=page_ids, failed=failed, warnings=warnings,
        error=error, output=output, figures=len(figures) if output else 0,
        fallback=fallback, unverified=unverified, md_bytes=md_bytes, **problems,
    )


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli("markdown", argv, parse_args, run, failure_details=EMPTY_DETAILS)


if __name__ == "__main__":
    sys.exit(main())
