# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pytest",
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""合成したページから、用紙に流し込む HTML を確かめる。"""
import json
from pathlib import Path

import pytest

import flow
import page_input
from test_issues import block, line, make_page as replace_response
from test_markdown import FIGURE_NAME, add_html, make_figure, make_page


def test_page_continuations_and_running_text(tmp_path: Path) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001", [
        line("header", "OCR の柱", [0, 0, 20, 10]),
        line("body", "The first", [0, 15, 20, 25]),
        line("note", "最初の脚注", [0, 30, 20, 40]),
    ], [
        block("running_head", ("header",), text="書き起こした柱"),
        block("paragraph", ("body",)),
        block("footnote", ("note",)),
    ])
    make_page(book, "0002", [
        line("number", "OCR のページ番号", [0, 0, 20, 10]),
        line("body", "part が続く。", [0, 15, 20, 25]),
    ], [block("page_number", ("number",), text="元の番号 24"), block("paragraph", ("body",))])
    make_page(book, "0003", [
        line("body", "次の段落。", [0, 15, 20, 25]),
    ], [block("paragraph", ("body",))])

    html, summary = flow.build_flow_html(book)
    assert summary["error"] is None
    assert summary["included_pages"] == ["0001", "0002", "0003"]
    for omitted in ("OCR の柱", "書き起こした柱", "OCR のページ番号", "元の番号 24", "<!-- 000"):
        assert omitted not in html
    assert (
        '<p>The first part が続く。</p>\n<aside class="footnote">最初の脚注</aside>\n<p>次の段落。</p>'
        in html
    )


def test_block_elements_and_escaping(tmp_path: Path) -> None:
    book = tmp_path / "sample"
    texts = {
        "heading": "2.1見出し <見出し>", "bullet": "• A&B", "numbered": "2) 番号",
        "caption": '図の "<説明>"', "footnote": "脚注 &copy;", "unplaced": "未配置 <行>",
        "missing": "図の OCR <文字>",
    }
    lines = [line(key, text, [0, 0, 30, 10]) for key, text in texts.items()]
    make_page(book, "0001L", lines, [
        block("heading", ("heading",), heading_level=2),
        block("list_item", ("bullet",)),
        block("list_item", ("numbered",)),
        block("code", text="a < b\n  print('c & d')"),
        block("table", table_rows=[["名 <称>"], [" A&B\r\n次 "]], box=[0, 0, 30, 30]),
        block("figure", box=[0, 0, 30, 30]),
        block("caption", ("caption",)),
        block("figure", ("missing",), box=[0, 0, 30, 30]),
        block("figure", box=[0, 0, 30, 30]),
        block("footnote", ("footnote",)),
    ])
    make_figure(book)
    add_html(book, "0001L", f'<figure data-block="5"><img src="../figures/{FIGURE_NAME}"></figure>')

    html, summary = flow.build_flow_html(book)
    assert summary["figures"] == [FIGURE_NAME]
    assert len(summary["warnings"]) == 2
    assert "<h2>2.1 見出し &lt;見出し&gt;</h2>" in html
    assert "<ul>\n<li>A&amp;B</li>\n</ul>" in html
    assert '<ol>\n<li value="2">番号</li>\n</ol>' in html
    assert "<pre><code>a &lt; b\n  print(&#x27;c &amp; d&#x27;)</code></pre>" in html
    assert "<table><thead><tr><th>名 &lt;称&gt;</th></tr></thead>" in html
    assert "<tbody><tr><td>A&amp;B<br>次</td></tr></tbody></table>" in html
    assert f'<figure><img src="../figures/{FIGURE_NAME}" alt="図の &quot;&lt;説明&gt;&quot;"></figure>' in html
    assert '<p class="caption">図の &quot;&lt;説明&gt;&quot;</p>' in html
    assert "<p>図の OCR &lt;文字&gt;</p>" in html
    assert html.count("<img ") == 1
    assert (
        '<aside class="footnote">脚注 &amp;copy;</aside>\n<p class="unplaced">未配置 &lt;行&gt;</p>'
        in html
    )


@pytest.mark.parametrize(("text", "overlay"), [
    ("図の中の <文字> & 記号", '<span class="ocr-hidden">図の中の &lt;文字&gt; &amp; 記号</span>'),
    ("", ""),
])
def test_figure_image_and_searchable_ocr(tmp_path: Path, text: str, overlay: str) -> None:
    book = tmp_path / "sample"
    lines = [line("figure", text, [0, 0, 20, 10])] if text else []
    line_ids = ("figure",) if text else ()
    make_page(book, "0001L", lines, [block("figure", line_ids, box=[0, 0, 30, 30])])
    make_figure(book)
    add_html(book, "0001L", f'<figure data-block="0"><img src="../figures/{FIGURE_NAME}"></figure>')

    html, summary = flow.build_flow_html(book)
    assert summary["error"] is None and summary["warnings"] == []
    assert f'<figure><img src="../figures/{FIGURE_NAME}" alt="">{overlay}</figure>' in html


def test_fallback_image_and_searchable_ocr(tmp_path: Path) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001L", [line("body", "OCR <文字>", [0, 0, 20, 10])], mode="fallback")
    make_page(book, "0002R", [line("body", "PNG & OCR", [0, 0, 20, 10])], mode="fallback")
    for page in ("0001L", "0002R"):
        digest = page_input.page_sha256(book / "pages" / f"{page}.png")
        meta = page_input.fallback_image_input(digest)
        add_html(book, page, f'<meta name="fallback-image" content="{meta}">')
    make_figure(book).replace(book / "html" / "0001L.fallback.jpg")

    html, summary = flow.build_flow_html(book)
    assert summary["fallback"] == [
        {"page": "0001L", "reason": "画像のページ"},
        {"page": "0002R", "reason": "画像のページ"},
    ]
    assert (
        '<figure class="fallback"><img src="../html/0001L.fallback.jpg" alt="">'
        '<span class="ocr-hidden">OCR &lt;文字&gt;</span></figure>'
    ) in html
    assert (
        '<figure class="fallback"><img src="../pages/0002R.png" alt="">'
        '<span class="ocr-hidden">PNG &amp; OCR</span></figure>'
    ) in html
    assert ".ocr-hidden { position: absolute; inset: 0; color: transparent;" in html


@pytest.mark.parametrize("metadata", ["old-digest", "old-version", "missing"])
def test_fallback_ignores_jpeg_without_current_input(tmp_path: Path, metadata: str) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001L", [], mode="fallback")
    make_figure(book).replace(book / "html" / "0001L.fallback.jpg")
    if metadata != "missing":
        digest = page_input.page_sha256(book / "pages" / "0001L.png")
        meta = (page_input.fallback_image_input("0" * len(digest)) if metadata == "old-digest"
                else f"{page_input.FALLBACK_IMAGE_VERSION - 1}:{digest}")
        add_html(book, "0001L", f'<meta name="fallback-image" content="{meta}">')

    html, summary = flow.build_flow_html(book)
    assert summary["error"] is None and summary["warnings"] == []
    assert '<img src="../pages/0001L.png"' in html
    assert "0001L.fallback.jpg" not in html


@pytest.mark.parametrize(("paper", "size"), [
    ("A4", "210mm 297mm"), ("A5", "148mm 210mm"), ("B5", "182mm 257mm"),
    ("Letter", "215.9mm 279.4mm"),
])
def test_paper_size(tmp_path: Path, paper: str, size: str) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001", [], [])
    html, summary = flow.build_flow_html(book, paper)
    assert f"@page {{ size: {size}; margin: 20mm 18mm; }}" in html
    assert "font: 10.5pt/1.7 serif" in html
    assert summary["paper"] == paper


def test_unknown_paper(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="用紙"):
        flow.build_flow_html(tmp_path, "Legal")


def test_katex_only_for_latex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    book = tmp_path / "sample"
    calls = []
    monkeypatch.setattr(flow.katex_assets, "install_for_book", calls.append)
    lines = [line("ocr", "x < 1", [0, 0, 30, 10])]
    make_page(book, "0001", lines, [block("equation", ("ocr",))])
    html, summary = flow.build_flow_html(book)
    assert summary["paper"] == "A4"
    assert "<p>x &lt; 1</p>" in html
    assert "../katex/" not in html
    assert calls == []

    make_page(book, "0001", lines, [block("equation", ("ocr",), latex='x < "a" & b')])
    html, summary = flow.build_flow_html(book)
    assert calls == [book]
    assert 'data-latex="x &lt; &quot;a&quot; &amp; b"' in html
    assert "../katex/katex.min.css" in html and "../katex/katex.min.js" in html
    assert summary["warnings"] == []


def test_math_fit_script_and_raw_latex_wrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    book = tmp_path / "sample"
    monkeypatch.setattr(flow.katex_assets, "install_for_book", lambda _book: None)
    make_page(book, "0001", [line("ocr", "x", [0, 0, 30, 10])], [block("equation", ("ocr",), latex="x")])
    html, _summary = flow.build_flow_html(book)
    assert "function fitMath()" in html and "el.dataset.scaled" in html and "zoom" in html
    assert html.index("fitMath();") < html.index(".then(ready, ready)")
    assert ".math { white-space: pre-wrap; overflow-wrap: anywhere; }" in html


def test_cli_preserves_output_when_response_changes(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    book = tmp_path / "sample"
    make_page(book, "0001L", [], [])
    args = ["--book", book.name, "--books-dir", str(tmp_path), "--paper", "B5"]
    assert flow.main(args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["output"] == "pdf/book.flow.html"
    path = book / summary["output"]
    original = path.read_bytes()
    assert b"size: 182mm 257mm;" in original

    replace_response(book, "0001L", [], [block("paragraph")], mode=None)
    assert flow.main(args) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["stale"] == ["0001L"]
    assert summary["included_pages"] == []
    assert summary["output"] is None
    assert path.read_bytes() == original
