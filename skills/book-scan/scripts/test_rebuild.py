# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
import contextlib
import hashlib
import io
import json
import math
import re
import sys
import tempfile
from html import escape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import page_input  # noqa: E402
import cli  # noqa: E402
import llm  # noqa: E402
import rebuild  # noqa: E402
from test_cli import assert_summary


def line(number: int, text: str, box=(10, 20, 100, 50)) -> dict:
    return {
        "id": f"l{number}", "block": 0, "order": number, "text": text,
        "box": list(box), "confidence": 0.91, "vertical": False, "class_index": 1,
    }


def block(kind: str, *ids: str, **overrides) -> dict:
    return {
        "kind": kind, "line_ids": list(ids), "heading_level": 0,
        "text": "", "latex": "", "table_rows": [], "box": [], **overrides,
    }


def test_transcribed_block_validation() -> None:
    old_block = block("paragraph", "l0")
    del old_block["text"]
    assert not rebuild.valid_blocks({"blocks": [old_block]})
    assert not rebuild.valid_blocks({"blocks": [block("paragraph", "l0", text="本文")]})
    assert not rebuild.valid_blocks({"blocks": [block("code", "l0", text=1)]})
    assert rebuild.blocks_mismatch({"blocks": [block("paragraph", "l0"), block("code", heading_level=1)]}) == (
        "$.blocks[1].heading_level: kind が heading 以外なのに 0 でない"
    )
    assert rebuild.blocks_mismatch({"other": []}) is not None
    assert rebuild.valid_blocks({"blocks": [
        block("code", "l0", text="src/"),
        block("running_head", box=[10, 10, 100, 30], text="章の名前"),
        block("page_number", box=[10, 50, 100, 70], text="142"),
    ]})


def test_render_haiku() -> None:
    layout = {"lines": [
        line(0, "見出し <1>"), line(1, "最初の"), line(2, "段落です。"),
        line(3, "one", (10, 20, 100, 60)), line(4, "two", (10, 20, 100, 60)),
        line(5, "if x < 2:"), line(6, "    print(x)"),
        line(7, 'x < "y"'), line(8, "余った & 行"),
    ]}
    data = {"blocks": [
        block("heading", "l0", heading_level=2),
        block("paragraph", "l1", "l2"),
        block("paragraph", "l3", "l4", "l999"),
        block("code", "l5", "l6"),
        block("equation", "l7", latex='x < "y"'),
        block("table", table_rows=[["<a>", "&b"]], box=[10, 10, 80, 50]),
        block("figure", box=[20, 20, 80, 80]),
    ]}
    assert rebuild.valid_blocks(data)
    notes = []
    html = rebuild.render_haiku("0001L", layout, data, 2456, 3720, {6: ("0001L-fig1.jpg", 10.26)}, notes)
    assert '<meta name="page-size-mm" content="37.7 30.0">' in html
    assert '<meta name="rebuild" content="haiku">' in html
    assert rebuild._parse_rebuild_meta(html).haiku_response is None
    assert 'padding: 12.00mm 15.00mm 12.00mm 15.00mm; font-size: 2.39mm;' in html
    assert "line-height: 1.5;" in html
    assert 'line-height: ' not in html.split('<div class="page" style="', 1)[1].split('">', 1)[0]
    assert '<h2 data-block="0" data-orig="0.4287 0.5143" data-orig-x="0.3980">見出し &lt;1&gt;</h2>' in html
    assert '<p data-block="1" data-orig="0.4287 0.5143" data-orig-x="0.3980">最初の段落です。</p>' in html
    assert '<p data-block="2" data-orig="0.4287 0.5428" data-orig-x="0.3980">one two</p>' in html
    assert (
        '<pre style="line-height: 1.744; font-size: 0.86em" data-block="3" data-orig="0.4287 0.5143" data-orig-x="0.3980">'
        '<code>if x &lt; 2:\n    print(x)</code></pre>'
    ) in html
    assert 'data-latex="x &lt; &quot;y&quot;"><span class="ocr">x &lt; &quot;y&quot;</span>' in html
    assert '<table data-block="5" data-orig="0.4002 0.5143" data-orig-x="0.3980"><tr><td>&lt;a&gt;</td><td>&amp;b</td></tr></table>' in html
    assert (
        '<figure class="ocr-figure" style="width: 10.26mm" data-block="6" data-orig="0.4287 0.5998" data-orig-x="0.4206">'
        '<img src="../figures/0001L-fig1.jpg"></figure>'
    ) in html
    assert '<p class="unplaced">余った &amp; 行</p>' in html
    assert "l999" not in html
    assert any("未配置の OCR 行が 1 件" in note for note in notes)
    assert any("存在しない line_id が 1 件" in note for note in notes)
    assert "../katex/katex.min.css" in html
    assert "../katex/katex.min.js" in html
    assert "white-space: pre-wrap; overflow-wrap: anywhere;" in html
    assert "page.scrollHeight > page.clientHeight + 1" in html
    assert "page.scrollWidth > page.clientWidth + 1" in html
    assert 'page.querySelectorAll("pre, table")' in html
    assert rebuild.FIT_SCALE_STEP == 0.99
    assert "scale = Math.max(0.6, scale * 0.99);" in html
    assert "block.scrollWidth > block.clientWidth + 1" in html
    assert 'document.body.dataset.overflow = "1"' in html
    assert "document.body.dataset.fitScale" in html
    assert "window.__pageReady = true;" in html


