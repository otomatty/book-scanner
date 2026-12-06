# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""1 冊の Markdown 出力を実データなしで確かめる。"""
import hashlib
import io
import json
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

import cv2
import numpy as np

import ledger
import markdown
import page_input
from test_cli import assert_summary
from test_issues import block, line, make_page as make_issues_page, write_json

FIGURE_NAME = "0001L-fig1-abcdef012345.jpg"
NOTE = (
    "> [!NOTE]\n"
    "> このページは再現できなかったため、OCR の文字をそのまま載せています。"
)


def run_markdown(book: Path, code: int = 0, *args: str) -> dict:
    with redirect_stdout(io.StringIO()) as stdout:
        result = markdown.main([f"--book={book.name}", "--books-dir", str(book.parent), *args])
    output = stdout.getvalue()
    assert result == code, output
    summary = json.loads(output)
    assert_summary(summary, "markdown", book.name, code)
    assert str(book.parent) not in output
    assert summary["skipped"] == []
    return summary


def add_html(book: Path, page: str, markup: str) -> None:
    with (book / "html" / f"{page}.html").open("a", encoding="utf-8") as html:
        html.write(markup)


def make_page(
    book: Path, page: str, lines: list[dict], blocks: list[dict] | None = None,
    *, mode: str | None = "haiku", stale: bool = False, record_response: bool = True,
) -> None:
    make_issues_page(book, page, lines, blocks, mode=mode, stale=stale)
    if record_response and mode == "haiku" and blocks is not None:
        response = book / "html" / f"{page}.haiku.json"
        sha256 = hashlib.sha256(response.read_bytes()).hexdigest()
        add_html(book, page, f'<meta name="haiku-response" content="{sha256}">')


def make_figure(book: Path) -> Path:
    source = book / "figures" / FIGURE_NAME
    source.parent.mkdir(exist_ok=True)
    image = cv2.imencode(".jpg", np.zeros((25, 25, 3), dtype=np.uint8))[1]
    source.write_bytes(image.tobytes())
    return source


def test_book_contents() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        texts = {
            "head": "OCR の柱",
            "num": "OCR のページ番号",
            "heading": "2.1見出し",
            "first": "Latin",
            "second": r"text \`* _[x] <$|~>",
            "marker": "# 行頭\n+ 加算\n- 減算\n= 等号\n12. 数字\n123456789)\n1234567890. 10桁",
            "bullet": "• 箇条",
            "numbered": "2) 番号",
            "paren": "(1) 括弧",
            "code": "OCR コード",
            "code1": "  first",
            "code2": "second",
            "equation": "OCR 数式",
            "math_fallback": "x < 1",
            "table1": "セル A",
            "table2": "セル B",
            "figure": "図内の文字",
            "caption": r"図 [A]\B &copy;",
            "entities": "&lt; &copy;",
            "numbered_paragraph": "1) 項目",
            "decimal_paragraph": "3.14",
            "footnote": "脚注 *",
            "unplaced": "未使用",
        }
        blocks = [
            block("running_head", ("head",), text="Haiku の柱"),
            block("page_number", ("num",), text=" 23 "),
            block("heading", ("heading",), heading_level=2),
            block("paragraph", ("first", "unknown", "second", "second")),
            block("other", ("second", "marker")),
            block("list_item", ("bullet",)),
            block("list_item", ("numbered",)),
            block("list_item", ("paren",)),
            block("code", ("code",), text="  a = ```\r\n  b & c"),
            block("code", ("code1", "code2"), text=" \t"),
            block("equation", ("equation",), latex=r"\frac{1}{2}"),
            block("equation", ("math_fallback",)),
            block("table", table_rows=[[" A|B "], ["上\r\n下", "*値*"]], box=[0, 0, 40, 40]),
            block("table", ("table1", "table2"), table_rows=[[], [" "]], box=[0, 0, 40, 40]),
            block("figure", ("figure",), box=[0, 0, 40, 40]),
            block("caption", ("caption",)),
            block("paragraph", ("numbered_paragraph",)),
            block("paragraph", ("decimal_paragraph",)),
            block("paragraph", ("entities",)),
            block("footnote", ("footnote",)),
        ]
        lines = [line(key, text, [0, 0, 40, 8]) for key, text in texts.items()]
        make_page(book, "0001L", lines, blocks)
        source = make_figure(book)
        add_html(
            book, "0001L",
            f'<figure style="margin-top: 1px" data-block="14" class="ocr-figure">'
            f'<img alt="" src="../figures/{FIGURE_NAME}"></figure>',
        )

        expected = r"""<!-- 0001L p.23 -->

## 2.1 見出し

Latin text \\\`\* \_\[x\] \<\$\|\~\>

\# 行頭
\+ 加算
\- 減算
\= 等号
12\. 数字
123456789\)
1234567890. 10桁

- 箇条
2) 番号
- (1) 括弧

````
  a = ```
  b & c
````

```
  first
second
```

$$
\frac{1}{2}
$$

x \< 1

| A\|B |  |
| --- | --- |
| 上<br>下 | \*値\* |

セル A<br>セル B

![図 \[A\]\\B \&copy;](figures/0001L-fig1-abcdef012345.jpg)

図 \[A\]\\B \&copy;

1\) 項目

3.14

\&lt; \&copy;

> 脚注 \*

<!-- 未配置の OCR 行 -->

未使用
"""
        summary = run_markdown(book)
        assert summary["pages"] == ["0001L"]
        assert summary["fallback"] == summary["warnings"] == summary["failed"] == []
        assert summary["invalid_input"] == []
        assert summary["output"] == "md/book.md"
        assert summary["figures"] == 1
        assert summary["md_bytes"] == len(expected.encode("utf-8"))
        assert (book / summary["output"]).read_bytes() == expected.encode("utf-8")
        assert (book / "md" / "figures" / FIGURE_NAME).read_bytes() == source.read_bytes()


