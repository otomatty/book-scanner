# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "anthropic",
#   "opencv-python",
#   "numpy",
# ]
# ///
import hashlib
import io
import json
import math
import sys
import tempfile
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli  # noqa: E402
import llm  # noqa: E402
import refine  # noqa: E402
from test_cli import assert_summary


def block(index: int, **values) -> dict:
    return {"index": index, **dict.fromkeys(refine.LIMITS), **values}


def test_validate_response() -> None:
    data = {"done": False, "blocks": [
        block(0, font_size=4, line_height=2),
        block(1, font_size=0.1, margin_top=9, margin_left=30, line_height=0.75),
        block(0, margin_top=-2, margin_left=3, line_height=5),
        block(2, margin_top=1),
        block(2),
        block(99, font_size=1.5),
    ]}
    assert refine.validate_response(data, {0, 1, 2}) == (False, {
        0: {"font_size": 2.5, "margin_top": 0.0, "margin_left": 3.0, "line_height": 2.5},
        1: {"font_size": 0.5, "margin_top": 6.0, "margin_left": 20.0, "line_height": 1.0},
        2: {"margin_top": 1.0},
    })
    assert refine.validate_response({"done": True, "blocks": []}, set()) == (True, {})
    assert refine.validate_response(
        {"done": False, "blocks": [block(0, font_size=4, line_height=-1)]}, {0},
    ) == (False, {0: {"font_size": 2.5}})
    for invalid in (
        {"done": 1, "blocks": []},
        {"done": True, "blocks": {}},
        {"done": True, "blocks": [], "extra": False},
        {"done": False, "blocks": [{"index": 0}]},
        {"done": False, "blocks": [block(True)]},
        {"done": False, "blocks": [block(0, margin_top=True)]},
        {"done": False, "blocks": [block(0, margin_left="1")]},
        {"done": False, "blocks": [block(0, line_height=float("nan"))]},
    ):
        try:
            refine.validate_response(invalid, {0})
        except ValueError:
            continue
        assert False, invalid


def test_zero_margins_are_explicit_and_null_is_omitted() -> None:
    for name in refine.LIMITS:
        assert refine.BLOCK_PROPERTIES[name] == {"type": ["number", "null"]}
    done, updates = refine.validate_response({"done": False, "blocks": [
        block(0, font_size=0, margin_top=0, margin_left=0, line_height=-1),
        block(1, margin_left=0),
    ]}, {0, 1})
    assert not done
    assert updates == {0: {"margin_top": 0, "margin_left": 0}, 1: {"margin_left": 0}}
    previous = {0: {"margin_top": 2, "margin_left": 3}}
    assert refine.render_css(refine.merge_changes(previous, updates)) == (
        '.page [data-block="0"] { margin-top: 0em !important; margin-left: 0em !important; }\n'
        '.page [data-block="1"] { margin-left: 0em !important; }'
    )


def test_merge_css() -> None:
    previous = {1: {"font_size": 1.2, "margin_top": 2}}
    updates = {1: {"font_size": 0.8, "line_height": 1.1}, 2: {"margin_left": 5}}
    assert refine.render_css(refine.merge_changes(previous, updates)) == (
        '.page [data-block="1"] { font-size: 0.8em !important; margin-top: 2em !important;'
        ' line-height: 1.1 !important; }\n'
        '.page [data-block="2"] { margin-left: 5em !important; }'
    )
    assert previous == {1: {"font_size": 1.2, "margin_top": 2}}
    assert refine.render_css({}) == ""


LEGACY_HTML = (
    '<html><head>\n<meta name="rebuild" content="haiku">\n'
    '<meta name="rebuild-input" content="fixture">\n<style>p { margin: 0; }</style>\n'
    '</head>\n<body><div class="page"></div></body></html>\n'
)
RESPONSE_SHA256 = "ab" * 32
BASE = LEGACY_HTML.replace(
    "<style>", f'<meta name="haiku-response" content="{RESPONSE_SHA256}">\n<style>',
).replace(
    '<div class="page"></div>',
    '<div class="page"><p data-block="0" data-orig="0.1000 0.7000">Fixture</p></div>',
)


def test_style_round_trip() -> None:
    for base in (BASE, BASE.replace("\n", "\r\n")):
        css = refine.render_css({0: {"margin_top": 1}})
        html = refine.insert_refine(base, css)
        assert f"<style data-refine>\n{css}\n</style>\n</head>" in html
        assert '<meta name="rebuild-input" content="fixture">' in html
        assert refine.strip_refine(html) == base
        assert refine.insert_refine(html, css) == html
        replacement = refine.insert_refine(html, refine.render_css({1: {"line_height": 1.5}}))
        assert replacement.count("<style data-refine>") == 1
        assert css not in replacement
        assert refine.insert_refine(replacement, "") == base


