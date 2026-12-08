# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""補正済みのページ画像と OCR から HTML を組み立てる。"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import tempfile
import time
import unicodedata
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from statistics import median

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli  # noqa: E402
import katex_assets  # noqa: E402
import llm  # noqa: E402
import page_input  # noqa: E402

PX_PER_MM = 11.7
PAGE_MARGIN_X_MM = 15.0
PAGE_MARGIN_Y_MM = 12.0
FIGURE_JPEG_QUALITY = 90
FALLBACK_TILE = 32
FALLBACK_TILE_PERCENTILE = 90
FALLBACK_PAPER_PERCENTILE = 75
FALLBACK_PAPER_RATIO = 0.92
FALLBACK_FILL_SIGMA = 3.0
FALLBACK_MIN_WEIGHT = 1e-3
FALLBACK_SMOOTH_SIGMA = 1.0
FALLBACK_BLACK_LEVEL = 40
FALLBACK_WHITE_LEVEL = 215
FALLBACK_JPEG_QUALITY = 85
PAGE_ID_RE = re.compile(r"[0-9]{4}[LR]?")
ALNUM_RE = re.compile(r"[A-Za-z0-9Ａ-Ｚａ-ｚ０-９]")
ASCII_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
HEADING_NUMBER_RE = re.compile(r"^([0-9０-９]+(?:[.．][0-9０-９]+)*[.．]?)(?=[^\s\d.．\-－−])")
BODY_KINDS = ("paragraph", "list_item")
RUNNING_KINDS = ("running_head", "page_number")
TRANSCRIBED_KINDS = ("code", *RUNNING_KINDS)
SMALL_TEXT_SCALE = 0.8
DEFAULT_LINE_HEIGHT = 1.5
CODE_PADDING_EM = 0.5
FIT_SCALE_STEP = 0.99
KINDS = [
    "heading", "paragraph", "list_item", "code", "equation", "table",
    "figure", "caption", "footnote", "page_number", "running_head", "other",
]
BLOCK_PROPERTIES = {
    "kind": {"type": "string", "enum": KINDS},
    "line_ids": {"type": "array", "items": {"type": "string"}},
    "text": {"type": "string"},
    "heading_level": {"type": "integer"},
    "latex": {"type": "string"},
    "table_rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
    "box": {"type": "array", "items": {"type": "integer"}},
}
SCHEMA = {
    "type": "object",
    "properties": {
        "blocks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": BLOCK_PROPERTIES,
                "required": list(BLOCK_PROPERTIES),
                "additionalProperties": False,
            },
        },
    },
    "required": ["blocks"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """\
画像は技術書の 1 ページです。OCR の各行を ID、矩形座標、信頼度、本文の順にタブ区切りで渡します。
ページを領域に分け、種類を判定し、blocks を読む順に並べてください。各領域の line_ids も読む順に並べてください。
本文は OCR の行を line_ids で参照し、書き直さないでください。すべての OCR 行をちょうど 1 つの領域に入れ、図の中の文字は figure に入れてください。
heading_level は見出しなら 1〜4、それ以外は 0 にしてください。数式は $ で囲わず LaTeX を latex に入れ、それ以外は空文字にしてください。
表はセルの文字を table_rows の二次元配列に入れ、それ以外は空配列にしてください。
写真、図版、グラフは figure にし、図の中の文字も含めた矩形を box に入れてください。
box は送った画像の画素座標 [x0,y0,x1,y1] です。figure と table には必ず入れ、ほかの領域で分からない場合は空配列にしてください。
コードは画像に印刷されているとおりに text に書き起こしてください。字下げの空白、木構造の罫線（├ └ │ ─ など）、記号を省かず、行は改行（\\n）で区切ってください。対応する OCR 行は line_ids で参照してください。
柱（ページ上部の章名や節名）とページ番号は、OCR の行がなくても画像から読み、それぞれ 1 つの領域にして text に文字を、box に矩形を入れてください。対応する OCR 行がなければ line_ids は空配列にしてください。
code、running_head、page_number 以外の text は空文字にしてください。
"""

OCR_SCRIPT = """\
<script>
function fitOcrText() {
  for (const box of document.querySelectorAll(".ocr-box")) {
    const text = box.firstElementChild;
    const rect = box.getBoundingClientRect();
    const vertical = box.dataset.vertical === "true";
    const length = vertical ? text.scrollHeight : text.scrollWidth;
    if (length > 0) {
      const scale = (vertical ? rect.height : rect.width) / length;
      text.style.transform = vertical ? `scale(1, ${scale})` : `scale(${scale}, 1)`;
    }
  }
}
</script>
"""

FALLBACK_SCRIPT = """\
<script>
Promise.all([document.fonts.ready, ...Array.from(document.images, img => img.decode().catch(() => {}))])
  .then(() => {
    fitOcrText();
    window.__pageReady = true;
  });
</script>
"""

KATEX_RENDER = """\
Promise.resolve().then(async () => {
    const style = document.createElement("link");
    style.rel = "stylesheet";
    style.href = "../katex/katex.min.css";
    const script = document.createElement("script");
    script.src = "../katex/katex.min.js";
    function load(asset) {
      return new Promise((resolve, reject) => {
        asset.onload = resolve;
        asset.onerror = reject;
        document.head.append(asset);
      });
    }
    await Promise.all([load(style), load(script)]);
    if (window.__pageReady) return;
    for (const el of document.querySelectorAll(".math")) {
      const rendered = document.createElement("div");
      window.katex.render(el.dataset.latex, rendered, {displayMode: true, throwOnError: false});
      if (!rendered.querySelector(".katex-error")) {
        el.replaceChildren(...rendered.childNodes);
      }
    }
  })"""


def _haiku_script(load_katex: bool) -> str:
    render = KATEX_RENDER if load_katex else "Promise.resolve()"
    return f"""\
<script>
(() => {{
  const timeout = setTimeout(ready, 10000);
  function ready() {{
    if (window.__pageReady) return;
    clearTimeout(timeout);
    const page = document.querySelector(".page");
    const blocks = Array.from(page.querySelectorAll("pre, table"));
    const overflows = () =>
      page.scrollHeight > page.clientHeight + 1 ||
      page.scrollWidth > page.clientWidth + 1 ||
      blocks.some(block => block.scrollWidth > block.clientWidth + 1);
    const pageStyle = getComputedStyle(page);
    const originalSize = parseFloat(pageStyle.fontSize);
    const lineHeight = page.style.lineHeight ? parseFloat(pageStyle.lineHeight) : null;
    let scale = 1;
    while (scale > 0.6 && overflows()) {{
      scale = Math.max(0.6, scale * {FIT_SCALE_STEP});
      page.style.fontSize = (originalSize * scale) + "px";
      if (lineHeight !== null) page.style.lineHeight = (lineHeight * scale) + "px";
    }}
    if (overflows()) document.body.dataset.overflow = "1";
    document.body.dataset.fitScale = String(scale);
    fitOcrText();
    window.__pageReady = true;
  }}
  {render}.catch(() => {{}}).then(() => {{
    // 画像とフォントの寸法が決まってから、はみ出しを測る。
    const images = Array.from(document.images, img => img.decode().catch(() => {{}}));
    return Promise.all([document.fonts.ready, ...images]);
  }}).then(ready, ready);
}})();
</script>
"""

BASE_CSS = """\
body { margin: 0; }
@page { margin: 0; }
.page { position: relative; box-sizing: border-box; overflow: hidden; }
"""
FLOW_CSS = f"""\
.page {{ display: flex; flex-direction: column; line-height: {DEFAULT_LINE_HEIGHT}; }}
.page > *, .footnotes > *, .bottom-running > * {{ flex: none; margin: 0; }}
.page > table {{ align-self: flex-start; }}
.page > .footnotes {{ margin-top: auto; border-top: 0.2mm solid #888; }}
.page > .bottom-running {{ margin-top: auto; }}
.page > .footnotes + .bottom-running {{ margin-top: 0; }}
.page > :is(h1, h2, h3, h4, h5, h6) {{ font-size: inherit; }}
.caption, .footnote, .running {{ font-size: {SMALL_TEXT_SCALE}em; }}
.running {{ color: #666; }}
.running-row {{ position: relative; flex: none; }}
.running-row > .running {{ position: absolute; top: 0; white-space: nowrap; }}
pre {{ white-space: pre-wrap; overflow-wrap: anywhere; background: #eee; padding: {CODE_PADDING_EM}em; font-family: monospace; }}
table {{ border-collapse: collapse; }}
td {{ border: 1px solid #888; padding: 0.1em 0.3em; }}
.ocr-figure {{ position: relative; max-width: 100%; container-type: inline-size; }}
.ocr-figure img {{ width: 100%; height: auto; display: block; }}
"""
FALLBACK_CSS = """\
.page img { display: block; }
"""
OCR_CSS = """\
.ocr-box { position: absolute; color: transparent; white-space: nowrap; line-height: 1; overflow: hidden; }
.ocr-text { display: block; width: max-content; height: max-content; transform-origin: 0 0; }
.ocr-hidden { position: absolute; left: 0; top: 0; color: transparent; font-size: 1px; overflow-wrap: anywhere; }
"""


def cost_usd(input_tokens: int, output_tokens: int) -> float:
    return llm.cost_usd(input_tokens, output_tokens)


def valid_blocks(data: object) -> bool:
    return blocks_mismatch(data) is None


def blocks_mismatch(data: object) -> str | None:
    if not isinstance(data, dict) or data.keys() != {"blocks"} or not isinstance(data["blocks"], list):
        return "$: blocks だけを持つ辞書ではない"
    for index, block in enumerate(data["blocks"]):
        path = f"$.blocks[{index}]"
        if not isinstance(block, dict) or block.keys() != BLOCK_PROPERTIES.keys():
            return f"{path}: 項目が決められた組と合わない"
        kind = block["kind"]
        if kind not in KINDS:
            return f"{path}.kind: 決められた種類に無い値"
        if not _array_of(block["line_ids"], str):
            return f"{path}.line_ids: 文字列の配列ではない"
        text = block["text"]
        if not isinstance(text, str):
            return f"{path}.text: 文字列ではない"
        if kind not in TRANSCRIBED_KINDS and text:
            return f"{path}.text: kind が書き起こす種類以外なのに空でない"
        level = block["heading_level"]
        if type(level) is not int or level not in (range(1, 5) if kind == "heading" else (0,)):
            if kind == "heading":
                return f"{path}.heading_level: kind が heading なのに 1 から 4 ではない"
            return f"{path}.heading_level: kind が heading 以外なのに 0 でない"
        latex, rows, box = block["latex"], block["table_rows"], block["box"]
        if not isinstance(latex, str):
            return f"{path}.latex: 文字列ではない"
        if kind != "equation" and latex:
            return f"{path}.latex: kind が equation 以外なのに空でない"
        if not isinstance(rows, list):
            return f"{path}.table_rows: 配列ではない"
        if kind != "table" and rows:
            return f"{path}.table_rows: kind が table 以外なのに空でない"
        if not all(_array_of(row, str) for row in rows):
            return f"{path}.table_rows: 文字列の配列の配列ではない"
        if not _array_of(box, int):
            return f"{path}.box: 整数の配列ではない"
        if len(box) not in ((4,) if kind in ("figure", "table") else (0, 4)):
            return f"{path}.box: 長さが kind に合わない"
    return None


def _array_of(value: object, item_type: type) -> bool:
    return isinstance(value, list) and all(type(item) is item_type for item in value)


def _image_scale(width: int, height: int, max_edge: int) -> float:
    return min(1.0, max_edge / max(width, height))


def prepare_image(image: np.ndarray, max_edge: int) -> tuple[bytes, int, int, float]:
    height, width = image.shape[:2]
    scale = _image_scale(width, height, max_edge)
    if scale < 1:
        width = max(1, round(width * scale))
        height = max(1, round(height * scale))
        image = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
    ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        raise ValueError("JPEG に符号化できませんでした")
    return jpeg.tobytes(), width, height, scale


def ocr_prompt(lines: list[dict], width: int, height: int, scale: float) -> str:
    rows = [f"画像の幅: {width}px、高さ: {height}px"]
    for line in lines:
        box = json.dumps([round(coord * scale) for coord in line["box"]], separators=(",", ":"))
        text = line["text"].replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")
        rows.append(f'{line["id"]}\t{box}\t{line["confidence"]:.2f}\t{text}')
    return "\n".join(rows)


def request_haiku(
    args: argparse.Namespace, jpeg: bytes, prompt: str, book: Path, page_id: str,
) -> llm.LlmResult:
    return llm.call_json(
        prompt=prompt, images=[jpeg], schema=SCHEMA, system=SYSTEM_PROMPT, purpose="rebuild",
        backend=args.llm, model=args.model, effort=args.effort, max_output_tokens=16000,
        timeout_s=600.0, usage_path=book / "usage.jsonl", page=page_id, validate=blocks_mismatch,
    )


def _save_response(html_dir: Path, page_id: str, result: llm.LlmResult, effort: str, image_meta: dict) -> str:
    meta_path = html_dir / f"{page_id}.haiku.meta.json"
    content = result.raw.encode("utf-8")
    response_sha256 = hashlib.sha256(content).hexdigest()
    meta = json.dumps({
        **image_meta, "model": result.model, "effort": effort, "backend": result.backend,
        "response_sha256": response_sha256,
    })
    # メタデータは最後に書き、中断時に古い座標を使わないようにする。
    meta_path.unlink(missing_ok=True)
    _write_bytes(html_dir / f"{page_id}.haiku.json", content)
    _write_text(meta_path, meta)
    return response_sha256


def source_box(box: list[int], scale: float, width: int, height: int) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = box
    return (
        max(0, min(width, math.floor(x0 / scale))),
        max(0, min(height, math.floor(y0 / scale))),
        max(0, min(width, math.ceil(x1 / scale))),
        max(0, min(height, math.ceil(y1 / scale))),
    )


def save_figures(
    page_id: str, blocks: list[dict], image: np.ndarray, scale: float, directory: Path, notes: list[str],
) -> tuple[dict[int, tuple[str, float]], list[Path]]:
    """図を保存する。戻り値は (図, この呼び出しで新しく作ったファイル)。途中で失敗したら新しいファイルを消す。"""
    height, width = image.shape[:2]
    figures: dict[int, tuple[str, float]] = {}
    created: list[Path] = []
    try:
        for index, block in enumerate(blocks):
            if block["kind"] != "figure":
                continue
            box = block["box"]
            x0, y0, x1, y1 = source_box(box, scale, width, height)
            if x1 - x0 < 20 or y1 - y0 < 20:
                notes.append(f"{page_id}: 領域 {index + 1} の図は幅または高さが 20px 未満")
                continue
            ok, jpeg = cv2.imencode(
                ".jpg", image[y0:y1, x0:x1], [cv2.IMWRITE_JPEG_QUALITY, FIGURE_JPEG_QUALITY],
            )
            if not ok:
                raise ValueError("図を JPEG に符号化できませんでした")
            data = jpeg.tobytes()
            digest = hashlib.sha256(data).hexdigest()[:12]
            name = f"{page_id}-fig{len(figures) + 1}-{digest}.jpg"
            path = directory / name
            if not path.is_file():
                directory.mkdir(parents=True, exist_ok=True)
                _write_bytes(path, data)
                created.append(path)
            figures[index] = (name, (box[2] - box[0]) / scale / PX_PER_MM)
    except BaseException:
        remove_files(created)
        raise
    return figures, created


def remove_files(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def remove_stale_figures(directory: Path, page_id: str, keep: set[str]) -> None:
    pattern = re.compile(rf"{re.escape(page_id)}-fig\d+(?:-[0-9a-f]{{12}})?\.(?:png|jpg)")
    try:
        names = [entry.name for entry in directory.iterdir()]
    except OSError:
        return
    remove_files([directory / name for name in names if pattern.fullmatch(name) and name not in keep])


def _join_lines(texts: list[str]) -> str:
    parts = []
    for text in texts:
        text = text.strip()
        if not text:
            continue
        if parts and ALNUM_RE.fullmatch(parts[-1][-1]) and ALNUM_RE.fullmatch(text[0]):
            parts.append(" ")
        parts.append(text)
    return "".join(parts)


def _has_math(block: dict) -> bool:
    return block["kind"] == "equation" and bool(block["latex"].strip())


def _block_html(
    block: dict, texts: list[str], styles: list[str], attributes: str, *, katex_available: bool,
) -> str:
    kind = block["kind"]
    text = _join_lines(texts)
    if kind == "heading":
        text = HEADING_NUMBER_RE.sub(r"\1　", text)
    joined = escape(text)
    style = f' style="{"; ".join(styles)}"' if styles else ""
    attributes = style + attributes
    if kind == "heading":
        level = block["heading_level"]
        return f"<h{level}{attributes}>{joined}</h{level}>"
    if kind == "code":
        transcription = block["text"]
        code = escape(transcription if transcription.strip() else "\n".join(texts))
        return f"<pre{attributes}><code>{code}</code></pre>"
    if kind == "equation":
        if not _has_math(block):
            equation_text = "<br>".join(escape(text) for text in texts)
            return f"<p{attributes}>{equation_text}</p>"
        latex = escape(block["latex"])
        fallback = f'<span class="ocr">{joined}</span>' if katex_available else latex
        return f'<div class="math"{attributes} data-latex="{latex}">{fallback}</div>'
    if kind == "table":
        if not any(cell.strip() for row in block["table_rows"] for cell in row):
            table_text = "<br>".join(escape(text) for text in texts)
            return f'<p class="table-text"{attributes}>{table_text}</p>'
        rows = []
        for row in block["table_rows"]:
            cells = "".join(f"<td>{escape(cell)}</td>" for cell in row)
            rows.append(f"<tr>{cells}</tr>")
        return f"<table{attributes}>" + "".join(rows) + "</table>"
    if kind == "figure":
        return f"<p{attributes}>{joined}</p>" if joined else ""
    if kind in RUNNING_KINDS:
        transcription = block["text"]
        text = escape(transcription) if transcription.strip() else joined
        return f'<div class="running"{attributes}>{text}</div>'
    css_class = {"list_item": "li", "caption": "caption", "footnote": "footnote"}.get(kind)
    attribute = f' class="{css_class}"' if css_class else ""
    return f"<p{attribute}{attributes}>{joined}</p>"


def _ocr_span(
    line: dict, box: tuple[int, int, int, int], *, crop_size: tuple[int, int] | None = None,
) -> str:
    x0, y0, x1, y1 = box
    width, height = x1 - x0, y1 - y0
    vertical = page_input.is_vertical(line.get("vertical"))
    font_size = width if vertical else height
    if crop_size is None:
        left, top, w, h = (f"{value / PX_PER_MM:.2f}mm" for value in (x0, y0, width, height))
        font = f"{font_size / PX_PER_MM:.2f}mm"
    else:
        crop_width, crop_height = crop_size
        left, top, w, h = (
            f"{value / extent:.6%}" for value, extent in
            ((x0, crop_width), (y0, crop_height), (width, crop_width), (height, crop_height))
        )
        font = f"{100 * font_size / crop_width:.6f}cqw"
    style = f"left:{left};top:{top};width:{w};height:{h};font-size:{font}"
    if vertical:
        style += ";writing-mode:vertical-rl"
    return (
        f'<span class="ocr-box" data-vertical="{str(vertical).lower()}" style="{style}">'
        f'<span class="ocr-text">{escape(line["text"])}</span></span>'
    )


def _figure_html(
    figure: tuple[str, float], lines: list[dict], crop: tuple[int, int, int, int],
    styles: list[str], attributes: str,
) -> str:
    name, width = figure
    x0, y0, x1, y1 = crop
    overlays, hidden = [], []
    for line in lines:
        left, top, right, bottom = line["box"]
        left, top = max(left, x0), max(top, y0)
        right, bottom = min(right, x1), min(bottom, y1)
        if right <= left or bottom <= top:
            hidden.append(f'<span class="ocr-hidden">{escape(line["text"])}</span>')
        else:
            box = (left - x0, top - y0, right - x0, bottom - y0)
            overlays.append(_ocr_span(line, box, crop_size=(x1 - x0, y1 - y0)))
    image = f'<img src="../figures/{escape(name)}">'
    style = "; ".join([f"width: {width:.2f}mm", *styles])
    return (
        f'<figure class="ocr-figure" style="{style}"{attributes}>'
        f'{image}{"".join(overlays)}</figure>{"".join(hidden)}'
    )


def _document(
    width: float, height: float, mode: str, content: list[str], css: str, page_style: str = "",
    *, rebuild_input: str | None = None, extra_meta: tuple[tuple[str, str], ...] = (), load_katex: bool = False,
) -> str:
    w, h = f"{width / PX_PER_MM:.1f}", f"{height / PX_PER_MM:.1f}"
    script = _haiku_script(load_katex) if mode == "haiku" else FALLBACK_SCRIPT
    body = "\n".join(content)
    input_meta = "" if rebuild_input is None else (
        f'<meta name="rebuild-input" content="{escape(rebuild_input)}">\n'
    )
    metadata = "".join(f'<meta name="{escape(name)}" content="{escape(value)}">\n' for name, value in extra_meta)
    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="page-size-mm" content="{w} {h}">
<meta name="rebuild" content="{mode}">
{input_meta}{metadata}<style>
{BASE_CSS}{css}{OCR_CSS}
</style>
</head>
<body>
<div class="page" style="width: {w}mm; height: {h}mm;{page_style}">
{body}
</div>
{OCR_SCRIPT}{script}
</body>
</html>
"""


def estimate_font_size_mm(lines: list[dict]) -> float:
    widths = []
    heights = []
    for line in lines:
        x0, y0, x1, y1 = line["box"]
        text = "".join(line["text"].split())
        characters = len(text) - 0.45 * len(ASCII_ALNUM_RE.findall(text))
        if characters >= 10 and x1 > x0:
            widths.append((x1 - x0) / characters)
        if y1 > y0:
            heights.append(y1 - y0)
    if widths:
        return median(widths) / PX_PER_MM
    if heights:
        return median(heights) / PX_PER_MM * 0.8
    return 3.5


def _page_style(font_size: float) -> str:
    padding = (PAGE_MARGIN_Y_MM, PAGE_MARGIN_X_MM) * 2
    padding_mm = " ".join(f"{value:.2f}mm" for value in padding)
    return f" padding: {padding_mm}; font-size: {font_size:.2f}mm;"


def _median_line_height(boxes: list[list[int]]) -> float:
    heights = [y1 - y0 for _, y0, _, y1 in boxes if y1 > y0]
    return median(heights) if heights else 0


def _line_pitch(body_blocks: list[list[dict]], font_px: float) -> float | None:
    pitches = []
    for lines in body_blocks:
        for previous, current in zip(lines, lines[1:]):
            _, y0, _, y1 = previous["box"]
            pitch = current["box"][1] - y0
            if y1 > y0 and 0.8 * (y1 - y0) <= pitch <= 3 * (y1 - y0):
                pitches.append(pitch)
    if not pitches:
        return None
    return max(1.2 * font_px, min(2.2 * font_px, median(pitches)))


def _block_font_scale(kind: str, boxes: list[list[int]], body_height: float) -> float:
    if kind in ("caption", "footnote", "running_head", "page_number"):
        return SMALL_TEXT_SCALE
    if kind in ("heading", "code") and body_height:
        ratio = _median_line_height(boxes) / body_height
        if kind == "heading" and ratio >= 1.15:
            return float(f"{min(ratio, 2):.2f}")
        if kind == "code" and ratio:
            return float(f"{min(1.2, max(0.7, ratio)):.2f}")
    return 1.0


def _block_text_styles(
    kind: str, boxes: list[list[int]], body_left: float | None, page_left: int,
    font_px: float, block_font_px: float,
) -> list[str]:
    if not boxes or kind == "figure":
        return []
    styles = []
    lefts = [box[0] for box in boxes]
    block_left = min(lefts)
    if kind not in RUNNING_KINDS and body_left is not None and block_left - body_left < 0.7 * font_px:
        block_left = body_left
    offset = block_left - page_left
    if offset >= 0.3 * font_px:
        styles.append(f"margin-left: {offset / block_font_px:.3f}em")
    if len(lefts) > 1:
        indent = lefts[0] - median(lefts[1:])
        if kind == "paragraph" and indent >= 0.5 * font_px:
            styles.append("text-indent: 1em")
        if kind == "list_item" and indent < 0:
            hanging = -indent / block_font_px
            styles.extend([f"padding-left: {hanging:.3f}em", f"text-indent: -{hanging:.3f}em"])
    return styles


def _own_line_height(
    boxes: list[list[int]], body_pitch: float, block_font_px: float, minimum: float,
) -> float:
    pitches = [current[1] - previous[1] for previous, current in zip(boxes, boxes[1:])
               if current[1] > previous[1]]
    pitch = median(pitches) if pitches else body_pitch
    return max(minimum, min(2.2, pitch / block_font_px))


def _code_styles(
    boxes: list[list[int]], body_pitch: float, block_font_px: float, font_scale: float,
) -> list[str]:
    line_height = _own_line_height(boxes, body_pitch, block_font_px, minimum=1.0)
    return [f"line-height: {line_height:.3f}", f"font-size: {font_scale:.2f}em"]


def _same_running_row(first: tuple[int | None, int | None], second: tuple[int | None, int | None]) -> bool:
    top, bottom = first
    other_top, other_bottom = second
    if top is None or bottom is None or other_top is None or other_bottom is None:
        return False
    shorter = min(bottom - top, other_bottom - other_top)
    overlap = min(bottom, other_bottom) - max(top, other_top)
    return shorter > 0 and 2 * overlap >= shorter


def _running_rows(indices: list[int], blocks: list[dict], bounds: list[tuple[int | None, int | None]]) -> list[list[int]]:
    rows: list[list[int]] = []
    for index in indices:
        if (rows and blocks[index]["kind"] in RUNNING_KINDS and blocks[rows[-1][0]]["kind"] in RUNNING_KINDS
                and all(_same_running_row(bounds[index], bounds[member]) for member in rows[-1])):
            rows[-1].append(index)
        else:
            rows.append([index])
    return rows


def render_haiku(
    page_id: str, layout: dict, data: dict, width: int, height: int,
    figures: dict[int, tuple[str, float]], notes: list[str], *, scale: float = 1.0,
    rebuild_input: str | None = None, response_sha256: str | None = None, katex_available: bool = True,
) -> str:
    lines = {line["id"]: line for line in layout["lines"]}
    placed = set()
    unknown = set()
    blocks = data["blocks"]
    lines_by_block = []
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
        lines_by_block.append(block_lines)
    body_blocks = [
        block_lines for block, block_lines in zip(blocks, lines_by_block)
        if block["kind"] in BODY_KINDS
    ]
    body_lines = [line for block_lines in body_blocks for line in block_lines]
    body_boxes = [line["box"] for line in body_lines]
    font_size = estimate_font_size_mm(body_lines)
    font_px = font_size * PX_PER_MM
    body_height = _median_line_height(body_boxes)
    # Use the lower quartile so that indented lines do not pull the left edge to the right.
    body_lefts = sorted(box[0] for box in body_boxes)
    body_left = body_lefts[(len(body_lefts) - 1) // 4] if body_lefts else None
    measured_pitch = _line_pitch(body_blocks, font_px)
    pitch = measured_pitch if measured_pitch is not None else DEFAULT_LINE_HEIGHT * font_px
    line_gap = pitch - (body_height or font_px)

    omitted_running = {
        index for index, (block, block_lines) in enumerate(zip(blocks, lines_by_block))
        if block["kind"] in RUNNING_KINDS and not block_lines and not block["text"].strip()
    }
    crops = [
        source_box(block["box"], scale, width, height)
        if index not in omitted_running and len(block["box"]) == 4 else None
        for index, block in enumerate(blocks)
    ]
    boxes_by_block = [[line["box"] for line in block_lines] for block_lines in lines_by_block]
    boxes = [tuple(box) for line_boxes in boxes_by_block for box in line_boxes]
    for index, (block, line_boxes, crop) in enumerate(zip(blocks, boxes_by_block, crops)):
        kind = block["kind"]
        if crop is not None and (
            index in figures or kind == "table" or (kind in RUNNING_KINDS and not line_boxes)
        ):
            boxes.append(crop)
    if not boxes:
        boxes = [tuple(line["box"]) for line in layout["lines"]] or [(0, 0, width, height)]
    lefts, tops, rights, bottoms = zip(*boxes)
    page_left, page_top, page_right, page_bottom = min(lefts), min(tops), max(rights), max(bottoms)
    margin_x = PAGE_MARGIN_X_MM * PX_PER_MM
    margin_y = PAGE_MARGIN_Y_MM * PX_PER_MM
    page_width = page_right - page_left + 2 * margin_x
    page_height = page_bottom - page_top + 2 * margin_y

    bounds = []
    footnote_tops, content_bottoms = [], []
    for block, line_boxes, crop in zip(blocks, boxes_by_block, crops):
        kind = block["kind"]
        if kind in ("figure", "table") and crop is not None:
            top, bottom = crop[1], crop[3]
        elif line_boxes:
            top = min(box[1] for box in line_boxes)
            bottom = max(box[3] for box in line_boxes)
        elif crop is not None:
            top, bottom = crop[1], crop[3]
        else:
            top = bottom = None
        bounds.append((top, bottom))
        if kind == "footnote" and top is not None:
            footnote_tops.append(top)
        if kind != "footnote" and kind not in RUNNING_KINDS and bottom is not None:
            content_bottoms.append(bottom)

    if any(block["kind"] == "footnote" for block in blocks):
        footer_threshold = min(footnote_tops, default=height)
    else:
        footer_threshold = max(height / 2, max(content_bottoms, default=0))

    content, footnotes, bottom_running = [], [], []
    destinations = {"content": content, "footnotes": footnotes, "bottom_running": bottom_running}
    indices_by_group = {group: [] for group in destinations}
    previous_index = None
    previous_group = "content"
    for index, block in enumerate(blocks):
        if index in omitted_running:
            continue
        kind = block["kind"]
        top, _ = bounds[index]
        group = "content"
        if kind == "footnote":
            group = "footnotes"
        elif kind in RUNNING_KINDS:
            if (previous_index is not None and blocks[previous_index]["kind"] in RUNNING_KINDS
                    and _same_running_row(bounds[previous_index], bounds[index])):
                group = previous_group
            elif top is not None and top > footer_threshold:
                group = "bottom_running"
        indices_by_group[group].append(index)
        previous_index, previous_group = index, group

    def position_boxes(index: int) -> list[list[int]]:
        line_boxes, crop = boxes_by_block[index], crops[index]
        if not line_boxes and crop is not None and blocks[index]["kind"] in RUNNING_KINDS:
            return [list(crop)]
        return line_boxes

    def render_block(index: int, styles: list[str]) -> str:
        top, bottom = bounds[index]
        crop = crops[index]
        kind = blocks[index]["kind"]
        boxes = position_boxes(index)
        if kind == "figure" and index not in figures and boxes:
            top, bottom = min(box[1] for box in boxes), max(box[3] for box in boxes)
            crop = None
        attributes = f' data-block="{index}"'
        if top is not None:
            relative_top = (top - page_top + margin_y) / page_height
            relative_bottom = (bottom - page_top + margin_y) / page_height
            attributes += f' data-orig="{relative_top:.4f} {relative_bottom:.4f}"'
            if crop is not None and (kind in ("figure", "table") or not boxes):
                left = crop[0]
            else:
                left = min(box[0] for box in boxes)
            attributes += f' data-orig-x="{(left - page_left + margin_x) / page_width:.4f}"'
        block_lines = lines_by_block[index]
        if index in figures:
            assert crop is not None
            return _figure_html(figures[index], block_lines, crop, styles, attributes)
        return _block_html(
            blocks[index], [line["text"] for line in block_lines], styles, attributes,
            katex_available=katex_available,
        )

    row_height_em = DEFAULT_LINE_HEIGHT * SMALL_TEXT_SCALE
    if measured_pitch is not None:
        # A length on .page is inherited as a length, even at the smaller running font size.
        line_height_mm = round(measured_pitch / PX_PER_MM, 2)
        page_font_mm = round(font_size, 2) or font_size
        row_height_em = math.ceil(1000 * line_height_mm / page_font_mm) / 1000
    for group, indices in indices_by_group.items():
        previous_bottom = None
        previous_code_padding = 0.0
        for row in _running_rows(indices, blocks, bounds):
            index = row[0]
            kind = blocks[index]["kind"]
            top, bottom = bounds[index]
            grouped = len(row) > 1
            if grouped:
                block_font_px = font_px
                styles = [f"height: {row_height_em:.3f}em"]
                bottom = max(bounds[member][1] for member in row)
            else:
                line_boxes = boxes_by_block[index]
                font_scale = _block_font_scale(kind, line_boxes, body_height)
                block_font_px = font_px * font_scale
                styles = _block_text_styles(kind, position_boxes(index), body_left, page_left, font_px, block_font_px)
                if kind == "code":
                    styles.extend(_code_styles(line_boxes, pitch, block_font_px, font_scale))
                elif kind == "heading" and font_scale != 1:
                    styles.append(f"font-size: {font_scale:.2f}em")
                    line_height = _own_line_height(line_boxes, pitch, block_font_px, minimum=1.15)
                    styles.append(f"line-height: {line_height:.3f}")
            code_padding = CODE_PADDING_EM * block_font_px if kind == "code" else 0.0
            if top is not None:
                if previous_bottom is not None:
                    gap = min(4 * pitch, top - previous_bottom - line_gap)
                    gap = max(0, gap - previous_code_padding - code_padding)
                    if gap:
                        styles.insert(1 if grouped else 0, f"margin-top: {gap / block_font_px:.3f}em")
                previous_bottom = bottom
                previous_code_padding = code_padding
            if not grouped:
                markup = render_block(index, styles)
            else:
                children = []
                for member in row:
                    boxes = position_boxes(member)
                    left = min(box[0] for box in boxes) - page_left
                    right = page_right - max(box[2] for box in boxes)
                    side, distance = ("left", left) if left <= right else ("right", right)
                    children.append(render_block(member, [f"{side}: {distance / PX_PER_MM:.2f}mm"]))
                markup = f'<div class="running-row" style="{"; ".join(styles)}">\n' + "\n".join(children) + "\n</div>"
            destinations[group].append(markup)
    unplaced = [line["text"] for line_id, line in lines.items() if line_id not in placed]
    if unplaced:
        content.append(f'<p class="unplaced">{escape(_join_lines(unplaced))}</p>')
        notes.append(f"{page_id}: 未配置の OCR 行が {len(unplaced)} 件")
    if unknown:
        notes.append(f"{page_id}: 存在しない line_id が {len(unknown)} 件")
    if footnotes:
        content.append('<div class="footnotes">\n' + "\n".join(footnotes) + "\n</div>")
    if bottom_running:
        content.append('<div class="bottom-running">\n' + "\n".join(bottom_running) + "\n</div>")
    style = _page_style(font_size)
    if measured_pitch is not None:
        style += f" line-height: {measured_pitch / PX_PER_MM:.2f}mm;"
    content_box = f"{page_left} {page_top} {page_right} {page_bottom}"
    extra_meta = (("content-box", content_box),)
    if response_sha256 is not None:
        extra_meta += (("haiku-response", response_sha256),)
    return _document(
        page_width, page_height, "haiku", content, FLOW_CSS, style,
        rebuild_input=rebuild_input, extra_meta=extra_meta,
        load_katex=katex_available and any(_has_math(block) for block in blocks),
    )


def _normalize_code(text: str) -> str:
    return re.sub(r"[\s\u2500-\u257f]", "", unicodedata.normalize("NFKC", text))


def _code_review(page_id: str, layout: dict, blocks: list[dict]) -> list[dict]:
    lines = {line["id"]: line["text"] for line in layout["lines"]}
    review = []
    for index, block in enumerate(blocks, start=1):
        if block["kind"] != "code":
            continue
        transcription = block["text"]
        missing = not transcription.strip()
        ocr = _normalize_code("\n".join(lines[line_id] for line_id in block["line_ids"] if line_id in lines))
        haiku = "" if missing else _normalize_code(transcription)
        if missing or ocr != haiku:
            review.append({
                "page": page_id, "block": index,
                "reason": "code_text_missing" if missing else "code_text_differs",
                "ocr_chars": len(ocr), "haiku_chars": len(haiku),
            })
    return review


def _paper_background(image: np.ndarray) -> np.ndarray:
    tile = FALLBACK_TILE
    h, w = image.shape[:2]
    gh, gw = -(-h // tile), -(-w // tile)
    padded = cv2.copyMakeBorder(
        image, 0, gh * tile - h, 0, gw * tile - w, cv2.BORDER_REPLICATE,
    ).astype(np.float32)
    tiles = padded.reshape(gh, tile, gw, tile, 3).transpose(0, 2, 1, 3, 4)
    tiles = tiles.reshape(gh, gw, tile * tile, 3)
    grid = np.percentile(tiles, FALLBACK_TILE_PERCENTILE, axis=2).astype(np.float32)
    luminance = grid.mean(axis=2)
    reference = np.percentile(luminance, FALLBACK_PAPER_PERCENTILE)
    paper = (luminance >= FALLBACK_PAPER_RATIO * reference).astype(np.float32)
    numerator = cv2.GaussianBlur(grid * paper[..., None], (0, 0), FALLBACK_FILL_SIGMA)
    denominator = cv2.GaussianBlur(paper, (0, 0), FALLBACK_FILL_SIGMA)[..., None]
    filled = np.where(
        denominator > FALLBACK_MIN_WEIGHT,
        numerator / np.maximum(denominator, FALLBACK_MIN_WEIGHT),
        reference,
    )
    grid = np.where(paper[..., None] > 0, grid, filled)
    grid = cv2.GaussianBlur(grid, (0, 0), FALLBACK_SMOOTH_SIGMA)
    return cv2.resize(grid, (gw * tile, gh * tile), interpolation=cv2.INTER_CUBIC)[:h, :w]


def fallback_image(image: np.ndarray) -> bytes:
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    background = _paper_background(image)
    normalized = image.astype(np.float32) / np.maximum(background, 1) * 255
    np.clip(normalized, 0, 255, out=normalized)
    levels = (normalized - FALLBACK_BLACK_LEVEL) / (FALLBACK_WHITE_LEVEL - FALLBACK_BLACK_LEVEL) * 255
    corrected = np.clip(levels, 0, 255).astype(np.uint8)
    ok, jpeg = cv2.imencode(".jpg", corrected, [cv2.IMWRITE_JPEG_QUALITY, FALLBACK_JPEG_QUALITY])
    if not ok:
        raise ValueError("画像ページの JPEG を作れませんでした")
    return jpeg.tobytes()


def render_fallback(
    page_id: str, layout: dict, width: int, height: int, *, page_sha256: str, rebuild_input: str | None = None,
) -> str:
    content = [f'<img src="{escape(page_id)}.fallback.jpg" style="width:100%;height:100%">']
    content.extend(_ocr_span(line, tuple(line["box"])) for line in layout["lines"])
    return _document(
        width, height, "fallback", content, FALLBACK_CSS, rebuild_input=rebuild_input,
        extra_meta=(("fallback-image", page_input.fallback_image_input(page_sha256)),),
    )


def _page_ids(pages_dir: Path, numbers: list[int] | None, notes: list[str]) -> list[str]:
    by_shot: dict[int, list[str]] = {}
    for path in sorted(pages_dir.iterdir()):
        if path.is_file() and path.suffix == ".png" and PAGE_ID_RE.fullmatch(path.stem):
            by_shot.setdefault(int(path.stem[:4]), []).append(path.stem)
    if numbers is None:
        numbers = list(by_shot)
        if not numbers:
            notes.append("ページ画像がありません")
    page_ids = []
    for number in numbers:
        ids = by_shot.get(number, [])
        if not ids:
            notes.append(f"{number:04d}: ページ画像がありません")
        page_ids.extend(ids)
    return page_ids


def _read_page(book: Path, page_id: str) -> tuple[dict, np.ndarray, str]:
    layout_path = book / "layout" / f"{page_id}.json"
    if not layout_path.is_file():
        raise ValueError("layout がありません")
    layout = json.loads(layout_path.read_text(encoding="utf-8-sig"))
    if not isinstance(layout, dict) or not isinstance(layout.get("lines"), list):
        raise ValueError("layout に OCR 行の配列がありません")
    for line in layout["lines"]:
        if (not isinstance(line, dict)
                or not isinstance(line.get("id"), str)
                or not isinstance(line.get("text"), str)
                or not _array_of(line.get("box"), int)
                or len(line["box"]) != 4
                or type(line.get("confidence")) not in (float, int)):
            raise ValueError("layout に不正な OCR 行があります")
    data = np.fromfile(book / "pages" / f"{page_id}.png", dtype=np.uint8)
    page_sha256 = hashlib.sha256(data).hexdigest()
    source = layout.get("source")
    if (not isinstance(source, dict)
            or type(source.get("bytes")) is not int
            or source["bytes"] != data.nbytes
            or source.get("sha256") != page_sha256):
        raise ValueError("layout が今のページ画像のものではありません。ocr.py をやり直してください")
    image = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    if image is None:
        raise ValueError("ページ画像を読めませんでした")
    return layout, image, page_sha256


def _write_text(path: Path, content: str) -> None:
    _write_bytes(path, content.encode("utf-8"))


def _write_bytes(path: Path, content: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as handle:
        temp_path = Path(handle.name)
    try:
        temp_path.write_bytes(content)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def _read_saved_response(
    html_dir: Path, page_id: str, width: int, height: int, input_hashes: dict[str, str],
) -> tuple[dict | None, float, str]:
    """第 3 要素は、成功時は読み込んだ応答の SHA-256、失敗時は理由。"""
    meta_path = html_dir / f"{page_id}.haiku.meta.json"
    invalid_meta = "保存済み Haiku 応答のメタデータが壊れています"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, 1.0, "保存済み Haiku 応答のメタデータがありません"
    except (OSError, ValueError):
        return None, 1.0, invalid_meta
    if (
        not isinstance(meta, dict)
        or any(type(meta.get(key)) is not int or meta[key] <= 0
               for key in ("sent_width", "sent_height", "page_width", "page_height"))
        or any(not isinstance(meta.get(key), str) for key in ("model", "effort"))
        or type(meta.get("scale")) not in (int, float)
        or not 0 < meta["scale"] < math.inf
    ):
        return None, 1.0, invalid_meta
    if (meta["page_width"], meta["page_height"]) != (width, height):
        return None, 1.0, "保存時と現在のページ画像の寸法が一致しません"
    if any(key not in meta for key in input_hashes):
        return None, 1.0, "保存済み Haiku 応答に入力のハッシュがありません"
    if meta["page_sha256"] != input_hashes["page_sha256"]:
        return None, 1.0, "保存時と現在のページ画像のハッシュが一致しません"
    if meta["layout_sha256"] != input_hashes["layout_sha256"]:
        return None, 1.0, "保存時と現在の OCR 行のハッシュが一致しません"
    if "response_sha256" not in meta:
        return None, 1.0, "保存済み Haiku 応答に本文のハッシュがありません"

    path = html_dir / f"{page_id}.haiku.json"
    try:
        content = path.read_bytes()
        response_sha256 = hashlib.sha256(content).hexdigest()
        if response_sha256 != meta["response_sha256"]:
            return None, 1.0, "保存済み Haiku 応答の本文のハッシュが一致しません"
        data = json.loads(content.decode("utf-8-sig"))
    except (OSError, ValueError):
        return None, 1.0, "保存済み Haiku 応答を読めませんでした"
    if not valid_blocks(data):
        return None, 1.0, "保存済み Haiku 応答がスキーマに合いませんでした"
    return data, float(meta["scale"]), response_sha256


class RebuildMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.haiku = False
        self.rebuild_input: str | None = None
        self.fallback_image: str | None = None
        self.haiku_response: str | None = None
        self.content_box: tuple[int, int, int, int] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta":
            meta = dict(attrs)
            if meta.get("name") == "rebuild" and meta.get("content") == "haiku":
                self.haiku = True
            if meta.get("name") == "rebuild-input":
                self.rebuild_input = meta.get("content")
            if meta.get("name") == "fallback-image":
                self.fallback_image = meta.get("content")
            if meta.get("name") == "haiku-response":
                self.haiku_response = meta.get("content")
            if meta.get("name") == "content-box":
                try:
                    x0, y0, x1, y1 = map(int, (meta.get("content") or "").split())
                except ValueError:
                    return
                if x0 <= x1 and y0 <= y1:
                    self.content_box = x0, y0, x1, y1


def _parse_rebuild_meta(html: str) -> RebuildMetaParser:
    parser = RebuildMetaParser()
    parser.feed(html)
    parser.close()
    return parser


def _read_rebuild_meta(html_path: Path) -> RebuildMetaParser:
    return _parse_rebuild_meta(html_path.read_text(encoding="utf-8-sig"))


def _write_fallback(
    path: Path, jpg_path: Path, page_id: str, layout: dict, image: np.ndarray,
    page_sha256: str, rebuild_input: str,
) -> None:
    height, width = image.shape[:2]
    html = render_fallback(
        page_id, layout, width, height, page_sha256=page_sha256, rebuild_input=rebuild_input,
    )
    _write_bytes(jpg_path, fallback_image(image))
    _write_text(path, html)


def _refresh_fallback(
    html_path: Path, meta: RebuildMetaParser, layout: dict, image: np.ndarray,
    page_sha256: str, rebuild_input: str,
) -> bool:
    path = html_path.with_suffix(".fallback.html") if meta.haiku else html_path
    jpg_path = html_path.with_suffix(".fallback.jpg")
    if meta.haiku:
        try:
            meta = _read_rebuild_meta(path)
        except (ValueError, OSError):
            meta = RebuildMetaParser()
    if (meta.rebuild_input == rebuild_input
            and meta.fallback_image == page_input.fallback_image_input(page_sha256)
            and jpg_path.is_file()):
        return False
    _write_fallback(path, jpg_path, html_path.stem, layout, image, page_sha256, rebuild_input)
    return True


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book = cli.resolve_books_dir(args.books_dir) / args.book
    pages_dir = book / "pages"
    if not pages_dir.is_dir():
        return cli.emit_summary("rebuild", args.book, started, error="本の pages フォルダがありません")
    numbers = args.pages

    notes: list[str] = []
    pages = _page_ids(pages_dir, numbers, notes)
    html_dir = book / "html"
    skipped, fallback_written = [], []
    disabled_reason = "--no-haiku" if args.no_haiku else None
    llm_backend = None
    costs = []

    if pages:
        html_dir.mkdir(parents=True, exist_ok=True)
    rebuilt, reused, fallback, failed = [], [], [], []
    review = []
    katex_available = None
    figures, input_tokens, output_tokens = 0, 0, 0
    for page_id in pages:
        html_path = html_dir / f"{page_id}.html"
        existing_html = not args.force and html_path.is_file()
        try:
            layout, image, page_sha256 = _read_page(book, page_id)
        except (ValueError, OSError, cv2.error) as exc:
            if existing_html:
                notes.append(f"{page_id}: 入力を確認できないため既存 HTML を再利用できません")
            reason_text = cli.japanese_reason("ページを処理できませんでした", cli.safe_message(exc))
            failed.append(cli.failure(page_id, reason_text))
            notes.append(f"{page_id}: {reason_text}")
            continue
        height, width = image.shape[:2]
        layout_sha256 = page_input.layout_sha256(layout["lines"])
        input_hashes = {"page_sha256": page_sha256, "layout_sha256": layout_sha256}
        rebuild_input = page_input.html_input(page_sha256, layout["lines"])
        update_page_geometry = False
        if existing_html:
            try:
                meta = _read_rebuild_meta(html_path)
            except (ValueError, OSError):
                notes.append(f"{page_id}: 既存 HTML の入力情報を読めないため作り直します")
            else:
                update_page_geometry = meta.haiku and meta.content_box is None and not args.no_haiku
                if meta.rebuild_input == rebuild_input and not update_page_geometry:
                    skipped.append(page_id)
                    try:
                        if _refresh_fallback(html_path, meta, layout, image, page_sha256, rebuild_input):
                            fallback_written.append(page_id)
                    except (ValueError, OSError, cv2.error) as exc:
                        failure = f"差し替え用の画像ページを書けませんでした（{cli.safe_message(exc)}）"
                        failed.append({"page": page_id, "reason": failure})
                        notes.append(f"{page_id}: {failure}")
                    continue
                if not meta.rebuild_input:
                    rebuild_reason = "既存 HTML に入力の記録がない"
                elif meta.rebuild_input != rebuild_input:
                    rebuild_reason = "入力が変わった"
                else:
                    rebuild_reason = "再現ページの余白の仕様が変わった"
                notes.append(f"{page_id}: {rebuild_reason}ため作り直します")
        created_figures: list[Path] = []
        try:
            scale = 1.0
            data = None
            response_sha256 = None
            if (args.reuse or update_page_geometry) and not args.no_haiku:
                data, scale, digest_or_reason = _read_saved_response(html_dir, page_id, width, height, input_hashes)
                if data is None:
                    notes.append(f"{page_id}: {digest_or_reason}")
                else:
                    response_sha256 = digest_or_reason
            used_saved = data is not None
            fallback_reason = disabled_reason
            if not used_saved and disabled_reason is None:
                jpeg, sent_width, sent_height, scale = prepare_image(image, args.max_edge)
                prompt = ocr_prompt(layout["lines"], sent_width, sent_height, scale)
                try:
                    result = request_haiku(args, jpeg, prompt, book, page_id)
                except llm.LlmUnavailable as exc:
                    disabled_reason = fallback_reason = str(exc)
                    notes.append(f"Haiku を呼べないため画像のページを作ります（{exc}）")
                    result = None
                except llm.LlmError as exc:
                    fallback_reason = str(exc)
                    result = exc
                else:
                    if valid_blocks(result.data):
                        data = result.data
                    else:
                        fallback_reason = llm.INVALID_SCHEMA
                if result is not None:
                    input_tokens += result.usage["input_tokens"] or 0
                    output_tokens += result.usage["output_tokens"] or 0
                    costs.append(result.cost_usd or 0)
                    llm_backend = result.backend or llm_backend
                if isinstance(result, llm.LlmResult) and data is not None:
                    response_sha256 = _save_response(html_dir, page_id, result, args.effort, {
                        "sent_width": sent_width, "sent_height": sent_height, "scale": scale,
                        "page_width": width, "page_height": height, **input_hashes,
                    })
            fallback_path = html_path.with_suffix(".fallback.html")
            jpg_path = html_path.with_suffix(".fallback.jpg")
            if data is None:
                _write_fallback(html_path, jpg_path, page_id, layout, image, page_sha256, rebuild_input)
                fallback_path.unlink(missing_ok=True)
            else:
                if katex_available is None and any(_has_math(block) for block in data["blocks"]):
                    error = katex_assets.install_for_book(book)
                    katex_available = error is None
                    if error is not None:
                        notes.append(f"KaTeX を取得できなかったので数式を描いていません（{error}）")
                crops, created_figures = save_figures(
                    page_id, data["blocks"], image, scale, book / "figures", notes,
                )
                html = render_haiku(
                    page_id, layout, data, width, height, crops, notes, scale=scale, rebuild_input=rebuild_input,
                    response_sha256=response_sha256, katex_available=katex_available is not False,
                )
                _write_fallback(fallback_path, jpg_path, page_id, layout, image, page_sha256, rebuild_input)
                _write_text(html_path, html)
            keep = set() if data is None else {name for name, _ in crops.values()}
            remove_stale_figures(book / "figures", page_id, keep)
        except (ValueError, OSError, cv2.error) as exc:
            remove_files(created_figures)
            reason_text = cli.japanese_reason("ページを処理できませんでした", cli.safe_message(exc))
            failed.append(cli.failure(page_id, reason_text))
            notes.append(f"{page_id}: {reason_text}")
            continue
        if data is None:
            fallback.append({"page": page_id, "reason": fallback_reason})
            if disabled_reason is None:
                notes.append(f"{page_id}: 画像のページを作りました（{fallback_reason}）")
        else:
            rebuilt.append(page_id)
            review.extend(_code_review(page_id, layout, data["blocks"]))
            if used_saved:
                reused.append(page_id)
            figures += len(crops)

    return cli.emit_summary(
        "rebuild", args.book, started, pages=pages, rebuilt=rebuilt, reused=reused,
        fallback=fallback, fallback_written=fallback_written, skipped=skipped, failed=failed,
        review=review, figures=figures, input_tokens=input_tokens, output_tokens=output_tokens,
        cost_usd=round(math.fsum(costs), 6), llm_backend=llm_backend, warnings=notes,
        error="HTML の再現に失敗したページがあります" if failed else None,
    )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("rebuild", description="補正済みページと OCR から HTML を作る")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定: BOOK_SCAN_DIR、なければリポジトリ直下の books）")
    parser.add_argument("--pages", type=cli.page_numbers, help="撮影番号（例: 1,3-5。省略すると全ページ）")
    parser.add_argument("--force", action="store_true", help="既存の HTML を上書きする")
    parser.add_argument("--reuse", action="store_true", help="保存済みの有効な Haiku 応答を再利用する")
    parser.add_argument("--model", default="claude-haiku-5-5", help="Haiku のモデル（既定: %(default)s）")
    parser.add_argument("--max-edge", type=int, default=2576, help="送信画像の長辺の上限（既定: %(default)s px）")
    parser.add_argument("--effort", default="medium", help="Haiku の effort（既定: %(default)s）")
    parser.add_argument("--no-haiku", action="store_true", help="画像に透明な OCR テキストを重ねる")
    llm.add_llm_args(parser)
    args = parser.parse_args(argv)
    if args.max_edge < 1:
        parser.invalid("--max-edge には正の整数を指定してください")
    return args


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli("rebuild", argv, parse_args, run)


if __name__ == "__main__":
    sys.exit(main())