def test_page_continuations() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        make_page(book, "0001", [
            line("body", "The first", [0, 0, 20, 10]),
            line("note", "第一の脚注", [0, 20, 20, 30]),
        ], [block("paragraph", ("body",)), block("footnote", ("note",))])
        make_page(book, "0002L", [
            line("body", "part と次の", [0, 0, 20, 10]),
            line("num", " 24 ", [0, 20, 20, 30]),
        ], [block("page_number", ("num",)), block("paragraph", ("body",))])
        make_page(book, "0002R", [
            line("body", "ページ。", [0, 0, 20, 10]),
            line("note", "次の脚注", [0, 20, 20, 30]),
        ], [
            block("paragraph", ("body",)),
            block("footnote", ("note",)),
            block("page_number", text="25--unsafe"),
        ])
        make_page(book, "0003", [line("a", "終わらない", [0, 0, 20, 10])], [
            block("page_number", text="26>"),
            block("paragraph", ("a",)),
        ])
        make_page(book, "0004", [line("a", "途中のページ", [0, 0, 20, 10])], mode="fallback")
        make_page(book, "0005", [line("a", "最後。", [0, 0, 20, 10])], [block("paragraph", ("a",))])

        summary = run_markdown(book)
        assert summary["fallback"] == [{"page": "0004", "reason": "画像のページ"}]
        assert (book / summary["output"]).read_text(encoding="utf-8") == (
            "<!-- 0001 -->\n\n"
            "The first <!-- 0002L p.24 -->part と次の<!-- 0002R -->ページ。\n\n"
            "> 第一の脚注\n\n"
            "> 次の脚注\n\n"
            "<!-- 0003 -->\n\n終わらない\n\n"
            f"<!-- 0004 -->\n\n{NOTE}\n\n途中のページ\n\n"
            "<!-- 0005 -->\n\n最後。\n"
        )