def test_measure_metrics() -> None:
    measured = {"fit_scale": 0.96, "overflow": True, "blocks": [
        {"orig": [0.1, 0.7], "rendered": [0.12, 0.55], "orig_x": 0.1, "rendered_x": 0.3, "exclude_bottom": False},
        {"orig": [0.4, 0.6], "rendered": [0.5, 0.75], "orig_x": 0.3, "rendered_x": 0.2, "exclude_bottom": False},
        {"orig": [0.8, 0.84], "rendered": [0.85, 0.87], "exclude_bottom": True},
        {"orig": [0.95, 0.99], "rendered": [0.9, 0.91], "exclude_bottom": True},
        {"orig": None, "rendered": [0.9, 1.1], "exclude_bottom": False},
    ]}
    metrics = refine.measure_metrics(measured)
    assert math.isclose(metrics["bottom_delta"], 0.4)
    assert math.isclose(metrics["position_delta"], 0.05)
    assert math.isclose(metrics["x_delta"], 0.15)
    assert metrics["fit_scale"] == 0.96 and metrics["overflow"]
    assert refine.measure_metrics({**measured, "blocks": []}) == {
        "bottom_delta": 0, "position_delta": 0, "x_delta": 0, "fit_scale": 0.96, "overflow": True,
    }
    running = measured["blocks"][2]
    assert refine.measure_metrics({**measured, "blocks": [running]})["bottom_delta"] == 0


def test_missing_body_bounds_fails_even_with_running_bounds() -> None:
    measured = {"fit_scale": 1.0, "overflow": False, "blocks": [
        {"orig": [0.1, 0.15], "rendered": [0.1, 0.15], "exclude_bottom": True},
        {"orig": None, "rendered": [0.2, 0.9], "exclude_bottom": False},
    ]}
    args = refine.parse_args(["--book", "fixture"])
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        path = book / "0001L.html"
        path.write_bytes(BASE.encode("utf-8"))
        with patch.object(refine, "open_and_measure", return_value=measured):
            client = MagicMock()
            status, result = refine.refine_page(path, book, args, object, client, [])
        assert status == "failed" and result["reason"] == refine.MISSING_BOUNDS
        assert not path.with_suffix(".refine.json").exists()
        client.assert_not_called()


def test_one_horizontal_improvement_lowers_score() -> None:
    aligned = {
        "orig": [0.1, 0.7], "rendered": [0.1, 0.7],
        "orig_x": 0.1, "rendered_x": 0.1, "exclude_bottom": False,
    }
    measured = {"fit_scale": 1.0, "overflow": False, "blocks": [
        aligned, aligned, {**aligned, "rendered_x": 0.5},
    ]}
    before = refine.measure_metrics(measured)
    measured["blocks"][2] = {**aligned, "rendered_x": 0.2}
    after = refine.measure_metrics(measured)
    assert math.isclose(before["x_delta"], 0.4 / 3)
    assert math.isclose(after["x_delta"], 0.1 / 3)
    assert refine.score(after) < refine.score(before)


def test_passes_and_score() -> None:
    metrics = {"bottom_delta": -0.03, "position_delta": 0.15, "x_delta": 0.02, "fit_scale": 0.999, "overflow": False}
    assert refine.passes(metrics)
    assert refine.passes({**metrics, "bottom_delta": 0.03, "fit_scale": 1})
    assert not refine.passes({**metrics, "bottom_delta": 0.031})
    assert not refine.passes({**metrics, "fit_scale": 0.998})
    assert not refine.passes({**metrics, "overflow": True})
    assert math.isclose(refine.score(metrics), 0.201)
    assert math.isclose(refine.score({**metrics, "fit_scale": 0.9, "overflow": True}), 1.30)


