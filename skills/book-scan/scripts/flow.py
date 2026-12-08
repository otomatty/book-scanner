# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""本の本文を、指定した用紙に流し込める 1 本の HTML にする。"""
from __future__ import annotations

import argparse
import sys
import time
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli  # noqa: E402
import katex_assets  # noqa: E402
import markdown  # noqa: E402
import rebuild  # noqa: E402

PAPER_SIZES = {"A4": (210, 297), "A5": (148, 210), "B5": (182, 257), "Letter": (215.9, 279.4)}
DEFAULT_PAPER = "A4"
VERTICAL_MARGIN_MM = 20
HORIZONTAL_MARGIN_MM = 18
BODY_SIZE_PT = 10.5
LINE_HEIGHT = 1.7
HEADING_SCALES = (1.6, 1.35, 1.15, 1.05)
NOTE_SCALE = 0.85
CODE_SCALE = 0.9
UNPLACED_SCALE = 0.75
OUTPUT = "pdf/book.flow.html"

HEADING_CSS = "\n".join(
    f"h{level} {{ font-size: {scale}em; }}" for level, scale in enumerate(HEADING_SCALES, 1)
)
CSS = f"""\
body {{ margin: 0; font: {BODY_SIZE_PT}pt/{LINE_HEIGHT} serif; overflow-wrap: anywhere; }}
p {{ margin: 0 0 0.75em; text-indent: 1em; }}
h1, h2, h3, h4 {{ font-weight: bold; break-after: avoid; }}
{HEADING_CSS}
.caption, .footnote {{ font-size: {NOTE_SCALE}em; text-indent: 0; }}
.unplaced {{ font-size: {UNPLACED_SCALE}em; text-indent: 0; color: #555; }}
pre {{ font: {CODE_SCALE}em/{LINE_HEIGHT} monospace; white-space: pre-wrap; border: 1px solid #ccc; padding: 0.5em; }}
table {{ width: 100%; table-layout: fixed; border-collapse: collapse; margin: 0 0 0.75em; }}
th, td {{ border: 1px solid #aaa; padding: 0.25em 0.5em; text-align: start; }}
tr {{ break-inside: avoid; }}
figure {{ position: relative; margin: 0 0 0.75em; break-inside: avoid; }}
figure img {{ display: block; max-width: 100%; max-height: var(--content-height); height: auto; }}
.fallback {{ margin: 0; }}
.fallback img {{ width: 100%; object-fit: contain; }}
.math {{ white-space: pre-wrap; overflow-wrap: anywhere; }}
.math .katex-display, .math .katex {{ white-space: nowrap; overflow-wrap: normal; }}
.math-fit {{ display: block; }}
.ocr-hidden {{ position: absolute; inset: 0; color: transparent; font-size: 1px; white-space: pre-wrap; }}
"""


def _table(block: markdown.Block) -> str:
    if not any(cell.strip() for row in block.rows for cell in row):
        lines = "<br>".join(escape(line.strip()) for line in block.ocr_lines)
        return f'<p class="table-text">{lines}</p>' if lines else ""
    width = max(map(len, block.rows))
    rows = []
    for index, row in enumerate(block.rows):
        tag = "th" if index == 0 else "td"
        cells = [
            escape(markdown._lf(cell.strip())).replace("\n", "<br>")
            for cell in row + [""] * (width - len(row))
        ]
        rows.append("<tr>" + "".join(f"<{tag}>{cell}</{tag}>" for cell in cells) + "</tr>")
    return "<table><thead>" + rows[0] + "</thead><tbody>" + "".join(rows[1:]) + "</tbody></table>"


def _render_block(block: markdown.Block) -> str:
    kind, text = block.kind, escape(block.text)
    if kind == "fallback":
        ocr = escape("\n".join(block.ocr_lines))
        return (
            f'<figure class="fallback"><img src="../{escape(block.image)}" alt="">'
            f'<span class="ocr-hidden">{ocr}</span></figure>'
        )
    if kind == "figure" and block.image:
        ocr = f'<span class="ocr-hidden">{text}</span>' if text else ""
        return f'<figure><img src="../{escape(block.image)}" alt="{escape(block.alt)}">{ocr}</figure>'
    if kind == "equation" and block.latex:
        latex = escape(block.latex)
        return f'<div class="math" data-latex="{latex}">{latex}</div>'
    if kind == "table":
        return _table(block)
    if not text:
        return ""
    if kind == "heading":
        return f"<h{block.heading_level}>{text}</h{block.heading_level}>"
    if kind == "code":
        return f"<pre><code>{text}</code></pre>"
    if kind == "footnote":
        return f'<aside class="footnote">{text}</aside>'
    if kind in {"caption", "unplaced"}:
        return f'<p class="{kind}">{text}</p>'
    return f"<p>{text}</p>"