def test_fallback_and_unreadable_response() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        # 10px の隙間は中央値と同じ。11px の隙間から次の段落になる。
        lines = [
            line("z", "First", [0, 0, 20, 10]),
            line("a", "line", [0, 20, 20, 30]),
            line("b", "*Next", [0, 41, 20, 51]),
        ]
        make_page(book, "0001", lines, mode="fallback")
        make_page(book, "0002", lines, [block("paragraph", ("a",))])
        (book / "html" / "0002.haiku.json").write_text("{}", encoding="utf-8")

        summary = run_markdown(book)
        reason = "保存済み Haiku 応答の本文のハッシュが一致しません"
        assert summary["fallback"] == [
            {"page": "0001", "reason": "画像のページ"}, {"page": "0002", "reason": reason},
        ]
        assert summary["warnings"] == [f"0002: {reason}。OCR の文字を載せました"]
        assert summary["unverified"] == []
        assert (book / summary["output"]).read_text(encoding="utf-8") == "\n\n".join(
            f"<!-- {page} -->\n\n{NOTE}\n\nFirst line\n\n\\*Next" for page in ("0001", "0002")
        ) + "\n"


def test_matching_response_exports_figure() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        make_page(book, "0001L", [], [block("figure", box=[0, 0, 30, 30])])
        source = make_figure(book)
        add_html(book, "0001L", f'<figure data-block="0"><img src="../figures/{FIGURE_NAME}"></figure>')

        summary = run_markdown(book)
        assert summary["stale"] == summary["unverified"] == summary["warnings"] == []
        assert summary["figures"] == 1
        assert (book / summary["output"]).read_text(encoding="utf-8") == (
            f"<!-- 0001L -->\n\n![](figures/{FIGURE_NAME})\n"
        )
        assert (book / "md" / "figures" / FIGURE_NAME).read_bytes() == source.read_bytes()


def test_changed_response_leaves_previous_markdown() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        page = "0001L"
        figure = block("figure", box=[0, 0, 30, 30])
        make_page(book, page, [], [figure])
        add_html(book, page, f'<figure data-block="0"><img src="../figures/{FIGURE_NAME}"></figure>')
        make_figure(book)
        exported = run_markdown(book)
        output = book / exported["output"]
        previous = output.read_bytes()

        # 新しい応答だけが保存され、図と HTML は古いまま残った場合。
        make_issues_page(book, page, [], [block("paragraph"), figure], mode=None)
        summary = run_markdown(book, 1)
        assert summary["stale"] == [page]
        assert summary["unverified"] == summary["fallback"] == []
        assert summary["output"] is None
        assert "rebuild.py --book=sample --pages 0001 --force" in summary["error"]
        assert output.read_bytes() == previous


def test_missing_response_record_exports_with_one_warning() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        for page in ("0001L", "0002L"):
            lines = [line("a", "見出し", [0, 0, 20, 10])]
            make_page(book, page, lines, [block("heading", ("a",), heading_level=1)], record_response=False)

        summary = run_markdown(book)
        assert summary["stale"] == summary["fallback"] == []
        assert summary["unverified"] == ["0001L", "0002L"]
        assert summary["warnings"] == [
            "2 ページの再現 HTML に Haiku の応答の記録がないため、図の対応を確かめていません。"
            "rebuild.py を --force --reuse で実行すると、費用をかけずに記録を付けられます"
        ]
        assert (book / summary["output"]).read_text(encoding="utf-8") == (
            "<!-- 0001L -->\n\n# 見出し\n\n<!-- 0002L -->\n\n# 見出し\n"
        )