def test_measure_only_and_reuse() -> None:
    measured = {"fit_scale": 0.96, "overflow": False, "blocks": [
        {"orig": [0.1, 0.7], "rendered": [0.1, 0.6], "exclude_bottom": False},
    ]}
    measure_args = refine.parse_args(["--book", "fixture", "--max-rounds", "0"])
    refine_args = refine.parse_args(["--book", "fixture"])
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        html_dir = book / "html"
        html_dir.mkdir()
        path = html_dir / "0001L.html"
        original_css = refine.render_css({0: {"font_size": 1.5}})
        original = refine.insert_refine(BASE, original_css).encode("utf-8")
        path.write_bytes(original)
        sidecar = path.with_suffix(".refine.json")
        saved_css = refine.render_css({0: {"margin_top": 1}})
        saved = {
            "base_sha256": hashlib.sha256(BASE.encode("utf-8")).hexdigest(),
            "css": saved_css, "rounds": [], "status": "improved",
            "before": refine.measure_metrics(measured),
            "after": refine.measure_metrics({**measured, "fit_scale": 1.0}),
        }

        def unexpected():
            assert False, "unexpected client"

        with (
            patch.object(refine, "open_and_measure", return_value=measured) as measure,
            patch.object(refine.rebuild, "_write_text", wraps=refine.rebuild._write_text) as write,
        ):
            page = object()
            status, result = refine.refine_page(path, book, measure_args, lambda: page, unexpected, [])
            assert status == "unchanged" and result["before"] == result["after"]
            measure.assert_called_once_with(page, html_dir, BASE)
            assert result["css"] == "" and result["rounds"] == []
            assert not sidecar.exists()
            assert path.read_bytes() == original

            saved_bytes = json.dumps(saved).encode("utf-8")
            sidecar.write_bytes(saved_bytes)
            status, cached_result = refine.refine_page(path, book, measure_args, lambda: page, unexpected, [])
            assert status == "unchanged" and cached_result == result
            measure.assert_called_with(page, html_dir, BASE)
            assert measure.call_count == 2
            assert sidecar.read_bytes() == saved_bytes
            assert path.read_bytes() == original
            write.assert_not_called()

            status, _ = refine.refine_page(path, book, refine_args, unexpected, unexpected, [])
            assert status == "reused" and measure.call_count == 2
            assert path.read_bytes().decode("utf-8") == refine.insert_refine(BASE, saved_css)
            assert not (book / "usage.jsonl").exists()


def test_read_saved_requires_reusable_status_and_metrics() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "0001L.refine.json"
        metrics = {"bottom_delta": 0.0, "position_delta": 0.0, "fit_scale": 1.0, "overflow": False}
        saved = {"base_sha256": "fixture", "css": "", "before": metrics, "after": metrics}
        for status in ("ok", "improved", "unchanged"):
            entry = {**saved, "status": status}
            path.write_text(json.dumps(entry), encoding="utf-8")
            assert refine.read_saved(path, "fixture") == entry
        for entry in (saved, {**saved, "status": "failed"}, {**saved, "status": "unknown"}):
            path.write_text(json.dumps(entry), encoding="utf-8")
            assert refine.read_saved(path, "fixture") is None
        for key in ("before", "after"):
            entry = {**saved, "status": "ok"}
            del entry[key]
            path.write_text(json.dumps(entry), encoding="utf-8")
            assert refine.read_saved(path, "fixture") is None