def test_haiku_transcriptions_and_code_style() -> None:
    layout = {"lines": [
        line(0, "文" * 10, (100, 20, 450, 60)),
        line(1, "文" * 10, (100, 80, 450, 120)),
        line(2, "src/", (100, 160, 145, 186)),
        line(3, "- cart/", (100, 184, 160, 210)),
        line(4, "item", (100, 214, 145, 240)),
    ]}
    data = {"blocks": [
        block("running_head", box=[25, 0, 175, 8], text="章 & 節"),
        block("paragraph", "l0", "l1"),
        block("code", "l2", "l3", "l4", text="src/\n├── cart/\n│   <item>&"),
        block("page_number", box=[50, 150, 70, 158], text="142"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 700, {}, [], scale=0.5)
    assert "background: #eee; padding: 0.5em; font-family: monospace;" in html
    assert 'font-size: 2.99mm; line-height: 5.13mm;' in html
    assert (
        '<pre style="margin-top: 0.316em; margin-left: 2.041em; line-height: 1.102; font-size: 0.70em"'
        ' data-block="2" data-orig="0.5034 0.6374" data-orig-x="0.3003">'
    ) in html
    assert '<code>src/\n├── cart/\n│   &lt;item&gt;&amp;</code></pre>' in html
    assert '<div class="running" data-block="0" data-orig="0.2353 0.2621" data-orig-x="0.2337">章 &amp; 節</div>' in html
    assert (
        '<div class="running" style="margin-top: 0.991em; margin-left: 1.786em"'
        ' data-block="3" data-orig="0.7379 0.7647" data-orig-x="0.3003">142</div>'
    ) in html


def test_code_padding_is_subtracted_from_both_adjacent_gaps() -> None:
    data = {"blocks": [
        block("paragraph", "l0"),
        block("code", "l1"),
        block("paragraph", "l2"),
    ]}
    for code_top, next_top, code_margin, next_margin in (
        (100, 160, "margin-top: 0.622em; ", ' style="margin-top: 0.436em"'),
        (80, 120, "", ""),
    ):
        layout = {"lines": [
            line(0, "文" * 10, (100, 20, 450, 60)),
            line(1, "code", (100, code_top, 450, code_top + 20)),
            line(2, "文" * 10, (100, next_top, 450, next_top + 40)),
        ]}
        html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
        assert f'<pre style="{code_margin}line-height: 2.143; font-size: 0.70em" data-block="1"' in html
        assert f'<p{next_margin} data-block="2"' in html
        with_running = {"blocks": [*data["blocks"][:2], block("running_head", text="柱"), data["blocks"][2]]}
        html = rebuild.render_haiku("0001L", layout, with_running, 700, 800, {}, [])
        assert '<div class="running" data-block="2">柱</div>' in html
        assert f'<p{next_margin} data-block="3"' in html


def test_code_review_ignores_whitespace_and_box_drawing() -> None:
    layout = {"lines": [line(0, "ｓｒｃ/"), line(1, "cart/\u3000")]}
    blocks = [block("code", "l0", "l1", text="src/\n  ├── cart/")]
    assert rebuild._code_review("0001L", layout, blocks) == []


def test_missing_code_transcription_uses_ocr_and_is_reported() -> None:
    layout = {"lines": [line(0, "if x < 2:"), line(1, "    print(x)")]}
    for transcription in ("", " \n\t\u3000"):
        blocks = [block("code", "l0", "l1", text=transcription)]
        data = {"blocks": blocks}
        assert rebuild.valid_blocks(data)
        html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
        assert "<code>if x &lt; 2:\n    print(x)</code>" in html
        assert rebuild._code_review("0001L", layout, blocks) == [{
            "page": "0001L", "block": 1, "reason": "code_text_missing",
            "ocr_chars": 14, "haiku_chars": 0,
        }]


def test_missing_running_transcription_requires_ocr_lines() -> None:
    layout = {"lines": [line(0, "柱")]}
    data = {"blocks": [
        block("running_head", "l0", text=" \t"),
        block("page_number", box=[20, 720, 40, 750]),
        block("running_head", text="\u3000"),
    ]}
    assert rebuild.valid_blocks(data)
    html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
    assert '<div class="running" data-block="0" data-orig="0.4517 0.5483" data-orig-x="0.3980">柱</div>' in html
    assert html.count('class="running"') == 1
    assert '<div class="bottom-running">' not in html


def test_haiku_body_left_uses_content_origin() -> None:
    text = "文" * 10
    for head_left, head_x, paragraph_x, paragraph_style in (
        (50, "0.2337", "0.3003", ' style="margin-left: 1.429em"'),
        (100, "0.2504", "0.2504", ""),
    ):
        layout = {"lines": [
            line(0, "柱", (head_left, 0, 250, 30)),
            line(1, text, (100, 40, 450, 80)),
        ]}
        data = {"blocks": [block("running_head", "l0"), block("paragraph", "l1")]}
        html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
        assert "padding: 12.00mm 15.00mm 12.00mm 15.00mm;" in html
        assert f'<div class="running" data-block="0" data-orig="0.3891 0.4723" data-orig-x="{head_x}">柱</div>' in html
        assert f'<p{paragraph_style} data-block="1" data-orig="0.5000 0.6109" data-orig-x="{paragraph_x}">{text}</p>' in html


def test_fixed_margins_ignore_the_adjacent_page() -> None:
    text = "文" * 10
    lines = [
        line(0, "柱", (300, 0, 420, 25)),
        line(1, text, (300, 45, 650, 85)),
        line(2, text, (370, 160, 720, 200)),
    ]
    blocks = [
        block("running_head", "l0"),
        block("paragraph", "l1", box=[0, 0, 1200, 900]),
        block("paragraph", "l2"),
    ]
    adjacent = line(3, "隣のページ", (10, 10, 180, 500))
    for unplaced in ([], [adjacent]):
        layout = {"lines": lines + unplaced}
        html = rebuild.render_haiku("0001L", layout, {"blocks": blocks}, 1200, 900, {}, [])
        assert '<meta name="content-box" content="300 0 720 200">' in html
        assert '<meta name="page-size-mm" content="65.9 41.1">' in html
        assert 'class="page" style="width: 65.9mm; height: 41.1mm; padding: 12.00mm 15.00mm 12.00mm 15.00mm;' in html
        body = re.search(r'<p(?: style="([^"]*)")? data-block="1" data-orig="[^"]+" data-orig-x="([^"]+)">', html)
        assert body is not None
        assert "margin-left" not in (body[1] or "")
        assert abs(float(body[2]) - 15 / (420 / rebuild.PX_PER_MM + 30)) < 0.0001
        assert re.search(r'<p style="[^"]*margin-left: 2.000em" data-block="2"', html)


def test_content_box_without_positioned_blocks() -> None:
    for lines, expected in (([line(0, "OCR")], "10 20 100 50"), ([], "0 0 117 234")):
        html = rebuild.render_haiku("0001L", {"lines": lines}, {"blocks": []}, 117, 234, {}, [])
        assert f'<meta name="content-box" content="{expected}">' in html


def test_haiku_spacing_and_indents() -> None:
    text = "文" * 10
    positions = [(135, 20), (100, 80), (100, 140), (170, 260), (170, 320), (100, 380), (135, 440)]
    layout = {"lines": [
        line(i, text, (x, y, x + 350, y + 40)) for i, (x, y) in enumerate(positions)
    ]}
    data = {"blocks": [
        block("paragraph", "l0", "l1", "l2"),
        block("paragraph", "l3", "l4"),
        block("list_item", "l5", "l6"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 700, {}, [])
    assert 'font-size: 2.99mm; line-height: 5.13mm;' in html
    assert f'<p style="text-indent: 1em" data-block="0" data-orig="0.1895 0.4055" data-orig-x="0.2276">{text * 3}</p>' in html
    assert (
        '<p style="margin-top: 1.714em; margin-left: 2.000em"'
        f' data-block="1" data-orig="0.5135 0.6485" data-orig-x="0.3184">{text * 2}</p>'
    ) in html
    assert (
        '<p class="li" style="padding-left: 1.000em; text-indent: -1.000em"'
        f' data-block="2" data-orig="0.6755 0.8105" data-orig-x="0.2276">{text * 2}</p>'
    ) in html

    for pitch, expected in ((40, "3.59mm"), (100, "6.58mm")):
        layout = {"lines": [line(i, text, (100, y, 450, y + 40)) for i, y in enumerate((20, 20 + pitch))]}
        data = {"blocks": [block("paragraph", "l0", "l1")]}
        html = rebuild.render_haiku("0001L", layout, data, 700, 700, {}, [])
        assert f'font-size: 2.99mm; line-height: {expected};' in html


def test_haiku_spacing_uses_block_font_scale() -> None:
    text = "文" * 10
    layout = {"lines": [
        line(0, text, (100, 20, 500, 60)),
        line(1, text, (100, 140, 500, 180)),
        line(2, "見出し", (160, 260, 500, 320)),
        line(3, "脚注1", (100, 500, 500, 540)),
        line(4, "脚注2", (160, 620, 500, 660)),
    ]}
    data = {"blocks": [
        block("paragraph", "l0"),
        block("paragraph", "l1"),
        block("heading", "l2", heading_level=2),
        block("footnote", "l3"),
        block("footnote", "l4"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
    assert f'<p style="margin-top: 1.500em" data-block="1" data-orig="0.2828 0.3262" data-orig-x="0.2337">{text}</p>' in html
    assert (
        '<h2 style="margin-top: 1.000em; margin-left: 1.000em; font-size: 1.50em; line-height: 1.150"'
        ' data-block="2" data-orig="0.4131 0.4783" data-orig-x="0.3136">見出し</h2>'
        in html
    )
    assert '.caption, .footnote, .running { font-size: 0.8em; }' in html
    assert (
        '<p class="footnote" style="margin-top: 1.875em; margin-left: 1.875em"'
        ' data-block="4" data-orig="0.8041 0.8475" data-orig-x="0.3136">脚注2</p>'
    ) in html


def test_haiku_spacing_uses_scaled_figure_and_table_boxes() -> None:
    text = "文" * 10
    layout = {"lines": [
        line(0, text, (100, 20, 450, 60)),
        line(1, text, (100, 80, 450, 120)),
        line(2, "図のラベル", (100, 260, 450, 280)),
        line(3, "表のセル", (100, 400, 450, 420)),
        line(4, text, (100, 720, 450, 760)),
    ]}
    data = {"blocks": [
        block("paragraph", "l0", "l1"),
        block("figure", "l2", box=[46, 100, 225, 150]),
        block("table", "l3", box=[47, 160, 225, 225], table_rows=[["セル"]]),
        block("paragraph", "l4"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 800, {1: ("figure.jpg", 29.91)}, [], scale=0.5)
    assert (
        '<figure class="ocr-figure" style="width: 29.91mm; margin-top: 1.714em"'
        ' data-block="1" data-orig="0.3139 0.4118" data-orig-x="0.2475">'
    ) in html
    assert '<table data-block="2" data-orig="0.4314 0.5588" data-orig-x="0.2504">' in html
    assert f'<p style="margin-top: 6.857em" data-block="3" data-orig="0.8233 0.8625" data-orig-x="0.2588">{text}</p>' in html


def test_haiku_headings_and_footnotes() -> None:
    text = "文" * 10
    layout = {"lines": [
        line(0, "6.1.3.1複雑な", (100, 20, 450, 80)),
        line(1, "図7-5デザイン", (100, 100, 450, 140)),
        line(2, "７．２設定", (100, 160, 450, 250)),
        line(3, "第1章はじめに", (100, 270, 450, 310)),
        line(4, text, (100, 330, 450, 370)),
        line(5, "脚注 <1>", (100, 640, 450, 680)),
        line(6, text, (100, 382, 450, 422)),
        line(7, "脚注 & 2", (100, 700, 450, 740)),
    ]}
    data = {"blocks": [
        *(block("heading", f"l{i}", heading_level=2) for i in range(4)),
        block("paragraph", "l4"),
        block("footnote", "l5"),
        block("paragraph", "l6"),
        block("footnote", "l7"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
    assert (
        '<h2 style="font-size: 1.50em; line-height: 1.150"'
        ' data-block="0" data-orig="0.1403 0.2002" data-orig-x="0.2504">6.1.3.1　複雑な</h2>'
    ) in html
    assert "図7-5デザイン</h2>" in html
    assert "第1章はじめに</h2>" in html
    assert 'font-size: 2.00em; line-height: 1.150" data-block="2" data-orig="0.2802 0.3701" data-orig-x="0.2504">７．２　設定</h2>' in html
    assert "display: flex; flex-direction: column;" in html
    assert ".footnotes { margin-top: auto; border-top: 0.2mm solid #888; }" in html
    body, footnotes = html.split('<div class="footnotes">', 1)
    assert body.count(text) == 2
    assert 'class="footnote"' not in body
    assert "margin-top" not in body.rsplit("<p", 1)[1]
    footnotes = footnotes.split("</div>", 1)[0]
    assert '<p class="footnote" data-block="5" data-orig="0.7598 0.7998" data-orig-x="0.2504">脚注 &lt;1&gt;</p>' in footnotes
    assert re.search(r'<p class="footnote"[^>]*>脚注 &amp; 2</p>', footnotes)


def test_large_headings_use_their_own_line_height() -> None:
    text = "文" * 10
    layout = {"lines": [
        line(0, text, (100, 20, 450, 55)),
        line(1, text, (100, 62, 450, 97)),
        line(2, "折り返した", (100, 110, 450, 180)),
        line(3, "見出し", (100, 201, 450, 271)),
        line(4, "一行の見出し", (100, 280, 450, 350)),
    ]}
    data = {"blocks": [
        block("paragraph", "l0", "l1"),
        block("heading", "l2", "l3", heading_level=2),
        block("heading", "l4", heading_level=2),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
    assert 'font-size: 2.99mm; line-height: 3.59mm;' in html
    assert (
        'font-size: 2.00em; line-height: 1.300" data-block="1" data-orig="0.3772 0.6408" data-orig-x="0.2504">折り返した見出し</h2>'
    ) in html
    assert 'font-size: 2.00em; line-height: 1.150" data-block="2" data-orig="0.6555 0.7701" data-orig-x="0.2504">一行の見出し</h2>' in html


def test_bottom_running_blocks() -> None:
    layout = {"lines": [
        line(0, "本文", (100, 450, 450, 490)),
        line(1, "脚注", (100, 640, 450, 670)),
        line(2, "下の柱", (100, 710, 450, 730)),
    ]}
    blocks = [
        block("page_number", box=[50, 5, 60, 9], text="上の番号"),
        block("page_number", box=[50, 215, 60, 225], text="本文より上の番号"),
        block("page_number", box=[50, 340, 60, 350], text="下の番号"),
        block("running_head", "l2"),
        block("running_head", text="座標のない柱"),
        block("paragraph", "l0"),
    ]
    for footnotes in ([block("footnote", "l1")], []):
        html = rebuild.render_haiku("0001L", layout, {"blocks": blocks + footnotes}, 700, 800, {}, [], scale=0.5)
        body, footer = html.split('<div class="bottom-running">', 1)
        assert body.index(">上の番号</div>") < body.index(">本文より上の番号</div>") < body.index(">本文</p>")
        assert '<div class="running" data-block="4">座標のない柱</div>' in body
        assert ">下の番号</div>" not in body
        assert ">下の柱</div>" not in body
        assert ">下の番号</div>" in footer
        assert ">下の柱</div>" in footer
        if footnotes:
            assert (
                '<div class="footnotes">\n<p class="footnote" data-block="6" data-orig="0.7698 0.7998" data-orig-x="0.2504">'
                '脚注</p>\n</div>'
            ) in body
        else:
            assert '<div class="footnotes">' not in body
            assert '.page > .bottom-running { margin-top: auto; }' in html


def test_running_row_stays_together_across_footer_threshold() -> None:
    for first_top, second_top in ((495, 505), (505, 495)):
        data = {"blocks": [
            block("running_head", box=[50, first_top, 180, first_top + 20], text="柱"),
            block("page_number", box=[560, second_top, 590, second_top + 20], text="12"),
        ]}
        html = rebuild.render_haiku("0001L", {"lines": []}, data, 700, 1000, {}, [])
        assert html.count('<div class="running-row"') == 1
        row = html.split('<div class="running-row"', 1)[1]
        assert row.split("</div>", 2)[0].endswith(">柱")
        assert row.split("</div>", 2)[1].endswith(">12")
        assert ('<div class="bottom-running">' in html) == (first_top > 500)


def test_running_row_anchors_left_and_right() -> None:
    layout = {"lines": [
        line(0, "柱", (75, 30, 180, 50)),
        line(1, "文" * 16, (40, 100, 600, 140)),
        line(2, "文" * 16, (40, 160, 600, 200)),
    ]}
    data = {"blocks": [
        block("running_head", "l0"),
        block("page_number", box=[540, 40, 570, 60], text="12"),
        block("paragraph", "l1", "l2"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
    assert html.count('<div class="running-row"') == 1
    assert '.running-row { position: relative; flex: none; }' in html
    assert '.running-row > .running { position: absolute; top: 0; white-space: nowrap; }' in html
    assert (
        '<div class="running-row" style="height: 1.716em">\n'
        '<div class="running" style="left: 2.99mm" data-block="0" data-orig="0.3114 0.3558" data-orig-x="0.2311">柱</div>\n'
        '<div class="running" style="right: 2.56mm" data-block="1" data-orig="0.3336 0.3780" data-orig-x="0.7415">12</div>\n'
        '</div>\n'
        '<p style="margin-top: 0.571em" data-block="2"'
    ) in html


def test_running_row_anchors_both_on_right() -> None:
    layout = {"lines": [line(0, "本文", (50, 100, 600, 140))]}
    data = {"blocks": [
        block("running_head", box=[400, 20, 530, 40], text="柱"),
        block("page_number", box=[560, 20, 590, 40], text="12"),
        block("paragraph", "l0"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
    assert (
        '<div class="running-row" style="height: 1.200em">\n'
        '<div class="running" style="right: 5.98mm" data-block="0" data-orig="0.3503 0.4002" data-orig-x="0.5832">柱</div>\n'
        '<div class="running" style="right: 0.85mm" data-block="1" data-orig="0.3503 0.4002" data-orig-x="0.7608">12</div>\n'
        '</div>'
    ) in html


def test_running_blocks_with_insufficient_overlap_stay_separate() -> None:
    layout = {"lines": [line(0, "本文", (50, 100, 600, 140))]}
    for top in (31, 50):
        data = {"blocks": [
            block("running_head", box=[50, 20, 180, 40], text="柱"),
            block("page_number", box=[560, top, 590, top + 20], text="12"),
            block("paragraph", "l0"),
        ]}
        html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
        assert '<div class="running-row"' not in html
        assert (
            '<div class="running" data-block="0" data-orig="0.3503 0.4002" data-orig-x="0.1948">柱</div>\n'
            '<div class="running" style="'
        ) in html
        assert re.search(r'<div class="running" style="[^"]*margin-left: [^"]+" data-block="1"[^>]*>12</div>', html)


def test_bottom_running_row_uses_first_top_for_margin() -> None:
    layout = {"lines": [line(0, "本文", (50, 100, 600, 140))]}
    data = {"blocks": [
        block("paragraph", "l0"),
        block("running_head", box=[50, 650, 180, 670], text="柱1"),
        block("running_head", box=[75, 710, 180, 730], text="柱2"),
        block("page_number", box=[560, 718, 590, 738], text="12"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 700, 800, {}, [])
    assert html.count('<div class="running-row"') == 1
    assert (
        '<div class="bottom-running">\n'
        '<div class="running" data-block="1" data-orig="0.7514 0.7732" data-orig-x="0.1948">柱1</div>\n'
        '<div class="running-row" style="height: 1.200em; margin-top: 1.000em">\n'
        '<div class="running" style="left: 2.14mm" data-block="2" data-orig="0.8167 0.8385" data-orig-x="0.2225">柱2</div>\n'
        '<div class="running" style="right: 0.85mm" data-block="3" data-orig="0.8254 0.8472" data-orig-x="0.7608">12</div>\n'
        '</div>\n</div>'
    ) in html


def test_empty_table_preserves_ocr_lines() -> None:
    layout = {"lines": [line(0, "<項目>"), line(1, "値 & 単位")]}
    for rows, ids, expected in (
        ([], ["l0"], "&lt;項目&gt;"),
        ([[" ", "\t"]], ["l0"], "&lt;項目&gt;"),
        ([["", ""], [""]], ["l0", "l1"], "&lt;項目&gt;<br>値 &amp; 単位"),
    ):
        data = {"blocks": [block("table", *ids, table_rows=rows, box=[10, 10, 80, 50])]}
        html = rebuild.render_haiku("0001L", layout, data, 117, 234, {}, [])
        assert f'<p class="table-text" data-block="0" data-orig="0.4377 0.5623" data-orig-x="0.3980">{expected}</p>' in html
        assert "<table" not in html


def test_empty_latex_preserves_ocr_lines() -> None:
    layout = {"lines": [line(0, "x < 2 & y"), line(1, "y > 0")]}
    for latex in ("", " \t\n"):
        data = {"blocks": [block("equation", "l0", "l1", latex=latex)]}
        assert rebuild.valid_blocks(data)
        notes = []
        html = rebuild.render_haiku("0001L", layout, data, 117, 234, {}, notes)
        assert "data-latex" not in html
        assert '<p data-block="0" data-orig="0.4517 0.5483" data-orig-x="0.3980">x &lt; 2 &amp; y<br>y &gt; 0</p>' in html
        assert notes == []


def test_content_box_includes_only_saved_figure_crops() -> None:
    layout = {"lines": [line(0, "図の説明", (100, 1317, 500, 1350))]}
    data = {"blocks": [
        block("figure", box=[60, 117, 500, 650]),
        block("caption", "l0"),
    ]}
    html = rebuild.render_haiku("0001L", layout, data, 1404, 2792, {}, [], scale=0.5)
    assert '<meta name="content-box" content="100 1317 500 1350">' in html
    assert 'data-block="0"' not in html
    html = rebuild.render_haiku(
        "0001L", layout, data, 1404, 2792, {0: ("figure.jpg", 75.21)}, [], scale=0.5,
    )
    assert '<meta name="content-box" content="100 234 1000 1350">' in html
    assert "padding: 12.00mm 15.00mm 12.00mm 15.00mm;" in html


def test_figure_preserves_ocr_lines() -> None:
    layout = {"lines": [
        {**line(0, "縦 & ラベル", (10, 10, 40, 100)), "vertical": "true"},
        line(1, "図の外", (0, 0, 10, 10)),
    ]}
    data = {"blocks": [block("figure", "l0", "l1", box=[10, 10, 50, 60])]}
    figures = {0: ("0001L-fig1.jpg", 6.84)}
    html = rebuild.render_haiku("0001L", layout, data, 150, 200, figures, [], scale=0.5)
    assert '.ocr-figure { position: relative;' in html
    figure = html.split('<figure class="ocr-figure"', 1)[1].split('</figure>', 1)[0]
    assert '<span class="ocr-box" data-vertical="true"' in figure
    assert 'left:0.000000%;top:0.000000%;width:25.000000%;height:80.000000%;' in figure
    assert 'font-size:25.000000cqw;writing-mode:vertical-rl' in figure
    assert '<span class="ocr-text">縦 &amp; ラベル</span>' in figure
    assert '.ocr-box { position: absolute; color: transparent;' in html
    assert '</figure><span class="ocr-hidden">図の外</span>' in html
    assert '.ocr-hidden { position: absolute; left: 0; top: 0; color: transparent;' in html
    assert 'fitOcrText();' in html
    without_crop = rebuild.render_haiku("0001L", layout, data, 150, 200, {}, [], scale=0.5)
    assert '<p data-block="0" data-orig="0.3687 0.6313" data-orig-x="0.4488">縦 &amp; ラベル図の外</p>' in without_crop


def test_estimate_font_size_mm() -> None:
    lines = [
        line(i, "文" * 33, (10, 20, 10 + width, 49))
        for i, width in enumerate((660, 630, 690))
    ]
    assert math.isclose(rebuild.estimate_font_size_mm(lines), 20 / 11.7)

    mixed = line(0, " Ａ 文 " + "a1 " * 10, (10, 20, 270, 49))
    assert math.isclose(rebuild.estimate_font_size_mm([mixed]), 20 / 11.7)

    short = line(0, "短い行", (10, 20, 100, 50))
    assert math.isclose(rebuild.estimate_font_size_mm([short]), 30 / 11.7 * 0.8)
    assert rebuild.estimate_font_size_mm([]) == 3.5


def test_figure_box() -> None:
    assert rebuild.source_box([10, 20, 40, 60], 0.5, 150, 200) == (20, 40, 80, 120)
    assert rebuild.source_box([-5, 10, 90, 120], 0.5, 150, 200) == (0, 20, 150, 200)
    assert rebuild.source_box([1, 1, 4, 4], 0.75, 150, 200) == (1, 1, 6, 6)
    image = np.zeros((200, 150, 3), dtype=np.uint8)
    image[20:200, :150] = (10, 20, 30)
    notes = []
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp) / "figures"
        blocks = [
            block("figure", box=[1, 1, 7, 10]),
            block("figure", box=[-5, 10, 90, 120]),
        ]
        figures, created = rebuild.save_figures("0001L", blocks, image, 0.5, directory, notes)
        assert list(figures) == [1]
        name, width = figures[1]
        assert created == [directory / name]
        data = (directory / name).read_bytes()
        assert data.startswith(b"\xff\xd8")
        digest = hashlib.sha256(data).hexdigest()[:12]
        assert name == f"0001L-fig1-{digest}.jpg"
        again, created_again = rebuild.save_figures("0001L", blocks, image, 0.5, directory, [])
        assert again == figures and created_again == []
        assert width == 190 / rebuild.PX_PER_MM
        crop = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        expected = image[20:200, :150]
        assert crop.shape == expected.shape
        assert cv2.absdiff(crop, expected).mean() < 3
        assert len(notes) == 1 and "20px 未満" in notes[0]


def test_image_and_prompt() -> None:
    image = np.zeros((200, 150, 3), dtype=np.uint8)
    jpeg, width, height, scale = rebuild.prepare_image(image, 100)
    assert (width, height, scale) == (75, 100, 0.5)
    assert cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR).shape == (100, 75, 3)
    prompt = rebuild.ocr_prompt([line(3, "本文")], width, height, scale)
    assert prompt.splitlines() == ["画像の幅: 75px、高さ: 100px", "l3\t[5,10,50,25]\t0.91\t本文"]


def test_fallback_image() -> None:
    image = np.full((128, 128, 3), 255, dtype=np.uint8)
    image[20:30, 16:112] = 225
    image[60:70, 16:112] = 20
    jpeg = rebuild.fallback_image(image)
    assert isinstance(jpeg, bytes) and jpeg.startswith(b"\xff\xd8")
    decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded.shape == image.shape
    assert decoded[22:28, 32:96].min() >= 250
    assert decoded[62:68, 32:96].max() <= 5


def test_fallback_image_preserves_large_gray_region() -> None:
    image = np.full((768, 768), 230, dtype=np.uint8)
    image[184:584, 184:584] = 160
    jpeg = rebuild.fallback_image(image)
    decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    assert decoded.shape == image.shape
    assert 180 <= decoded[224:544, 224:544].mean() < 230
    assert decoded[32:128, 32:128].mean() >= 245


def test_render_fallback() -> None:
    horizontal = line(0, "<1>")
    del horizontal["vertical"]
    lines = [
        horizontal,
        {**line(1, "日本語 & OCR"), "vertical": "false"},
        {**line(2, "縦書き", (100, 100, 140, 900)), "vertical": True},
    ]
    digest = "a" * 64
    html = rebuild.render_fallback("0001R", {"lines": lines}, 2456, 3720, page_sha256=digest)
    assert '<meta name="page-size-mm" content="209.9 317.9">' in html
    assert '<meta name="rebuild" content="fallback">' in html
    assert '<img src="0001R.fallback.jpg" style="width:100%;height:100%">' in html
    assert f'<meta name="fallback-image" content="{page_input.FALLBACK_IMAGE_VERSION}:{digest}">' in html
    assert "position: absolute; color: transparent; white-space: nowrap" in html
    assert 'left:0.85mm;top:1.71mm;width:7.69mm;height:2.56mm;font-size:2.56mm' in html
    assert html.count('<span class="ocr-box" data-vertical="false"') == 2
    assert (
        'data-vertical="true" style="left:8.55mm;top:8.55mm;'
        'width:3.42mm;height:68.38mm;font-size:3.42mm;writing-mode:vertical-rl"'
    ) in html
    assert html.count('<span class="ocr-text">') == len(lines)
    assert all(f'>{escape(item["text"])}</span>' in html for item in lines)
    assert 'text.scrollHeight : text.scrollWidth' in html
    assert 'transform-origin: 0 0' in html
    assert '`scale(1, ${scale})` : `scale(${scale}, 1)`' in html
    assert html.index('fitOcrText();') < html.index('window.__pageReady = true;')
    assert "katex" not in html


def _page_source(png: bytes) -> dict:
    return {"bytes": len(png), "sha256": hashlib.sha256(png).hexdigest()}


def _make_book(tmp: str) -> Path:
    book = Path(tmp) / "テスト" / "book-1"
    (book / "pages").mkdir(parents=True)
    (book / "layout").mkdir()
    image = np.arange(234 * 117 * 3, dtype=np.uint8).reshape(234, 117, 3)
    ok, png = cv2.imencode(".png", image)
    assert ok
    png_bytes = png.tobytes()
    (book / "pages" / "0001L.png").write_bytes(png_bytes)
    layout = {
        "page": "0001L", "image": "pages/0001L.png", "width": 117, "height": 234,
        "engine": "ndlocr-lite", "lines": [line(0, "テスト")], "text": "テスト",
        "source": _page_source(png_bytes),
    }
    (book / "layout" / "0001L.json").write_text(json.dumps(layout), encoding="utf-8")
    return book


def _saved_input_hashes(book: Path) -> dict[str, str]:
    page_bytes = (book / "pages" / "0001L.png").read_bytes()
    canonical_lines = '[{"box":[10,20,100,50],"id":"l0","text":"テスト"}]'
    return {
        "page_sha256": hashlib.sha256(page_bytes).hexdigest(),
        "layout_sha256": hashlib.sha256(canonical_lines.encode("utf-8")).hexdigest(),
    }


def _rebuild_input(book: Path) -> str:
    layout = json.loads((book / "layout" / "0001L.json").read_text(encoding="utf-8"))
    return page_input.html_input(page_input.page_sha256(book / "pages" / "0001L.png"), layout["lines"])


def _run(book: Path, *options: str, expected_status: int = 0) -> dict:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        status = rebuild.main(["--books-dir", str(book.parent), "--book", book.name, "--llm", "api", *options])
    assert status == expected_status
    assert str(book.parent) not in out.getvalue()
    summary = json.loads(out.getvalue())
    assert_summary(summary, "rebuild", book.name, status)
    return summary


def test_rebuild_katex_is_only_loaded_for_math(tmp_path, monkeypatch) -> None:
    book = _make_book(str(tmp_path))
    for page_id in ("0001R", "0002L"):
        for folder, extension in (("pages", "png"), ("layout", "json")):
            (book / folder / f"{page_id}.{extension}").write_bytes(
                (book / folder / f"0001L.{extension}").read_bytes(),
            )

    def request(_args, _jpeg, _prompt, _book, page_id):
        latex = "x < y" if page_id != "0002L" else ""
        data = {"blocks": [block("equation", "l0", latex=latex)]}
        return llm.LlmResult(
            data=data, backend="api", model="fake", usage={"input_tokens": 0, "output_tokens": 0},
            cost_usd=0, stop_reason="end_turn", raw=json.dumps(data),
        )

    monkeypatch.setattr(rebuild, "request_haiku", request)
    monkeypatch.setenv("BOOK_SCAN_CACHE", str(tmp_path / "cache"))
    assets = rebuild.katex_assets
    with patch.object(assets, "_download", side_effect=OSError(str(tmp_path))) as download:
        assert _run(book, "--pages", "2")["rebuilt"] == ["0002L"]
        download.assert_not_called()
        summary = _run(book, "--force")
    download.assert_called_once_with()
    assert summary["rebuilt"] == ["0001L", "0001R", "0002L"]
    assert sum("KaTeX を取得できなかったので数式を描いていません" in note for note in summary["warnings"]) == 1
    html_dir = book / "html"
    equation = (html_dir / "0001L.html").read_text(encoding="utf-8")
    assert 'data-latex="x &lt; y">x &lt; y</div>' in equation
    assert "../katex/" not in equation

    cache = assets.cache_dir()
    (cache / "fonts").mkdir(parents=True)
    files = {
        "katex.min.js": b"/* KaTeX */",
        "katex.min.css": b"@font-face{src:url(fonts/KaTeX_Main-Regular.woff2)}",
        "fonts/KaTeX_Main-Regular.woff2": b"font",
        "LICENSE": b"MIT",
    }
    for name, data in files.items():
        (cache / name).write_bytes(data)

    with patch.object(assets, "_download", side_effect=AssertionError("unexpected download")):
        summary = _run(book, "--force", "--reuse")
    assert summary["reused"] == ["0001L", "0001R", "0002L"]
    assert summary["warnings"] == []
    for page_id in summary["rebuilt"]:
        html = (html_dir / f"{page_id}.html").read_text(encoding="utf-8")
        assert ("../katex/katex.min.js" in html) == (page_id != "0002L")
        assert ("../katex/katex.min.css" in html) == (page_id != "0002L")
        assert "cdn.jsdelivr.net" not in html
        assert "document.body.dataset.fitScale" in html
        assert "window.__pageReady = true;" in html
    assert {name: (book / "katex" / name).read_bytes() for name in files} == files


def test_haiku_response() -> None:
    response = SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking="無視される"),
            SimpleNamespace(type="text", text=' {"blocks": ['),
            {"type": "text", "text": ']}\n'},
        ],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=100, output_tokens=40),
    )
    assert llm._response_text(response) == ' {"blocks": []}\n'
    expected_effort = "medium"

    def create(**kwargs):
        assert kwargs["max_tokens"] == 16000
        assert kwargs["output_config"] == {
            "effort": expected_effort, "format": {"type": "json_schema", "schema": rebuild.SCHEMA},
        }
        content = kwargs["messages"][0]["content"]
        assert content[0]["source"]["media_type"] == "image/jpeg"
        assert "l0\t[10,20,100,50]\t0.91\tテスト" in content[1]["text"]
        return response

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_path = book / "html" / "0001L.html"
        fallback_path = html_path.with_suffix(".fallback.html")
        raw_path = book / "html" / "0001L.haiku.json"
        meta_path = raw_path.with_suffix(".meta.json")
        with (
            patch.object(cli, "load_dotenv", return_value=None),
            patch.object(llm.os, "environ", {"ANTHROPIC_API_KEY": "unused-fake"}),
            patch.object(llm.anthropic, "Anthropic", return_value=contextlib.nullcontext(client)),
        ):
            for stop_reason in ("refusal", "max_tokens"):
                response.stop_reason = stop_reason
                summary = _run(book, "--force")
                assert summary["fallback"] == [{"page": "0001L", "reason": stop_reason}]
                assert summary["input_tokens"] == 100
                assert summary["output_tokens"] == 40
                assert summary["cost_usd"] == 0.00003 and summary["llm_backend"] == "api"
                assert '<meta name="rebuild" content="fallback">' in html_path.read_text(encoding="utf-8")
                assert not fallback_path.exists()
                assert not raw_path.exists()
                assert not meta_path.exists()
            response.stop_reason = "end_turn"
            summary = _run(book, "--force")
            assert summary["rebuilt"] == ["0001L"]
            html = html_path.read_text(encoding="utf-8")
            assert '<meta name="rebuild" content="haiku">' in html
            rebuild_input = _rebuild_input(book)
            assert f'<meta name="rebuild-input" content="{rebuild_input}">' in html
            layout = json.loads((book / "layout" / "0001L.json").read_text(encoding="utf-8"))
            assert fallback_path.read_text(encoding="utf-8") == rebuild.render_fallback(
                "0001L", layout, 117, 234, page_sha256=layout["source"]["sha256"], rebuild_input=rebuild_input,
            )
            assert html_path.with_suffix(".fallback.jpg").read_bytes().startswith(b"\xff\xd8")
            assert raw_path.read_bytes() == b' {"blocks": []}\n'
            saved_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            assert saved_meta == {
                "sent_width": 117, "sent_height": 234, "scale": 1.0,
                "page_width": 117, "page_height": 234,
                "model": "claude-haiku-5-5", "effort": "medium", "backend": "api",
                "response_sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest(),
                **_saved_input_hashes(book),
            }
            assert rebuild._parse_rebuild_meta(html).haiku_response == saved_meta["response_sha256"]
            original_meta = meta_path.read_bytes()
            expected_effort = "high"
            for content, stop_reason, reason in [
                ('{"blocks":[]}', "max_tokens", "max_tokens"),
                ("{", "end_turn", "JSON"),
                ('{"blocks":[{}]}', "end_turn", "スキーマ"),
            ]:
                response.stop_reason = stop_reason
                response.content = [{"type": "text", "text": content}]
                summary = _run(book, "--force", "--effort", "high")
                assert reason in summary["fallback"][0]["reason"]
                assert not fallback_path.exists()
                assert raw_path.read_bytes() == b' {"blocks": []}\n'
                assert meta_path.read_bytes() == original_meta
        usage = [
            json.loads(entry) for entry in (book / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert [entry["stop_reason"] for entry in usage] == [
            "refusal", "max_tokens", "end_turn", "max_tokens", "end_turn", "end_turn", "end_turn",
        ]
        # スキーマに合わない応答だけが 1 回再試行される（最後の 2 行）。
        assert [entry["attempt"] for entry in usage] == [1, 1, 1, 1, 1, 1, 2]
        assert [("rejected" in entry) for entry in usage] == [False] * 4 + [True, True, True]
        assert all(entry["stage"] == "rebuild" and entry["page"] == "0001L" for entry in usage)
        assert all(entry["cost_usd"] == 0.00003 for entry in usage)


def _blocks_response(blocks: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(
        content=[{"type": "text", "text": json.dumps({"blocks": blocks})}], stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=100, output_tokens=40),
    )


def test_haiku_schema_retry() -> None:
    # JSON スキーマには合うが blocks_mismatch で弾かれる応答（paragraph に text が入っている）。
    bad = _blocks_response([block("paragraph", "l0", text="本文")])
    good = _blocks_response([block("paragraph", "l0")])
    replies = []
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: replies.pop(0)))
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_path = book / "html" / "0001L.html"
        with (
            patch.object(cli, "load_dotenv", return_value=None),
            patch.object(llm.os, "environ", {"ANTHROPIC_API_KEY": "unused-fake"}),
            patch.object(llm.anthropic, "Anthropic", return_value=contextlib.nullcontext(client)),
        ):
            replies[:] = [bad, good]
            summary = _run(book, "--force")
            assert summary["rebuilt"] == ["0001L"] and summary["fallback"] == []
            assert summary["input_tokens"] == 200 and summary["output_tokens"] == 80
            assert summary["cost_usd"] == 0.00006
            assert '<meta name="rebuild" content="haiku">' in html_path.read_text(encoding="utf-8")
            rejected = sorted((book / "rejected").iterdir())
            assert len(rejected) == 1
            saved = json.loads(rejected[0].read_text(encoding="utf-8"))
            assert saved["page"] == "0001L" and saved["stage"] == "rebuild" and saved["attempt"] == 1
            assert saved["mismatch"].startswith("$.blocks[0].text: ")
            usage = [json.loads(entry) for entry in (book / "usage.jsonl").read_text(encoding="utf-8").splitlines()]
            assert [entry["attempt"] for entry in usage] == [1, 2]
            assert usage[0]["rejected"] == rejected[0].name and "rejected" not in usage[1]

            replies[:] = [bad, bad]
            summary = _run(book, "--force")
            assert summary["fallback"] == [{"page": "0001L", "reason": llm.INVALID_SCHEMA}]
            assert summary["input_tokens"] == 200
            assert '<meta name="rebuild" content="fallback">' in html_path.read_text(encoding="utf-8")
            assert len(list((book / "rejected").iterdir())) == 3
        usage = (book / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(usage) == 4


def test_no_haiku_cli() -> None:
    assert cli.parse_pages("2, 1-3, 0001") == [2, 1, 3]
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        (book / "pages" / "0001R.png").write_bytes((book / "pages" / "0001L.png").read_bytes())
        with (
            patch.object(cli, "load_dotenv", return_value=None) as load_dotenv,
            patch.object(llm.os, "environ", {"ANTHROPIC_API_KEY": "unused-fake"}),
            patch.object(
                llm.anthropic, "Anthropic", side_effect=AssertionError("unexpected API client"),
            ) as anthropic_client,
        ):
            summary = _run(book, "--no-haiku", "--pages", "1", expected_status=1)
            assert _run(book, "--no-haiku", expected_status=1)["skipped"] == ["0001L"]
        anthropic_client.assert_not_called()
        assert load_dotenv.call_count == 2
        assert summary["pages"] == ["0001L", "0001R"]
        assert summary["fallback"] == [{"page": "0001L", "reason": "--no-haiku"}]
        assert summary["failed"] == [{"page": "0001R", "reason": "layout がありません"}]
        assert summary["input_tokens"] == summary["output_tokens"] == 0
        assert not (book / "usage.jsonl").exists()
        html = (book / "html" / "0001L.html").read_text(encoding="utf-8")
        assert '<meta name="page-size-mm" content="10.0 20.0">' in html
        assert 'src="0001L.fallback.jpg"' in html
        assert (book / "html" / "0001L.fallback.jpg").read_bytes().startswith(b"\xff\xd8")
        assert "テスト</span>" in html


def test_backfill_existing_haiku_page() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_dir = book / "html"
        html_dir.mkdir()
        rebuild_input = _rebuild_input(book)
        meta = f'<meta name="rebuild-input" content="{rebuild_input}">'
        haiku = '<meta name="rebuild" content="haiku"><meta name="content-box" content="10 20 100 50">' + meta
        haiku_path = html_dir / "0001L.html"
        haiku_path.write_text(haiku, encoding="utf-8")
        image_html = html_dir / "0001R.html"
        image_html.write_text('<meta name="rebuild" content="fallback">' + meta, encoding="utf-8")
        (html_dir / "0002.html").write_text(haiku, encoding="utf-8")
        fallback_path = haiku_path.with_suffix(".fallback.html")
        blocked_fallback = html_dir / "0002.fallback.html"
        blocked_fallback.mkdir()
        image = (book / "pages" / "0001L.png").read_bytes()
        layout_bytes = (book / "layout" / "0001L.json").read_bytes()
        for page_id in ("0001R", "0002"):
            (book / "pages" / f"{page_id}.png").write_bytes(image)
            (book / "layout" / f"{page_id}.json").write_bytes(layout_bytes)

        with (
            patch.object(cli, "load_dotenv", return_value=None) as load_dotenv,
            patch.object(llm.anthropic, "Anthropic", side_effect=AssertionError("unexpected API client")),
        ):
            summary = _run(book, expected_status=1)
            repeated = _run(book, expected_status=1)
            fallback_path.write_text('<meta name="rebuild-input" content="outdated">', encoding="utf-8")
            image_html.with_suffix(".fallback.jpg").unlink()
            refreshed = _run(book, expected_status=1)
            image_jpeg = image_html.with_suffix(".fallback.jpg")
            current_jpeg = image_jpeg.read_bytes()
            page_sha256 = hashlib.sha256(image).hexdigest()
            current_meta = page_input.fallback_image_input(page_sha256)
            image_html.write_text(
                image_html.read_text(encoding="utf-8").replace(current_meta, f"1:{page_sha256}"),
                encoding="utf-8",
            )
            image_jpeg.write_bytes(current_jpeg + b"version 1")
            upgraded = _run(book, expected_status=1)
        assert load_dotenv.call_count == 4
        assert summary["skipped"] == ["0001L", "0001R", "0002"]
        assert summary["fallback_written"] == ["0001L", "0001R"]
        assert [failure["page"] for failure in summary["failed"]] == ["0002"]
        assert "画像ページを書けませんでした" in summary["failed"][0]["reason"]
        assert any(note.startswith("0002:") and "画像ページを書けませんでした" in note for note in summary["warnings"])
        assert repeated["fallback_written"] == []
        assert refreshed["skipped"] == summary["skipped"]
        assert refreshed["fallback_written"] == ["0001L", "0001R"]
        assert upgraded["fallback_written"] == ["0001R"]
        assert image_jpeg.read_bytes() == current_jpeg
        assert haiku_path.read_text(encoding="utf-8") == haiku
        assert (html_dir / "0002.html").read_text(encoding="utf-8") == haiku
        layout = json.loads((book / "layout" / "0001L.json").read_text(encoding="utf-8"))
        assert fallback_path.read_text(encoding="utf-8") == rebuild.render_fallback(
            "0001L", layout, 117, 234, page_sha256=layout["source"]["sha256"], rebuild_input=rebuild_input,
        )
        assert image_html.read_text(encoding="utf-8") == rebuild.render_fallback(
            "0001R", layout, 117, 234, page_sha256=layout["source"]["sha256"], rebuild_input=rebuild_input,
        )
        assert image_html.with_suffix(".fallback.jpg").read_bytes().startswith(b"\xff\xd8")
        assert (book / "pages" / "0001R.png").read_bytes() == image
        assert not (html_dir / "0001R.fallback.html").exists()
        assert blocked_fallback.is_dir()


def test_rebuilds_existing_html_when_inputs_change() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_path = book / "html" / "0001L.html"
        html_path.parent.mkdir()
        html_path.write_text('<meta name="rebuild" content="fallback">旧版', encoding="utf-8")
        page_path = book / "pages" / "0001L.png"
        layout_path = book / "layout" / "0001L.json"
        with patch.object(cli, "load_dotenv", return_value=None) as load_dotenv:
            legacy = _run(book, "--no-haiku")
            original_input = _rebuild_input(book)
            original_html = html_path.read_text(encoding="utf-8")
            assert "旧版" not in original_html
            assert f'<meta name="rebuild-input" content="{original_input}">' in original_html
            assert _run(book, "--no-haiku")["skipped"] == ["0001L"]
            assert html_path.read_text(encoding="utf-8") == original_html

            ok, replacement = cv2.imencode(".png", np.zeros((234, 117, 3), dtype=np.uint8))
            assert ok
            replacement_bytes = replacement.tobytes()
            page_path.write_bytes(replacement_bytes)
            layout = json.loads(layout_path.read_text(encoding="utf-8"))
            layout["source"] = _page_source(replacement_bytes)
            layout_path.write_text(json.dumps(layout), encoding="utf-8")
            changed_page = _run(book, "--no-haiku")
            changed_input = _rebuild_input(book)
            assert changed_input != original_input
            assert f'<meta name="rebuild-input" content="{changed_input}">' in html_path.read_text(encoding="utf-8")

            layout["lines"][0]["text"] = "更新後の OCR"
            layout_path.write_text(json.dumps(layout), encoding="utf-8")
            changed_layout = _run(book, "--no-haiku")
        assert load_dotenv.call_count == 4
        updated_html = html_path.read_text(encoding="utf-8")
        assert changed_input not in updated_html
        assert "更新後の OCR</span>" in updated_html
        for summary, reason in ((legacy, "入力の記録がない"), (changed_page, "入力が変わった"),
                                (changed_layout, "入力が変わった")):
            assert summary["skipped"] == summary["failed"] == []
            assert summary["fallback"] == [{"page": "0001L", "reason": "--no-haiku"}]
            assert any(reason in note for note in summary["warnings"])


def test_rebuilds_when_only_orientation_changes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        layout_path = book / "layout" / "0001L.json"
        html_path = book / "html" / "0001L.html"
        with patch.object(cli, "load_dotenv", return_value=None) as load_dotenv:
            _run(book, "--no-haiku")
            assert 'data-vertical="false"' in html_path.read_text(encoding="utf-8")
            layout = json.loads(layout_path.read_text(encoding="utf-8"))
            layout["lines"][0]["vertical"] = " TRUE "
            layout_path.write_text(json.dumps(layout), encoding="utf-8")
            summary = _run(book, "--no-haiku")
        assert load_dotenv.call_count == 2
        assert summary["skipped"] == summary["failed"] == []
        assert summary["fallback"] == [{"page": "0001L", "reason": "--no-haiku"}]
        assert 'data-vertical="true"' in html_path.read_text(encoding="utf-8")


def test_rejects_unverified_layout_source() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        layout_path = book / "layout" / "0001L.json"
        layout = json.loads(layout_path.read_text(encoding="utf-8"))
        valid = layout.pop("source")
        html_path = book / "html" / "0001L.html"
        fallback_path = html_path.with_suffix(".fallback.html")
        reason = "layout が今のページ画像のものではありません。ocr.py をやり直してください"
        bad_sources = (
            {},
            {"source": "legacy"},
            {"source": {"mtime_ns": 123}},
            {"source": {**valid, "bytes": float(valid["bytes"])}},
            {"source": {**valid, "bytes": valid["bytes"] + 1}},
            {"source": {**valid, "sha256": "0" * 64}},
        )
        with patch.object(cli, "load_dotenv", return_value=None) as load_dotenv:
            for bad_source in bad_sources:
                layout_path.write_text(json.dumps({**layout, **bad_source}), encoding="utf-8")
                summary = _run(book, "--no-haiku", expected_status=1)
                assert summary["failed"] == [{"page": "0001L", "reason": reason}]
                assert not html_path.exists()
                assert not fallback_path.exists()

            haiku = '<meta name="rebuild" content="haiku">' + (
                f'<meta name="rebuild-input" content="{_rebuild_input(book)}">'
            )
            html_path.write_text(haiku, encoding="utf-8")
            summary = _run(book, expected_status=1)
            assert summary["failed"] == [{"page": "0001L", "reason": reason}]
            assert summary["skipped"] == summary["fallback_written"] == []
            assert any("入力を確認できない" in note for note in summary["warnings"])
            assert html_path.read_text(encoding="utf-8") == haiku
            assert not fallback_path.exists()
        assert load_dotenv.call_count == len(bad_sources) + 1


def test_missing_key() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        with (
            patch.object(cli, "load_dotenv", return_value=None) as load_dotenv,
            patch.object(llm.os, "environ", {}),
            patch.object(llm.anthropic, "Anthropic", side_effect=AssertionError("unexpected API client")),
        ):
            summary = _run(book)
        assert load_dotenv.call_count == 2
        assert summary["fallback"] == [{"page": "0001L", "reason": "API キーがありません"}]
        assert summary["warnings"] == ["Haiku を呼べないため画像のページを作ります（API キーがありません）"]


def test_unavailable_cli_stops_calls_after_first_page() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        first, second = "0001L", "0001R"
        (book / "pages" / f"{second}.png").write_bytes((book / "pages" / f"{first}.png").read_bytes())
        layout = json.loads((book / "layout" / f"{first}.json").read_text(encoding="utf-8"))
        layout.update(page=second, image=f"pages/{second}.png")
        (book / "layout" / f"{second}.json").write_text(json.dumps(layout), encoding="utf-8")
        with (
            patch.object(cli, "load_dotenv"),
            patch.object(llm, "call_json", side_effect=llm.LlmUnavailable(llm.CLAUDE_LOGIN)) as request,
        ):
            summary = _run(book, "--llm", "claude-cli")
        request.assert_called_once()
        assert request.call_args.kwargs["backend"] == "claude-cli"
        assert summary["fallback"] == [{"page": page, "reason": llm.CLAUDE_LOGIN} for page in (first, second)]
        assert summary["warnings"] == [f"Haiku を呼べないため画像のページを作ります（{llm.CLAUDE_LOGIN}）"]
        assert summary["llm_backend"] is None and summary["cost_usd"] == 0.0


def _write_saved_meta(path: Path, **overrides) -> None:
    meta = {
        "sent_width": 58, "sent_height": 117, "scale": 0.5,
        "page_width": 117, "page_height": 234,
        "model": "claude-haiku-5-5", "effort": "medium",
        **overrides,
    }
    path.write_text(json.dumps(meta), encoding="utf-8")


def test_reuse_without_key() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_path = book / "html" / "0001L.html"
        html_path.parent.mkdir()
        html_path.write_text("before", encoding="utf-8")
        saved = html_path.with_suffix(".haiku.json")
        data = {"blocks": [
            block("figure", box=[5, 5, 35, 40]),
            block("list_item", "l0"),
        ]}
        saved.write_text(json.dumps(data), encoding="utf-8")
        _write_saved_meta(
            saved.with_suffix(".meta.json"), **_saved_input_hashes(book),
            response_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(),
        )
        with (
            patch.object(cli, "load_dotenv", return_value=None) as load_dotenv,
            patch.object(llm.os, "environ", {"ANTHROPIC_API_KEY": ""}),
            patch.object(llm.anthropic, "Anthropic", side_effect=AssertionError("unexpected API client")),
            patch.object(rebuild, "prepare_image", side_effect=AssertionError("unexpected JPEG encoding")),
        ):
            summary = _run(book, "--force", "--reuse", "--max-edge", "234")
            html = html_path.read_text(encoding="utf-8")
            legacy = re.sub(r'<meta name="content-box" content="[^"]+">\n', "", html)
            assert legacy != html
            html_path.write_text(legacy, encoding="utf-8")
            migrated = _run(book)
            assert migrated["rebuilt"] == migrated["reused"] == ["0001L"]
            assert html_path.read_text(encoding="utf-8") == html
            assert _run(book)["skipped"] == ["0001L"]
            layout_path = book / "layout" / "0001L.json"
            layout = json.loads(layout_path.read_text(encoding="utf-8"))
            layout["source"]["mtime_ns"] = 456
            layout_path.write_text(json.dumps(layout), encoding="utf-8")
            after_source_change = _run(book, "--force", "--reuse", "--max-edge", "234")
        assert load_dotenv.call_count == 4
        assert summary["rebuilt"] == summary["reused"] == ["0001L"]
        assert after_source_change["rebuilt"] == after_source_change["reused"] == ["0001L"]
        assert summary["fallback"] == summary["failed"] == []
        assert summary["input_tokens"] == summary["output_tokens"] == 0
        assert not (book / "usage.jsonl").exists()
        assert json.loads(saved.read_text(encoding="utf-8")) == data
        html = html_path.read_text(encoding="utf-8")
        assert '<meta name="rebuild" content="haiku">' in html
        saved_meta = json.loads(saved.with_suffix(".meta.json").read_text(encoding="utf-8"))
        assert rebuild._parse_rebuild_meta(html).haiku_response == saved_meta["response_sha256"]
        assert re.search(r'<p class="li" data-block="\d+" data-orig="[\d.]+ [\d.]+" data-orig-x="[\d.]+">テスト</p>', html)
        assert "padding: 12.00mm 15.00mm 12.00mm 15.00mm" in html
        (figure_path,) = (book / "figures").glob("0001L-fig1-*.jpg")
        source = cv2.imdecode(np.fromfile(book / "pages" / "0001L.png", np.uint8), cv2.IMREAD_COLOR)
        ok, expected = cv2.imencode(".jpg", source[10:80, 10:70], [cv2.IMWRITE_JPEG_QUALITY, 90])
        assert ok
        assert figure_path.read_bytes() == expected.tobytes()


def test_reuse_rebuilds_response_without_text_and_reports_code_difference() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_dir = book / "html"
        html_dir.mkdir()
        saved = html_dir / "0001L.haiku.json"
        old_block = block("paragraph", "l0")
        del old_block["text"]
        saved.write_text(json.dumps({"blocks": [old_block]}), encoding="utf-8")
        _write_saved_meta(
            saved.with_suffix(".meta.json"), **_saved_input_hashes(book),
            response_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(),
        )
        data = {"blocks": [
            block("page_number", box=[60, 200, 70, 220], text="142"),
            block("code", "l0", text="  テスト行\n└──"),
        ]}
        response = SimpleNamespace(
            content=[{"type": "text", "text": json.dumps(data)}], stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=100, output_tokens=40),
        )
        client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: response))
        with (
            patch.object(cli, "load_dotenv", return_value=None),
            patch.object(llm.os, "environ", {"ANTHROPIC_API_KEY": "unused-fake"}),
            patch.object(llm.anthropic, "Anthropic", return_value=contextlib.nullcontext(client)) as anthropic_client,
        ):
            summary = _run(book, "--reuse")
            reused = _run(book, "--force", "--reuse")
        assert anthropic_client.call_count == 1
        assert summary["rebuilt"] == reused["reused"] == ["0001L"]
        assert summary["reused"] == []
        assert any("スキーマに合いませんでした" in note for note in summary["warnings"])
        assert json.loads(saved.read_text(encoding="utf-8")) == data
        assert summary["review"] == reused["review"] == [{
            "page": "0001L", "block": 2, "reason": "code_text_differs",
            "ocr_chars": 3, "haiku_chars": 4,
        }]


def test_reuse_rejects_missing_or_invalid_meta() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_dir = book / "html"
        html_dir.mkdir()
        (html_dir / "0001L.haiku.json").write_text('{"blocks": []}', encoding="utf-8")
        meta_path = html_dir / "0001L.haiku.meta.json"
        with (
            patch.object(cli, "load_dotenv", return_value=None),
            patch.object(llm.os, "environ", {}),
            patch.object(llm.anthropic, "Anthropic", side_effect=AssertionError("unexpected API client")),
        ):
            missing = _run(book, "--force", "--reuse")
            _write_saved_meta(meta_path)
            missing_hashes = _run(book, "--force", "--reuse")
            _write_saved_meta(meta_path, **_saved_input_hashes(book))
            missing_response_hash = _run(book, "--force", "--reuse")
            _write_saved_meta(meta_path, page_height=236)
            mismatched = _run(book, "--force", "--reuse")
            _write_saved_meta(meta_path, scale=0)
            invalid = _run(book, "--force", "--reuse")
        for summary, note in (
            (missing, "メタデータがありません"),
            (missing_hashes, "入力のハッシュがありません"),
            (missing_response_hash, "本文のハッシュがありません"),
            (mismatched, "ページ画像の寸法が一致しません"),
            (invalid, "メタデータが壊れています"),
        ):
            assert summary["reused"] == summary["rebuilt"] == summary["failed"] == []
            assert summary["fallback"] == [{"page": "0001L", "reason": "API キーがありません"}]
            assert any(note in message for message in summary["warnings"])
        assert '<meta name="rebuild" content="fallback">' in (html_dir / "0001L.html").read_text(encoding="utf-8")


def test_reuse_rejects_changed_response() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_dir = book / "html"
        html_dir.mkdir()
        saved = html_dir / "0001L.haiku.json"
        saved.write_bytes(b'{"blocks": []}')
        _write_saved_meta(
            saved.with_suffix(".meta.json"), **_saved_input_hashes(book),
            response_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(),
        )
        saved.write_bytes(b'{"blocks": []}\r\n')
        with (
            patch.object(cli, "load_dotenv", return_value=None),
            patch.object(llm.os, "environ", {}),
            patch.object(llm.anthropic, "Anthropic", side_effect=AssertionError("unexpected API client")),
        ):
            summary = _run(book, "--reuse")
        assert summary["reused"] == summary["rebuilt"] == summary["failed"] == []
        assert summary["fallback"] == [{"page": "0001L", "reason": "API キーがありません"}]
        assert any("本文のハッシュが一致しません" in note for note in summary["warnings"])


def test_reuse_rejects_changed_inputs() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = _make_book(tmp)
        html_dir = book / "html"
        html_dir.mkdir()
        saved = html_dir / "0001L.haiku.json"
        saved.write_text('{"blocks": []}', encoding="utf-8")
        _write_saved_meta(
            saved.with_suffix(".meta.json"), **_saved_input_hashes(book),
            response_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(),
        )
        page_path = book / "pages" / "0001L.png"
        original_png = page_path.read_bytes()
        ok, changed_png = cv2.imencode(".png", np.zeros((234, 117, 3), dtype=np.uint8))
        assert ok
        with (
            patch.object(cli, "load_dotenv", return_value=None),
            patch.object(llm.os, "environ", {}),
            patch.object(llm.anthropic, "Anthropic", side_effect=AssertionError("unexpected API client")),
        ):
            changed_bytes = changed_png.tobytes()
            page_path.write_bytes(changed_bytes)
            layout_path = book / "layout" / "0001L.json"
            layout = json.loads(layout_path.read_text(encoding="utf-8"))
            layout["source"] = _page_source(changed_bytes)
            layout_path.write_text(json.dumps(layout), encoding="utf-8")
            changed_page = _run(book, "--force", "--reuse")
            page_path.write_bytes(original_png)
            layout["source"] = _page_source(original_png)
            layout["lines"][0]["text"] = "変更後の OCR"
            layout_path.write_text(json.dumps(layout), encoding="utf-8")
            changed_layout = _run(book, "--force", "--reuse")
        for summary, note in (
            (changed_page, "ページ画像のハッシュが一致しません"),
            (changed_layout, "OCR 行のハッシュが一致しません"),
        ):
            assert summary["reused"] == summary["rebuilt"] == summary["failed"] == []
            assert summary["fallback"] == [{"page": "0001L", "reason": "API キーがありません"}]
            assert any(note in message for message in summary["warnings"])
        assert "変更後の OCR</span>" in (html_dir / "0001L.html").read_text(encoding="utf-8")


def test_save_figures_failure_removes_new_files() -> None:
    image = np.zeros((200, 150, 3), dtype=np.uint8)
    image[:100] = 50
    blocks = [block("figure", box=[0, 0, 60, 40]), block("figure", box=[0, 50, 60, 90])]
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp) / "figures"
        directory.mkdir()
        old = directory / "0001L-fig1.png"
        old.write_bytes(b"old")
        real_imencode = cv2.imencode
        calls = []

        def failing_imencode(ext, img, *rest):
            calls.append(1)
            if len(calls) == 2:
                return False, None
            return real_imencode(ext, img, *rest)

        with patch.object(rebuild.cv2, "imencode", failing_imencode):
            try:
                rebuild.save_figures("0001L", blocks, image, 1.0, directory, [])
            except ValueError:
                pass
            else:
                raise AssertionError("expected ValueError")
        assert len(calls) == 2
        assert [path.name for path in directory.iterdir()] == ["0001L-fig1.png"]
        assert old.read_bytes() == b"old"


def _reuse_book(tmp: str, box: list[int]) -> tuple[Path, Path]:
    book = _make_book(tmp)
    html_dir = book / "html"
    html_dir.mkdir()
    saved = html_dir / "0001L.haiku.json"
    saved.write_text(json.dumps({"blocks": [block("figure", box=box), block("list_item", "l0")]}), encoding="utf-8")
    _write_saved_meta(
        saved.with_suffix(".meta.json"), **_saved_input_hashes(book),
        response_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(),
    )
    return book, html_dir / "0001L.html"


def _run_reuse(book: Path, *, expected_status: int = 0) -> dict:
    with (
        patch.object(cli, "load_dotenv", return_value=None),
        patch.object(llm.os, "environ", {}),
        patch.object(llm.anthropic, "Anthropic", side_effect=AssertionError("unexpected API client")),
    ):
        return _run(book, "--force", "--reuse", "--max-edge", "234", expected_status=expected_status)


def test_rebuild_replaces_stale_figures() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book, html_path = _reuse_book(tmp, [5, 5, 35, 40])
        figures = book / "figures"
        figures.mkdir()
        (figures / "0001L-fig1.png").write_bytes(b"legacy")
        (figures / "0001L-fig1-0123456789ab.png").write_bytes(b"old PNG")
        (figures / "0001-fig1.png").write_bytes(b"other page")
        (figures / "0001LR-fig1-0123456789ab.jpg").write_bytes(b"other page")
        assert _run_reuse(book)["rebuilt"] == ["0001L"]
        assert not list(figures.glob("0001L-fig*.png"))
        (first,) = [p.name for p in figures.glob("0001L-fig*.jpg")]
        assert f'../figures/{first}"' in html_path.read_text(encoding="utf-8")
        assert (figures / "0001-fig1.png").exists()
        assert (figures / "0001LR-fig1-0123456789ab.jpg").exists()

        saved = html_path.with_suffix(".haiku.json")
        saved.write_text(json.dumps({"blocks": [block("figure", box=[10, 10, 50, 60])]}), encoding="utf-8")
        _write_saved_meta(
            saved.with_suffix(".meta.json"), **_saved_input_hashes(book),
            response_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(),
        )
        old_html = html_path.read_text(encoding="utf-8")
        assert _run_reuse(book)["rebuilt"] == ["0001L"]
        (second,) = [p.name for p in figures.glob("0001L-fig*.jpg")]
        assert second != first
        new_html = html_path.read_text(encoding="utf-8")
        assert f'../figures/{second}"' in new_html and first not in new_html

        # HTML の書き込みに失敗したら、古い HTML と古い図を残し、新しい図を残さない。
        saved.write_text(json.dumps({"blocks": [block("figure", box=[20, 20, 60, 90])]}), encoding="utf-8")
        _write_saved_meta(
            saved.with_suffix(".meta.json"), **_saved_input_hashes(book),
            response_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(),
        )
        real_write_text = rebuild._write_text

        def failing_write_text(path: Path, content: str) -> None:
            if path == html_path:
                raise OSError("disk full")
            real_write_text(path, content)

        with patch.object(rebuild, "_write_text", failing_write_text):
            summary = _run_reuse(book, expected_status=1)
        assert [item["page"] for item in summary["failed"]] == ["0001L"]
        assert html_path.read_text(encoding="utf-8") == new_html
        assert [p.name for p in figures.glob("0001L-fig*.jpg")] == [second]


if __name__ == "__main__":
    test_transcribed_block_validation()
    test_render_haiku()
    test_haiku_transcriptions_and_code_style()
    test_code_padding_is_subtracted_from_both_adjacent_gaps()
    test_code_review_ignores_whitespace_and_box_drawing()
    test_missing_code_transcription_uses_ocr_and_is_reported()
    test_missing_running_transcription_requires_ocr_lines()
    test_haiku_body_left_uses_content_origin()
    test_fixed_margins_ignore_the_adjacent_page()
    test_content_box_without_positioned_blocks()
    test_haiku_spacing_and_indents()
    test_haiku_spacing_uses_block_font_scale()
    test_haiku_spacing_uses_scaled_figure_and_table_boxes()
    test_haiku_headings_and_footnotes()
    test_large_headings_use_their_own_line_height()
    test_bottom_running_blocks()
    test_running_row_stays_together_across_footer_threshold()
    test_running_row_anchors_left_and_right()
    test_running_row_anchors_both_on_right()
    test_running_blocks_with_insufficient_overlap_stay_separate()
    test_bottom_running_row_uses_first_top_for_margin()
    test_empty_table_preserves_ocr_lines()
    test_empty_latex_preserves_ocr_lines()
    test_content_box_includes_only_saved_figure_crops()
    test_figure_preserves_ocr_lines()
    test_estimate_font_size_mm()
    test_figure_box()
    test_save_figures_failure_removes_new_files()
    test_image_and_prompt()
    test_fallback_image()
    test_fallback_image_preserves_large_gray_region()
    test_render_fallback()
    test_haiku_response()
    test_no_haiku_cli()
    test_backfill_existing_haiku_page()
    test_rebuilds_existing_html_when_inputs_change()
    test_rebuilds_when_only_orientation_changes()
    test_rejects_unverified_layout_source()
    test_missing_key()
    test_unavailable_cli_stops_calls_after_first_page()
    test_reuse_without_key()
    test_reuse_rebuilds_response_without_text_and_reports_code_difference()
    test_reuse_rejects_missing_or_invalid_meta()
    test_reuse_rejects_changed_response()
    test_reuse_rejects_changed_inputs()
    test_rebuild_replaces_stale_figures()
    print("OK")