def test_bad_inputs_preserve_existing_output() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        make_page(book, "0001L", [], mode=None)
        make_page(book, "0001R", [], stale=True)
        make_page(book, "0002", [])
        make_page(book, "0003", [], mode="fallback")
        make_page(book, "0004", [])
        make_page(book, "0005", [])
        make_page(book, "0006L", [])
        make_page(book, "0007", [])
        make_page(book, "0008", [])
        (book / "html" / "0002.html").write_text("legacy HTML", encoding="utf-8")
        (book / "layout" / "0004.json").write_text("invalid layout", encoding="utf-8")
        image = book / "pages" / "0003.png"
        image.write_bytes(b"not a PNG")
        digest = page_input.page_sha256(image)
        write_json(book / "layout" / "0003.json", {
            "lines": [], "source": {"sha256": digest, "bytes": image.stat().st_size},
        })
        (book / "html" / "0003.html").write_text(
            '<meta name="rebuild" content="fallback">'
            f'<meta name="rebuild-input" content="{page_input.html_input(digest, [])}">',
            encoding="utf-8",
        )
        write_json(book / "layout" / "0005.json", {"lines": [], "source": {"sha256": "old"}})
        write_json(book / "pages" / "pages.json", {
            "0006": {"complete": True, "pages": [{"id": "0006L"}]},
        })
        (book / "pages" / "0006L.png").unlink()
        (book / "layout" / "0007.json").unlink()
        (book / "html" / "0008.html").write_bytes(b"\xff")
        md = book / "md" / "book.md"
        figure = md.parent / "figures" / FIGURE_NAME
        figure.parent.mkdir(parents=True)
        md.write_bytes(b"original markdown\n")
        figure.write_bytes(b"original figure")

        summary = run_markdown(book, 1, "--force")
        assert summary["pages"] == ["0001L", "0001R", "0002", "0003", "0004", "0005", "0006L", "0007", "0008"]
        assert summary["missing"] == ["0001L"]
        assert summary["stale"] == ["0001R", "0008"]
        assert summary["unrecorded"] == ["0002"]
        assert summary["invalid_input"] == ["0003", "0004", "0005", "0006L", "0007"]
        assert [item["page"] for item in summary["failed"]] == summary["pages"]
        assert all(
            item["reason"] == "ページ画像または layout を確認できません"
            for item in summary["failed"] if item["page"] in summary["invalid_input"]
        )
        assert summary["output"] is None and summary["md_bytes"] == summary["figures"] == 0
        assert summary["error"] == (
            "ページの入力を確認できないため Markdown を書き出せません。"
            "uv run skills/book-scan/scripts/correct.py --book=sample --pages 0003,0006 --force "
            "から作り直してください。その後、ocr.py と rebuild.py も実行してください。"
            "ocr.py からやり直し、uv run skills/book-scan/scripts/rebuild.py --book=sample --pages 0004,0005,0007 "
            "--force で作り直してください。"
            "uv run skills/book-scan/scripts/rebuild.py --book=sample --pages 0001,0002,0008 --force "
            "で作り直してください。"
            "元の実行で --no-haiku や --llm を指定していた場合は、rebuild.py に同じ指定を付けてください。"
            "markdown と同じ --books-dir を付けてください。"
        )
        assert md.read_bytes() == b"original markdown\n"
        assert list(figure.parent.iterdir()) == [figure]
        assert figure.read_bytes() == b"original figure"


def test_repair_guidance_for_book_id_starting_with_hyphen() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "-sample"
        make_page(book, "0001L", [], mode=None)

        summary = run_markdown(book, 1)
        assert summary["missing"] == ["0001L"]
        assert "uv run skills/book-scan/scripts/rebuild.py --book=-sample --pages 0001 --force" in summary["error"]


def test_figure_ocr_when_image_is_missing() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        lines = [line("figure", "# 図の文字 &lt;", [0, 0, 30, 8])]
        make_page(book, "0001L", lines, [block("figure", ("figure",), box=[0, 0, 30, 30])])
        add_html(book, "0001L", f'<figure data-block="0"><img src="../figures/{FIGURE_NAME}"></figure>')

        summary = run_markdown(book)
        assert summary["figures"] == 0
        assert summary["warnings"] == ["0001L: 図の画像がないため、図の中の OCR の文字を載せました"]
        assert (book / summary["output"]).read_text(encoding="utf-8") == "<!-- 0001L -->\n\n\\# 図の文字 \\&lt;\n"