def test_passing_page_keeps_metrics_on_reuse() -> None:
    measured = {"fit_scale": 1.0, "overflow": False, "blocks": [
        {"orig": [0.1, 0.7], "rendered": [0.1, 0.71], "exclude_bottom": False},
    ]}
    metrics = refine.measure_metrics(measured)
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "fixture"
        path = book / "html" / "0001L.html"
        path.parent.mkdir(parents=True)
        path.write_bytes(BASE.encode("utf-8"))
        sidecar = path.with_suffix(".refine.json")
        args = refine.parse_args(["--books-dir", tmp, "--book", "fixture"])
        playwright_api = SimpleNamespace(Error=RuntimeError, sync_playwright=MagicMock())

        with (
            patch.dict(sys.modules, {"playwright.sync_api": playwright_api}),
            patch.object(refine, "open_and_measure", return_value=measured) as measure,
            patch.object(cli, "load_dotenv") as load_dotenv,
        ):
            with redirect_stdout(io.StringIO()) as output:
                assert refine.run(args) == 0
            first = json.loads(output.getvalue())
            assert first["passed"] == ["0001L"] and first["reused"] == []
            saved = json.loads(sidecar.read_text(encoding="utf-8"))
            assert saved["before"] == saved["after"] == metrics

            with redirect_stdout(io.StringIO()) as output:
                assert refine.run(args) == 0
            second = json.loads(output.getvalue())
            assert second["passed"] == [] and second["reused"] == ["0001L"]
            expected = {
                "median_abs_bottom_delta": abs(metrics["bottom_delta"]),
                "within_3_percent": 1, "scaled": 0, "overflow": 0,
            }
            assert second["metrics"] == first["metrics"] == {"before": expected, "after": expected}
            measure.assert_called_once()

            del saved["before"]
            sidecar.write_text(json.dumps(saved), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as output:
                assert refine.run(args) == 0
            remeasured = json.loads(output.getvalue())
            assert remeasured["passed"] == ["0001L"] and remeasured["reused"] == []
            assert remeasured["metrics"] == first["metrics"]
            repaired = json.loads(sidecar.read_text(encoding="utf-8"))
            assert repaired["before"] == repaired["after"] == metrics
            assert measure.call_count == 2
            load_dotenv.assert_not_called()


def test_missing_bounds_fails_without_writing_or_reusing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp) / "fixture"
        html_dir = book / "html"
        html_dir.mkdir(parents=True)
        missing_orig = BASE.replace(' data-orig="0.1000 0.7000"', "")
        paths = [html_dir / "0001L.html", html_dir / "0002L.html"]
        originals = [LEGACY_HTML.encode("utf-8"), missing_orig.encode("utf-8")]
        for path, original in zip(paths, originals, strict=True):
            path.write_bytes(original)
        cached = paths[0].with_suffix(".refine.json")
        metrics = {"bottom_delta": 0.0, "position_delta": 0.0, "fit_scale": 1.0, "overflow": False}
        saved_bytes = json.dumps({
            "base_sha256": hashlib.sha256(originals[0]).hexdigest(),
            "status": "ok", "css": "", "rounds": [],
            "before": metrics, "after": metrics,
        }).encode("utf-8")
        cached.write_bytes(saved_bytes)
        expected = {
            "median_abs_bottom_delta": None, "within_3_percent": 0, "scaled": 0, "overflow": 0,
        }
        with (
            patch.object(refine, "open_and_measure") as measure,
            patch.object(cli, "load_dotenv") as load_dotenv,
            patch.object(refine.rebuild, "_write_text") as write,
        ):
            for max_rounds in ("0", "2"):
                args = refine.parse_args(["--books-dir", tmp, "--book", "fixture", "--max-rounds", max_rounds])
                with redirect_stdout(io.StringIO()) as output:
                    exit_code = refine.run(args)
                summary = json.loads(output.getvalue())
                assert_summary(summary, "refine", "fixture", 1)
                assert exit_code == 1 and summary["passed"] == summary["reused"] == []
                assert summary["failed"] == [
                    {"page": path.stem, "reason": "測るための属性がありません。rebuild.py --force で作り直してください"}
                    for path in paths
                ]
                assert summary["metrics"] == {"before": expected, "after": expected}
            measure.assert_not_called()
            load_dotenv.assert_not_called()
            write.assert_not_called()
        assert [path.read_bytes() for path in paths] == originals
        assert cached.read_bytes() == saved_bytes
        assert not paths[1].with_suffix(".refine.json").exists()


def test_unavailable_cli_preserves_files_and_warns_once() -> None:
    passing = {"fit_scale": 1.0, "overflow": False, "blocks": [
        {"orig": [0.1, 0.7], "rendered": [0.1, 0.7], "exclude_bottom": False},
    ]}
    needs_refine = {**passing, "fit_scale": 0.96}
    css = refine.render_css({0: {"margin_top": 1}})
    with tempfile.TemporaryDirectory() as tmp:
        html_dir = Path(tmp) / "fixture" / "html"
        html_dir.mkdir(parents=True)
        paths = [html_dir / f"000{number}L.html" for number in (1, 2, 3)]
        originals = [html.encode("utf-8") for html in (BASE, refine.insert_refine(BASE, css), BASE)]
        for path, original in zip(paths, originals, strict=True):
            path.write_bytes(original)
        fresh, published, passed = [path.with_suffix(".refine.json") for path in paths]
        saved = json.dumps({
            "base_sha256": hashlib.sha256(originals[0]).hexdigest(),
            "status": "failed", "css": css, "changes": {"0": {"margin_top": 1}},
        }).encode("utf-8")
        published.write_bytes(saved)
        pages_dir = html_dir.parent / "pages"
        pages_dir.mkdir()
        (pages_dir / "0001L.png").write_bytes(b"png")
        playwright_api = SimpleNamespace(Error=RuntimeError, sync_playwright=MagicMock())
        client_page = playwright_api.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value.new_page
        client_page.return_value.locator.return_value.screenshot.return_value = b"png"
        with (
            patch.object(refine.cv2, "imdecode", return_value=object()),
            patch.object(refine.rebuild, "prepare_image", return_value=(b"\xff\xd8\xffimage", 1, 1, 1)),
            patch.dict(sys.modules, {"playwright.sync_api": playwright_api}),
            patch.object(cli, "load_dotenv"),
            patch.object(llm, "call_json", side_effect=llm.LlmUnavailable(llm.CLAUDE_LOGIN)) as request,
            patch.object(refine, "open_and_measure", side_effect=[needs_refine] * 3 + [passing]),
            redirect_stdout(io.StringIO()) as output,
        ):
            assert refine.main(["--books-dir", tmp, "--book", "fixture", "--llm", "claude-cli"]) == 0
            request.assert_called_once()
        summary = json.loads(output.getvalue())
        assert_summary(summary, "refine", "fixture", 0)
        assert summary["unrefined"] == ["0001L", "0002L"] and summary["failed"] == []
        assert summary["passed"] == ["0003L"]
        assert summary["warnings"] == [
            "Haiku を呼べないため 2 ページの見た目を補正しませんでした"
            "（.env に ANTHROPIC_API_KEY を書くか、claude か codex にログインすると補正します）",
            llm.CLAUDE_LOGIN,
        ]
        assert [path.read_bytes() for path in paths] == originals
        assert not fresh.exists()
        assert published.read_bytes() == saved
        assert json.loads(passed.read_text(encoding="utf-8"))["status"] == "ok"