def _render_blocks(blocks: list[markdown.Block]) -> str:
    parts = []
    list_tag = ""
    for block in blocks:
        if block.kind == "page_marker":
            continue
        if block.kind == "list_item":
            if not block.text:
                continue
            marker, content = markdown.list_item_parts(block.text)
            tag = "ul" if marker == "- " else "ol"
            value = f' value="{marker.strip()[:-1]}"' if tag == "ol" else ""
            rendered = f"<li{value}>{escape(content)}</li>"
        else:
            rendered = _render_block(block)
            if not rendered:
                continue
            tag = ""
        if tag != list_tag:
            if list_tag:
                parts.append(f"</{list_tag}>")
            if tag:
                parts.append(f"<{tag}>")
            list_tag = tag
        parts.append(rendered)
    if list_tag:
        parts.append(f"</{list_tag}>")
    return "\n".join(parts)


def _ready_script(load_katex: bool) -> str:
    # 再現 HTML の KaTeX 描画を共有し、本文は指定の文字サイズで印刷する。
    render = rebuild.KATEX_RENDER if load_katex else "Promise.resolve()"
    return f"""\
<script>
(() => {{
  const timeout = setTimeout(ready, 10000);
  function ready() {{
    clearTimeout(timeout);
    window.__pageReady = true;
  }}
  // 本文の幅を超える数式は、収まるまで縮めて印（data-scaled）を付ける。KaTeX が使えず文字のままの数式は触らない。
  function fitMath() {{
    for (const el of document.querySelectorAll(".math")) {{
      if (!el.querySelector(".katex") || el.scrollWidth <= el.clientWidth + 1) continue;
      const scale = Math.floor(el.clientWidth / el.scrollWidth * 1000) / 1000;
      if (!(scale > 0)) continue;
      const fit = document.createElement("span");
      fit.className = "math-fit";
      fit.style.zoom = String(scale);
      fit.append(...el.childNodes);
      el.append(fit);
      el.dataset.scaled = scale.toFixed(2);
    }}
  }}
  {render}.catch(() => {{}}).then(() => {{
    try {{ fitMath(); }} catch (error) {{}}
    const images = Array.from(document.images, img => img.decode().catch(() => {{}}));
    return Promise.all([document.fonts.ready, ...images]);
  }}).then(ready, ready);
}})();
</script>
"""


def build_flow_html(
    book: Path, paper: str = DEFAULT_PAPER, *, books_dir: str | None = None,
) -> tuple[str, dict]:
    """書き出し先 pdf/book.flow.html を基準にした HTML と要約を返す。"""
    if paper not in PAPER_SIZES:
        raise ValueError(f"用紙は {', '.join(PAPER_SIZES)} のいずれかを指定してください")
    width, height = PAPER_SIZES[paper]
    result = markdown.book_blocks(book, output_name="HTML")
    args = argparse.Namespace(book=book.name, books_dir=books_dir)
    error = markdown.book_input_error(result, args, output_name="HTML", script="flow")
    summary = {
        "paper": paper, "pages": result.page_ids, "included_pages": [] if error else result.page_ids,
        "figures": [] if error else sorted(result.figures), "fallback": result.fallback,
        "failed": result.failed, "warnings": result.warnings, "unverified": result.unverified,
        "error": error, **result.problems,
    }
    if error:
        return "", summary

    load_katex = False
    if any(block.kind == "equation" and block.latex for block in result.blocks):
        reason = katex_assets.install_for_book(book)
        load_katex = reason is None
        if reason is not None:
            result.warnings.append(f"KaTeX を取得できなかったので LaTeX の文字を載せました（{reason}）")

    html = f"""\
<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<title>{escape(book.name)}</title>
<style>
@page {{ size: {width}mm {height}mm; margin: {VERTICAL_MARGIN_MM}mm {HORIZONTAL_MARGIN_MM}mm; }}
:root {{ --content-height: {height - 2 * VERTICAL_MARGIN_MM:g}mm; }}
body {{ width: {width - 2 * HORIZONTAL_MARGIN_MM:g}mm; }}
{CSS}</style>
</head>
<body>
{_render_blocks(result.blocks)}
{_ready_script(load_katex)}</body>
</html>
"""
    return html, summary


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("flow", description="1 冊を用紙に流し込む HTML を作る")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR またはリポジトリ直下の books）")
    parser.add_argument("--paper", choices=PAPER_SIZES, default=DEFAULT_PAPER, help="用紙（既定は A4）")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = cli.resolve_books_dir(args.books_dir) / args.book
    html, summary = build_flow_html(book, args.paper, books_dir=args.books_dir)
    output = None
    if html:
        path = book / OUTPUT
        path.parent.mkdir(parents=True, exist_ok=True)
        rebuild._write_text(path, html)
        output = OUTPUT
    return cli.emit_summary("flow", args.book, started, output=output, **summary)


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli("flow", argv, parse_args, run, failure_details={"output": None})


if __name__ == "__main__":
    sys.exit(main())