def test_figure_cleanup_and_missing_image() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        figure_block = block("figure", box=[0, 0, 30, 30])
        make_page(book, "0001L", [], [figure_block])
        source = make_figure(book)
        figure_dir = book / "md" / "figures"
        figure_dir.mkdir(parents=True)
        old = figure_dir / "1234-fig2.png"
        old.touch()
        hand_added = figure_dir / "note.png"
        hand_added.touch()
        add_html(book, "0001L", f'<figure data-block="0"><img src="../figures/{FIGURE_NAME}"></figure>')

        first = run_markdown(book)
        assert first["figures"] == 1
        copied = figure_dir / FIGURE_NAME
        assert set(figure_dir.iterdir()) == {copied, hand_added}
        assert (book / first["output"]).read_text(encoding="utf-8") == (
            f"<!-- 0001L -->\n\n![](figures/{FIGURE_NAME})\n"
        )
        modified = copied.stat().st_mtime_ns
        run_markdown(book)
        assert copied.stat().st_mtime_ns == modified

        for markup, remove_source in (
            (f'<figure data-block="0"><img src="../figures/subdir/{FIGURE_NAME}"></figure>', False),
            (f'<figure data-block="1"><img src="../figures/{FIGURE_NAME}"></figure>', False),
            (f'<img src="../figures/{FIGURE_NAME}"><figure data-block="0"></figure>', False),
            (f'<figure data-block="0"><img src="../figures/{FIGURE_NAME}"></figure>', True),
        ):
            make_page(book, "0001L", [], [figure_block])
            add_html(book, "0001L", markup)
            if remove_source:
                source.unlink()
            summary = run_markdown(book)
            assert summary["figures"] == 0
            assert summary["warnings"] == ["0001L: 図の画像がないため Markdown に入れませんでした"]
            assert (book / summary["output"]).read_text(encoding="utf-8") == "<!-- 0001L -->\n"
            assert list(figure_dir.iterdir()) == [hand_added]


def test_ordered_pages_and_empty_book() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        summary = run_markdown(book, 1)
        assert summary["pages"] == [] and summary["output"] is None
        assert not (book / "md").exists()

        pages = book / "pages"
        pages.mkdir(parents=True)
        for page in ("0002R", "0001", "0010L", "0001L", "0001R", "0002", "cover", "0010l"):
            (pages / f"{page}.png").touch()
        (pages / "0002L.png").mkdir()
        (pages / "0004.jpg").touch()
        assert markdown.ordered_pages(book) == ["0001", "0001L", "0001R", "0002", "0002R", "0010L"]


def test_markdown_uses_ledger_book_order() -> None:
    with tempfile.TemporaryDirectory() as directory:
        book = Path(directory) / "sample"
        page_numbers = {"0001L": "20", "0002L": "22", "0003L": "21"}
        for page in page_numbers:
            make_page(book, page, [], mode="fallback")
        ledger.record_readings(book, [
            (page[:4], page[4:], "capture", ledger.make_reading("ok", text=number, confidence=0.9))
            for page, number in page_numbers.items()
        ])

        summary = run_markdown(book)
        assert summary["pages"] == ["0001L", "0003L", "0002L"]
        output = (book / summary["output"]).read_text(encoding="utf-8")
        assert output == "\n\n".join(f"<!-- {page} -->\n\n{NOTE}" for page in summary["pages"]) + "\n"

        (book / ledger.LEDGER_FILE).write_text("{", encoding="utf-8")
        assert run_markdown(book)["pages"] == list(page_numbers)


if __name__ == "__main__":
    test_book_contents()
    test_page_continuations()
    test_fallback_and_unreadable_response()
    test_matching_response_exports_figure()
    test_changed_response_leaves_previous_markdown()
    test_missing_response_record_exports_with_one_warning()
    test_bad_inputs_preserve_existing_output()
    test_repair_guidance_for_book_id_starting_with_hyphen()
    test_figure_ocr_when_image_is_missing()
    test_figure_cleanup_and_missing_image()
    test_ordered_pages_and_empty_book()
    test_markdown_uses_ledger_book_order()
    print("OK")