def test_failure_before_acceptance_preserves_published_files() -> None:
    measured = {"fit_scale": 0.96, "overflow": False, "blocks": [
        {"orig": [0.1, 0.7], "rendered": [0.1, 0.6], "exclude_bottom": False},
    ]}
    args = refine.parse_args(["--book", "fixture", "--force", "--llm", "api"])
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        path = book / "0001L.html"
        css = refine.render_css({0: {"margin_top": 1}})
        published_html = refine.insert_refine(BASE, css).encode("utf-8")
        path.write_bytes(published_html)
        sidecar = path.with_suffix(".refine.json")
        published_json = json.dumps({
            "base_sha256": hashlib.sha256(BASE.encode("utf-8")).hexdigest(),
            "status": "improved", "css": css, "rounds": [],
            "changes": {"0": {"margin_top": 1}},
        }).encode("utf-8")
        sidecar.write_bytes(published_json)
        with (
            patch.object(refine, "open_and_measure", return_value=measured),
            patch.object(refine.rebuild, "_write_text", wraps=refine.rebuild._write_text) as write,
        ):
            def unavailable_client():
                raise RuntimeError("Haiku への接続に失敗しました")

            status, result = refine.refine_page(path, book, args, object, unavailable_client, [])
            assert status == "failed" and result["reason"] == "Haiku への接続に失敗しました"
            assert result["before"] == result["after"] == refine.measure_metrics(measured)
            assert result["rounds"] == []
            write.assert_not_called()
        assert path.read_bytes() == published_html
        assert sidecar.read_bytes() == published_json


def test_refine_frames_the_source_before_resizing() -> None:
    args = refine.parse_args(["--book", "fixture", "--max-rounds", "1"])
    page = SimpleNamespace(locator=lambda selector: SimpleNamespace(screenshot=lambda: b"png"))
    measured = {"fit_scale": 1, "overflow": False, "blocks": [
        {"index": 0, "orig": [0.1, 0.8], "rendered": [0.1, 0.6], "exclude_bottom": False},
    ]}
    source = np.full((800, 700, 3), 100, dtype=np.uint8)
    source[:720, :500] = 50
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        (book / "pages").mkdir()
        (book / "pages" / "0001L.png").write_bytes(b"png")
        path = book / "0001L.html"
        for suffix, html in (
            ("legacy", BASE),
            ("fixed", BASE.replace("</head>", '<meta name="content-box" content="100 0 510 580"></head>')),
        ):
            path.write_text(html, encoding="utf-8")
            with (
                patch.object(refine, "open_and_measure", return_value=measured),
                patch.object(refine.cv2, "imdecode", return_value=source),
                patch.object(refine.rebuild, "prepare_image", return_value=(b"jpeg", 1, 1, 1)) as prepare,
                patch.object(refine, "request_haiku", return_value=(True, {})),
            ):
                status, _ = refine.refine_page(
                    path, book, args, lambda: page, lambda: object(), [], run_id=suffix,
                )
            assert status == "unchanged"
            framed = prepare.call_args_list[0].args[0]
            if suffix == "legacy":
                assert framed is source
            else:
                assert framed.shape == (860, 762, 3)
                assert np.all(framed[:140] == 255)
                assert np.all(framed[:, :76] == 255)
                np.testing.assert_array_equal(framed[140:, 76:], source[:720, :686])


def test_round_failure_preserves_accepted_css() -> None:
    args = refine.parse_args(["--book", "fixture", "--force", "--llm", "api"])
    page = SimpleNamespace(locator=lambda selector: SimpleNamespace(screenshot=lambda: b"png"))
    initial = {"fit_scale": 1, "overflow": False, "blocks": [
        {"index": 0, "orig": [0.1, 0.8], "rendered": [0.1, 0.6], "exclude_bottom": False},
    ]}
    improved = {**initial, "blocks": [{**initial["blocks"][0], "rendered": [0.1, 0.7]}]}
    replies = [
        SimpleNamespace(
            content=[{"type": "text", "text": json.dumps({"done": False, "blocks": [block(0, margin_top=1)]})}],
            usage={"input_tokens": 100, "output_tokens": 50}, stop_reason="end_turn",
        ),
        SimpleNamespace(content=[], usage={"input_tokens": 120, "output_tokens": 20}, stop_reason="max_tokens"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        book = Path(tmp)
        (book / "pages").mkdir()
        (book / "pages" / "0001L.png").write_bytes(b"png")
        (book / "html").mkdir()
        path = book / "html" / "0001L.html"
        path.write_bytes(BASE.encode("utf-8"))
        with (
            patch.object(refine, "open_and_measure", side_effect=[initial, improved]),
            patch.object(refine.cv2, "imdecode", return_value=object()),
            patch.object(refine.rebuild, "prepare_image", side_effect=[
                (b"\xff\xd8\xfforiginal", 1, 1, 1), (b"\xff\xd8\xffround1", 1, 1, 1), (b"\xff\xd8\xffround2", 1, 1, 1),
            ]),
        ):
            client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: replies.pop(0)))
            status, result = refine.refine_page(
                path, book, args, lambda: page, lambda: partial(llm.call_json, api_client=client), [], run_id="20261203-101500",
            )
        assert status == "failed" and result["reason"] == "max_tokens"
        assert result["before"] == refine.measure_metrics(initial)
        assert result["after"] == refine.measure_metrics(improved)
        accepted_css = refine.render_css({0: {"margin_top": 1}})
        assert result["css"] == accepted_css
        assert path.read_bytes().decode("utf-8") == refine.insert_refine(BASE, accepted_css)
        assert refine.rebuild._read_rebuild_meta(path).haiku_response == RESPONSE_SHA256
        sidecar = path.with_suffix(".refine.json")
        assert json.loads(sidecar.read_text(encoding="utf-8")) == result
        first, second = result["rounds"]
        assert first["image"] == "refine/0001L-20261203-101500-r1.jpg"
        assert second["image"] == "refine/0001L-20261203-101500-r2.jpg"
        assert first["accepted"] and first["score_after"] < first["score_before"]
        assert not second["accepted"] and second["score_after"] is None
        assert (book / second["image"]).read_bytes() == b"\xff\xd8\xffround2"
        usage = [json.loads(line) for line in (book / "usage.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [entry["stage"] for entry in usage] == ["refine", "refine"]
        assert [entry["input_tokens"] for entry in usage] == [100, 120]
        assert usage[1]["stop_reason"] == "max_tokens"

        retry_args = refine.parse_args(["--book", "fixture", "--llm", "api"])
        reply = SimpleNamespace(
            content=[{"type": "text", "text": '{"done": true, "blocks": []}'}],
            usage={"input_tokens": 80, "output_tokens": 10}, stop_reason="end_turn",
        )
        with (
            patch.object(refine, "open_and_measure", side_effect=[initial, improved]) as measure,
            patch.object(refine.cv2, "imdecode", return_value=object()),
            patch.object(refine.rebuild, "prepare_image", side_effect=[
                (b"\xff\xd8\xfforiginal", 1, 1, 1), (b"\xff\xd8\xffretry", 1, 1, 1),
            ]),
            patch.object(client.messages, "create", return_value=reply) as request,
        ):
            status, retried = refine.refine_page(
                path, book, retry_args, lambda: page, lambda: partial(llm.call_json, api_client=client), [], run_id="20261203-101501",
            )
            request.assert_called_once()
            assert [call.args[2] for call in measure.call_args_list] == [
                BASE, refine.insert_refine(BASE, accepted_css),
            ]
            content = request.call_args.kwargs["messages"][0]["content"]
            assert json.loads(content[-1]["text"])["bottom_delta"] == refine.measure_metrics(improved)["bottom_delta"]
        assert status == "improved" and len(retried["rounds"]) == 1
        assert retried["css"] == accepted_css and retried["changes"] == {"0": {"margin_top": 1}}
        assert (book / first["image"]).read_bytes() == b"\xff\xd8\xffround1"
        assert (book / retried["rounds"][0]["image"]).read_bytes() == b"\xff\xd8\xffretry"


def test_retry_scores_horizontal_changes_against_published_css() -> None:
    page = SimpleNamespace(locator=lambda selector: SimpleNamespace(screenshot=lambda: b"png"))
    original_block = {
        "index": 0, "orig": [0.1, 0.8], "rendered": [0.1, 0.7],
        "orig_x": 0.1, "rendered_x": 0.5, "exclude_bottom": False,
    }
    original = {"fit_scale": 1.0, "overflow": False, "blocks": [original_block]}
    published = {**original, "blocks": [{**original_block, "rendered_x": 0.2}]}
    published_changes = {"0": {"font_size": 1.2, "margin_left": 1}}
    published_css = refine.render_css({0: published_changes["0"]})
    published_html = refine.insert_refine(BASE, published_css)
    for trial_x, accepted, flags, run_id in (
        (0.3, False, [], "20261203-102000"),
        (0.1, True, ["--force"], "20261203-102001"),
    ):
        args = refine.parse_args(["--book", "fixture", "--max-rounds", "1", "--llm", "api", *flags])
        trial = {**original, "blocks": [{**original_block, "rendered_x": trial_x}]}
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            (book / "pages").mkdir()
            (book / "pages" / "0001L.png").write_bytes(b"png")
            path = book / "0001L.html"
            path.write_bytes(published_html.encode("utf-8"))
            sidecar = path.with_suffix(".refine.json")
            saved = {
                "base_sha256": hashlib.sha256(BASE.encode("utf-8")).hexdigest(),
                "status": "improved", "css": published_css, "changes": published_changes,
            }
            if flags:
                saved.update(before=refine.measure_metrics(original), after=refine.measure_metrics(published))
            sidecar.write_text(json.dumps(saved), encoding="utf-8")
            saved_bytes = sidecar.read_bytes()
            reply = SimpleNamespace(
                content=[{"type": "text", "text": json.dumps({
                    "done": False, "blocks": [block(0, margin_left=2)],
                })}],
                usage={}, stop_reason="end_turn",
            )
            create = MagicMock(return_value=reply)
            client = SimpleNamespace(messages=SimpleNamespace(create=create))
            with (
                patch.object(refine, "open_and_measure", side_effect=[original, published, trial]) as measure,
                patch.object(refine.cv2, "imdecode", return_value=object()),
                patch.object(refine.rebuild, "prepare_image", return_value=(b"\xff\xd8\xffjpeg", 1, 1, 1)),
            ):
                status, result = refine.refine_page(
                    path, book, args, lambda: page, lambda: partial(llm.call_json, api_client=client), [], run_id=run_id,
                )
            candidate = {"font_size": 1.2, "margin_left": 2}
            assert [call.args[2] for call in measure.call_args_list] == [
                BASE, published_html, refine.insert_refine(BASE, refine.render_css({0: candidate})),
            ]
            payload = create.call_args.kwargs
            sent = json.loads(payload["messages"][0]["content"][-1]["text"])
            assert sent["blocks"][0]["orig_x"] == 0.1 and sent["blocks"][0]["rendered_x"] == 0.2
            assert "左端の位置で、それぞれの画像の幅（余白を含む）に対する割合" in payload["system"]
            assert status == "improved" and result["rounds"][0]["accepted"] == accepted
            assert result["before"] == refine.measure_metrics(original)
            assert result["after"] == refine.measure_metrics(trial if accepted else published)
            assert result["changes"] == ({"0": candidate} if accepted else published_changes)
            if accepted:
                assert json.loads(sidecar.read_text(encoding="utf-8")) == result
            else:
                assert sidecar.read_bytes() == saved_bytes
            assert path.read_bytes().decode("utf-8") == refine.insert_refine(BASE, result["css"])


def test_retry_uses_published_css_without_complete_changes() -> None:
    page = SimpleNamespace(locator=lambda selector: SimpleNamespace(screenshot=lambda: b"png"))
    original_block = {
        "index": 0, "orig": [0.1, 0.8], "rendered": [0.1, 0.6], "exclude_bottom": False,
    }
    original = {"fit_scale": 1.0, "overflow": False, "blocks": [original_block]}
    published = {**original, "blocks": [{**original_block, "rendered": [0.1, 0.7]}]}
    trial = {**original, "blocks": [{**original_block, "rendered": [0.1, 0.8]}]}
    published_css = refine.render_css({0: {"font_size": 1.2, "margin_top": 1}})
    published_html = refine.insert_refine(BASE, published_css)
    combined_css = published_css + "\n" + refine.render_css({0: {"margin_top": 2}})
    args = refine.parse_args(["--book", "fixture", "--max-rounds", "1", "--llm", "api"])

    for done, saved_changes in (
        (True, {}),
        (False, {}),
        (False, {"changes": {"0": {"margin_top": 1}}}),
        (False, {"changes": {"0": {"font_size": 1.2, "margin_top": 1}}, "changes_partial": True}),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp)
            (book / "pages").mkdir()
            (book / "pages" / "0001L.png").write_bytes(b"png")
            path = book / "0001L.html"
            html_bytes = published_html.encode("utf-8")
            path.write_bytes(html_bytes)
            sidecar = path.with_suffix(".refine.json")
            saved = {
                "base_sha256": hashlib.sha256(BASE.encode("utf-8")).hexdigest(),
                "status": "failed", "css": published_css, **saved_changes,
            }
            saved_bytes = json.dumps(saved).encode("utf-8")
            sidecar.write_bytes(saved_bytes)
            updates = [] if done else [block(0, margin_top=2)]
            reply = SimpleNamespace(
                content=[{"type": "text", "text": json.dumps({"done": done, "blocks": updates})}],
                usage={}, stop_reason="end_turn",
            )
            create = MagicMock(return_value=reply)
            client = SimpleNamespace(messages=SimpleNamespace(create=create))
            with (
                patch.object(refine, "open_and_measure", side_effect=[original, published, trial]) as measure,
                patch.object(refine.cv2, "imdecode", return_value=object()),
                patch.object(refine.rebuild, "prepare_image", return_value=(b"\xff\xd8\xffjpeg", 1, 1, 1)),
            ):
                status, result = refine.refine_page(
                    path, book, args, lambda: page, lambda: partial(llm.call_json, api_client=client), [], run_id="20261203-103000",
                )
            content = create.call_args.kwargs["messages"][0]["content"]
            sent = json.loads(content[-1]["text"])
            assert sent["blocks"][0]["rendered"] == [0.1, 0.7]
            assert status == "improved"
            assert result["before"] == refine.measure_metrics(original)
            assert result["rounds"][0]["score_before"] == refine.score(refine.measure_metrics(published))
            rendered_html = [call.args[2] for call in measure.call_args_list]
            if done:
                assert rendered_html == [BASE, published_html]
                assert path.read_bytes() == html_bytes
                assert sidecar.read_bytes() == saved_bytes
            else:
                combined_html = refine.insert_refine(BASE, combined_css)
                assert rendered_html == [BASE, published_html, combined_html]
                assert result["after"] == refine.measure_metrics(trial)
                assert result["rounds"][0]["accepted"]
                assert path.read_bytes().decode("utf-8") == combined_html
                assert json.loads(sidecar.read_text(encoding="utf-8")) == result
                assert result["css"] == combined_css
                assert result["changes"] == {"0": {"margin_top": 2}}
                assert result["changes_partial"] is True


def test_run_shares_its_start_timestamp_across_pages() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        html_dir = Path(tmp) / "fixture" / "html"
        html_dir.mkdir(parents=True)
        for page_id in ("0001L", "0001R"):
            (html_dir / f"{page_id}.html").touch()
        args = refine.parse_args(["--books-dir", tmp, "--book", "fixture"])
        with (
            patch.object(refine, "datetime") as clock,
            patch.object(refine, "refine_page", return_value=("skipped", {})) as process,
            redirect_stdout(io.StringIO()),
        ):
            clock.now.return_value.strftime.return_value = "20261203-102500"
            assert refine.run(args) == 0
        clock.now.assert_called_once_with()
        clock.now.return_value.strftime.assert_called_once_with("%Y%m%d-%H%M%S")
        assert [call.kwargs["run_id"] for call in process.call_args_list] == ["20261203-102500"] * 2


if __name__ == "__main__":
    test_validate_response()
    test_zero_margins_are_explicit_and_null_is_omitted()
    test_merge_css()
    test_style_round_trip()
    test_measure_metrics()
    test_one_horizontal_improvement_lowers_score()
    test_missing_body_bounds_fails_even_with_running_bounds()
    test_passes_and_score()
    test_measure_only_and_reuse()
    test_read_saved_requires_reusable_status_and_metrics()
    test_passing_page_keeps_metrics_on_reuse()
    test_missing_bounds_fails_without_writing_or_reusing()
    test_unavailable_cli_preserves_files_and_warns_once()
    test_failure_before_acceptance_preserves_published_files()
    test_refine_frames_the_source_before_resizing()
    test_round_failure_preserves_accepted_css()
    test_retry_scores_horizontal_changes_against_published_css()
    test_retry_uses_published_css_without_complete_changes()
    test_run_shares_its_start_timestamp_across_pages()
