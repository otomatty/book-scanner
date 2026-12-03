# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "anthropic",
#   "opencv-python",
#   "numpy",
#   "playwright",
# ]
# ///
"""再現 HTML の見た目を測り、元のページに近づく CSS 補正を採用する。"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from typing import Callable

import anthropic
import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rebuild  # noqa: E402

LIMITS = {
    "font_size": (0.5, 2.5, "em"),
    "margin_top": (0, 6, "em"),
    "margin_left": (0, 20, "em"),
    "line_height": (1.0, 2.5, ""),
}
BLOCK_PROPERTIES = {
    "index": {"type": "integer"},
    **{name: {"type": ["number", "null"]} for name in LIMITS},
}
SCHEMA = {
    "type": "object",
    "properties": {
        "done": {"type": "boolean"},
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
    "required": ["done", "blocks"],
    "additionalProperties": False,
}
SYSTEM_PROMPT = """\
1 枚目の画像は元のページ、2 枚目は再現ページです。
ブロック一覧の index は識別番号、tag と class は要素の種類です。orig と rendered は上端、下端の順で、ページの高さに対する割合です。orig が null なら元の座標は不明です。
orig_x と rendered_x は左端の位置で、ページの幅に対する割合です。
font_size はページの文字の大きさに対する倍率、margin_top と margin_left はブロックの文字の大きさを基準にした em、line_height はブロックの文字の大きさに対する倍率です。
再現ページの文字の大きさ、行間、ブロック間の間隔、左の位置を元のページに近づけてください。特にページからはみ出さないようにしてください。文字は変えないでください。
下端の差は再現 − 元のページです。fit_scale が 1 未満のときはページ全体の文字を縮小しています。
補正するブロックの index と設定する値を返してください。差分ではなく設定値です。変更しない項目は null にしてください。余白をなくす場合は 0 にしてください。
指定できる範囲は font_size が 0.5〜2.5、margin_top が 0〜6、margin_left が 0〜20、line_height が 1.0〜2.5 です。
直す必要がなければ done を true にし、blocks は空にしてください。
"""
REFINE_STYLE_RE = re.compile(
    r"<style\s+data-refine(?:\s*=\s*(?:\"\"|''))?\s*>(.*?)</style\s*>\r?\n?",
    re.IGNORECASE | re.DOTALL,
)
HEAD_END_RE = re.compile(r"</head\s*>", re.IGNORECASE)
INSTALL_NOTE = "Chromium を起動できませんでした。uv run --with playwright python -m playwright install chromium を実行してください"
MISSING_BOUNDS = "測るための属性がありません。rebuild.py --force で作り直してください"

MEASURE_JS = r"""
() => {
  const page = document.querySelector(".page");
  const rect = page.getBoundingClientRect();
  const pageFont = parseFloat(getComputedStyle(page).fontSize);
  const relativeY = y => (y - rect.top) / rect.height;
  const blocks = [];
  for (const element of page.querySelectorAll("[data-block]")) {
    const box = element.getBoundingClientRect();
    if (box.height === 0) continue;
    const style = getComputedStyle(element);
    const font = parseFloat(style.fontSize);
    blocks.push({
      index: Number(element.dataset.block),
      tag: element.localName,
      class: element.className,
      orig: element.dataset.orig ? element.dataset.orig.split(/\s+/).map(Number) : null,
      rendered: [relativeY(box.top), relativeY(box.bottom)],
      orig_x: element.dataset.origX ? Number(element.dataset.origX) : null,
      rendered_x: (box.left - rect.left) / rect.width,
      font_size: font / pageFont,
      margin_top: parseFloat(style.marginTop) / font,
      margin_left: parseFloat(style.marginLeft) / font,
      line_height: parseFloat(style.lineHeight) / font,
      exclude_bottom: Boolean(element.closest(".footnotes, .running")),
    });
  }
  return {
    blocks,
    fit_scale: Number(document.body.dataset.fitScale ?? 1),
    overflow: document.body.dataset.overflow === "1",
  };
}
"""

Changes = dict[int, dict[str, float]]


class RefineMetaParser(rebuild.RebuildMetaParser):
    def __init__(self) -> None:
        super().__init__()
        self.has_bounds = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if not self.has_bounds:
            attributes = dict(attrs)
            self.has_bounds = "data-block" in attributes and bool(attributes.get("data-orig"))


def validate_response(data: object, indices: set[int]) -> tuple[bool, Changes]:
    invalid = "Haiku の応答がスキーマに合いませんでした"
    if (not isinstance(data, dict) or data.keys() != SCHEMA["properties"].keys()
            or type(data["done"]) is not bool or not isinstance(data["blocks"], list)):
        raise ValueError(invalid)
    changes: Changes = {}
    for block in data["blocks"]:
        if (not isinstance(block, dict) or block.keys() != BLOCK_PROPERTIES.keys()
                or type(block["index"]) is not int):
            raise ValueError(invalid)
        values = {}
        for name, (lower, upper, _) in LIMITS.items():
            value = block[name]
            if value is None:
                continue
            if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
                raise ValueError(invalid)
            if lower == 0 or value > 0:
                values[name] = float(min(upper, max(lower, value)))
        if block["index"] in indices and values:
            changes.setdefault(block["index"], {}).update(values)
    return data["done"], changes


def merge_changes(previous: Changes, updates: Changes) -> Changes:
    merged = previous.copy()
    for index, values in updates.items():
        merged[index] = {**previous.get(index, {}), **values}
    return merged


def render_css(changes: Changes) -> str:
    rules = []
    for index, values in sorted(changes.items()):
        declarations = []
        for name, (_, _, unit) in LIMITS.items():
            if name in values:
                prop = name.replace("_", "-")
                value = str(values[name]).removesuffix(".0")
                declarations.append(f"{prop}: {value}{unit} !important;")
        if declarations:
            rules.append(f'.page [data-block="{index}"] {{ {" ".join(declarations)} }}')
    return "\n".join(rules)


def strip_refine(html: str) -> str:
    return REFINE_STYLE_RE.sub("", html)


def insert_refine(html: str, css: str) -> str:
    base = strip_refine(html)
    if not css:
        return base
    end = HEAD_END_RE.search(base)
    if end is None:
        raise ValueError("ページ HTML に </head> がありません")
    return base[:end.start()] + f"<style data-refine>\n{css}\n</style>\n" + base[end.start():]


def measure_metrics(measured: dict) -> dict:
    blocks = measured["blocks"]
    comparable = [block for block in blocks if block["orig"] is not None]
    body = [block for block in blocks if not block["exclude_bottom"]]
    original_body = [block for block in body if block["orig"] is not None]
    if body and not original_body:
        raise ValueError(MISSING_BOUNDS)
    rendered_bottom = max((block["rendered"][1] for block in body), default=0.0)
    original_bottom = max((block["orig"][1] for block in original_body), default=0.0)
    positions = [abs(block["rendered"][0] - block["orig"][0]) for block in comparable]
    x_positions = [abs(block["rendered_x"] - block["orig_x"]) for block in blocks
                   if block.get("orig_x") is not None]
    return {
        "bottom_delta": rendered_bottom - original_bottom,
        "position_delta": median(positions) if positions else 0.0,
        "x_delta": mean(x_positions) if x_positions else 0.0,
        "fit_scale": measured["fit_scale"],
        "overflow": measured["overflow"],
    }


def within_bottom_tolerance(metrics: dict) -> bool:
    delta = abs(metrics["bottom_delta"])
    return delta <= 0.03 or math.isclose(delta, 0.03, rel_tol=0, abs_tol=1e-12)


def passes(metrics: dict) -> bool:
    return within_bottom_tolerance(metrics) and metrics["fit_scale"] >= 0.999 and not metrics["overflow"]


def score(metrics: dict) -> float:
    return (abs(metrics["bottom_delta"]) + metrics["position_delta"] + metrics["x_delta"]
            + (1 - metrics["fit_scale"]) + int(metrics["overflow"]))


def summarize_metrics(pages: list[dict]) -> dict:
    deltas = [abs(metrics["bottom_delta"]) for metrics in pages]
    return {
        "median_abs_bottom_delta": median(deltas) if deltas else None,
        "within_3_percent": sum(within_bottom_tolerance(metrics) for metrics in pages),
        "scaled": sum(metrics["fit_scale"] < 0.999 for metrics in pages),
        "overflow": sum(metrics["overflow"] for metrics in pages),
    }


def open_and_measure(page, directory: Path, html: str) -> dict:
    # Keep relative figure URLs working and leave the published HTML alone during trials.
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".html", delete=False) as handle:
        path = Path(handle.name)
    try:
        path.write_bytes(html.encode("utf-8"))
        page.goto(path.resolve().as_uri())
        page.wait_for_function("window.__pageReady === true", timeout=15_000)
        return page.evaluate(MEASURE_JS)
    finally:
        path.unlink(missing_ok=True)


def request_haiku(
    client, args: argparse.Namespace, book: Path, page_id: str, images: tuple[bytes, bytes],
    measured: dict, metrics: dict, record: dict,
) -> tuple[bool, Changes]:
    blocks = [{name: value for name, value in block.items() if name != "exclude_bottom"}
              for block in measured["blocks"]]
    content = [
        {"type": "image", "source": {
            "type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(jpeg).decode("ascii"),
        }}
        for jpeg in images
    ]
    content.append({"type": "text", "text": json.dumps({"blocks": blocks, **metrics}, ensure_ascii=False)})
    started = time.perf_counter()
    response = None
    api_error = None
    try:
        response = client.messages.create(
            model=args.model,
            max_tokens=16000,
            output_config={"effort": args.effort, "format": {"type": "json_schema", "schema": SCHEMA}},
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.APIError as exc:
        api_error = exc
    input_tokens, output_tokens = rebuild._usage_tokens(response)
    stop_reason = getattr(response, "stop_reason", None)
    record.update(
        input_tokens=input_tokens, output_tokens=output_tokens,
        cost_usd=rebuild.cost_usd(input_tokens, output_tokens),
        elapsed_s=round(time.perf_counter() - started, 3),
    )
    with (book / "usage.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "stage": "refine", "page": page_id, "model": args.model, "effort": args.effort,
            **{name: record[name] for name in ("input_tokens", "output_tokens", "cost_usd", "elapsed_s")},
            "stop_reason": stop_reason,
        }, ensure_ascii=False) + "\n")
    if api_error is not None:
        raise ValueError(f"Haiku の通信に失敗しました ({rebuild.safe_message(api_error)})") from None
    raw = rebuild._response_text(response)
    key = os.environ.get("ANTHROPIC_API_KEY")
    # Keep invalid replies available for diagnosis without recording credentials.
    record["response"] = raw.replace(key, "***") if key else raw
    if stop_reason in ("refusal", "max_tokens"):
        raise ValueError(stop_reason)
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError("Haiku の応答を JSON として読めませんでした") from None
    result = validate_response(data, {block["index"] for block in blocks})
    record["response"] = data
    return result


def read_saved(path: Path, base_sha256: str, *, reusable_only: bool = True) -> dict | None:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict) or saved.get("base_sha256") != base_sha256:
        return None
    if reusable_only and (not isinstance(saved.get("css"), str)
                          or not isinstance(saved.get("before"), dict)
                          or not isinstance(saved.get("after"), dict)
                          or saved.get("status") not in ("ok", "improved", "unchanged")):
        return None
    return saved


def published_changes(css: str, saved: dict | None) -> Changes:
    if saved is None or "changes_partial" in saved or not isinstance(saved.get("changes"), dict):
        return {}
    changes: Changes = {}
    for index, values in saved["changes"].items():
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)", index) or not isinstance(values, dict):
            return {}
        for name, value in values.items():
            if name not in LIMITS or type(value) not in (int, float):
                return {}
            lower, upper, _ = LIMITS[name]
            if not lower <= value <= upper:
                return {}
        changes[int(index)] = values
    return changes if render_css(changes) == css else {}


def refine_page(
    path: Path, book: Path, args: argparse.Namespace, get_page: Callable, get_client: Callable,
    notes: list[str], *, run_id: str | None = None,
) -> tuple[str, dict]:
    original = path.read_bytes().decode("utf-8")
    meta = RefineMetaParser()
    meta.feed(original)
    meta.close()
    if not meta.haiku:
        return "skipped", {}
    if not meta.has_bounds:
        return "failed", {"reason": MISSING_BOUNDS}

    base = strip_refine(original)
    base_sha256 = hashlib.sha256(base.encode("utf-8")).hexdigest()
    sidecar = path.with_suffix(".refine.json")
    if args.max_rounds and not args.force:
        saved = read_saved(sidecar, base_sha256)
        if saved is not None:
            restored = insert_refine(base, saved["css"])
            if restored != original:
                rebuild._write_text(path, restored)
            return "reused", saved

    rounds: list[dict] = []
    result = {"base_sha256": base_sha256, "css": "", "rounds": rounds}
    before = after = None
    css = ""
    published_css = "\n".join(style.strip() for style in REFINE_STYLE_RE.findall(original) if style.strip())
    css_prefix = ""
    changes: Changes = {}
    try:
        page = get_page()
        measured = open_and_measure(page, path.parent, base)
        before = after = measure_metrics(measured)
        status = "ok" if passes(before) else "unchanged"
        if args.max_rounds and (published_css or status != "ok"):
            if published_css:
                changes = published_changes(published_css, read_saved(sidecar, base_sha256, reusable_only=False))
                css = published_css
                if not changes:
                    css_prefix = published_css + "\n"
                measured = open_and_measure(page, path.parent, original)
                after = measure_metrics(measured)
                status = "improved"
            client = get_client()
            png = (book / "pages" / f"{path.stem}.png").read_bytes()
            source = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
            if source is None:
                raise ValueError("元のページ画像を読めませんでした")
            original_jpeg, *_ = rebuild.prepare_image(source, args.max_edge)
            if run_id is None:
                run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
            for round_number in range(1, args.max_rounds + 1):
                png = page.locator(".page").screenshot()
                screenshot = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
                screenshot_jpeg, *_ = rebuild.prepare_image(screenshot, args.max_edge)
                image_path = book / "refine" / f"{path.stem}-{run_id}-r{round_number}.jpg"
                image_path.parent.mkdir(exist_ok=True)
                with image_path.open("xb") as image:
                    image.write(screenshot_jpeg)
                record = {
                    "round": round_number, "image": image_path.relative_to(book).as_posix(),
                    "response": None, "css": css, "score_before": score(after), "score_after": None,
                    "accepted": False, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
                    "elapsed_s": 0.0,
                }
                rounds.append(record)
                done, updates = request_haiku(
                    client, args, book, path.stem, (original_jpeg, screenshot_jpeg), measured, after, record,
                )
                if done or not updates:
                    record["score_after"] = record["score_before"]
                    break

                candidate = merge_changes(changes, updates)
                record["css"] = css_prefix + render_css(candidate)
                trial = open_and_measure(page, path.parent, insert_refine(base, record["css"]))
                trial_metrics = measure_metrics(trial)
                record["score_after"] = score(trial_metrics)
                if record["score_after"] >= record["score_before"]:
                    break
                record["accepted"] = True
                changes, css, measured, after = candidate, record["css"], trial, trial_metrics
                status = "improved"
                if passes(after):
                    break
        result.update(status=status)
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc) == MISSING_BOUNDS:
            notes.append(f"{path.stem}: 元の座標を持つ本文ブロックがありません")
        result.update(status="failed", reason=rebuild.safe_message(exc))

    status = result["status"]
    result.update(before=before, after=after, css=css,
                  changes={str(index): values for index, values in changes.items()})
    if css_prefix:
        result["changes_partial"] = True
    accepted = any(record["accepted"] for record in rounds)
    if args.max_rounds and (accepted or (not published_css and status != "failed")):
        refined = insert_refine(base, css)
        rebuild._write_text(sidecar, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        if original != refined:
            rebuild._write_text(path, refined)
    return status, result


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    book = rebuild.resolve_books_dir(args.books_dir) / args.book
    html_dir = book / "html"
    if not html_dir.is_dir():
        return rebuild.emit_error("本の html フォルダがありません")
    try:
        numbers = rebuild.parse_pages(args.pages) if args.pages is not None else None
    except ValueError:
        return rebuild.emit_error("pages の指定を解釈できません")

    notes: list[str] = []
    by_shot: dict[int, list[Path]] = {}
    for path in sorted(html_dir.glob("*.html")):
        if rebuild.PAGE_ID_RE.fullmatch(path.stem) and path.is_file():
            by_shot.setdefault(int(path.stem[:4]), []).append(path)
    paths = []
    for number in by_shot if numbers is None else numbers:
        if number not in by_shot:
            notes.append(f"{number:04d}: ページ HTML がありません")
        paths.extend(by_shot.get(number, []))

    summary = {status: [] for status in ("ok", "improved", "unchanged", "reused", "skipped", "failed")}
    before, after = [], []
    input_tokens = output_tokens = 0
    page = client = None
    browser_unavailable = False
    with ExitStack() as stack:
        def get_page():
            nonlocal page, browser_unavailable
            if browser_unavailable:
                raise ValueError(INSTALL_NOTE)
            if page is None:
                from playwright.sync_api import Error, sync_playwright

                playwright = stack.enter_context(sync_playwright())
                try:
                    browser = playwright.chromium.launch(headless=True)
                except (Error, OSError):
                    browser_unavailable = True
                    raise ValueError(INSTALL_NOTE) from None
                stack.callback(browser.close)
                page = browser.new_page()
            return page

        def get_client():
            nonlocal client
            if client is None:
                rebuild.load_dotenv()
                if not os.environ.get("ANTHROPIC_API_KEY"):
                    raise ValueError("API キーがありません")
                client = stack.enter_context(anthropic.Anthropic())
            return client

        for path in paths:
            try:
                status, result = refine_page(path, book, args, get_page, get_client, notes, run_id=run_id)
            except Exception as exc:
                status, result = "failed", {"reason": rebuild.safe_message(exc)}
            if status == "failed":
                summary[status].append({"page": path.stem, "reason": result["reason"]})
            else:
                summary[status].append(path.stem)
            if result.get("before") is not None:
                before.append(result["before"])
            if result.get("after") is not None:
                after.append(result["after"])
            if status != "reused":
                for record in result.get("rounds", []):
                    input_tokens += record["input_tokens"]
                    output_tokens += record["output_tokens"]

    print(json.dumps({
        "pages": [path.stem for path in paths], **summary,
        "input_tokens": input_tokens, "output_tokens": output_tokens,
        "cost_usd": rebuild.cost_usd(input_tokens, output_tokens),
        "elapsed_s": round(time.perf_counter() - started, 3),
        "metrics": {"before": summarize_metrics(before), "after": summarize_metrics(after)},
        "notes": notes,
    }, ensure_ascii=False, indent=2), flush=True)
    return 1 if summary["failed"] else 0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="再現 HTML の見た目を測定して補正する")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定: BOOK_SCAN_DIR、なければ ./books）")
    parser.add_argument("--pages", help="撮影番号（例: 1,3-5。省略すると全ページ）")
    parser.add_argument("--max-rounds", type=int, default=2, help="補正回数の上限（0〜2、0 は測定のみ）")
    parser.add_argument("--model", default="claude-haiku-5-5", help="Haiku のモデル")
    parser.add_argument("--effort", default="medium", help="Haiku の effort")
    parser.add_argument("--max-edge", type=int, default=1600, help="送信画像の長辺の上限（px）")
    parser.add_argument("--force", action="store_true", help="保存済みの結果を再利用せずに測り直す")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = parse_args(argv)
    if rebuild.BOOK_ID_RE.fullmatch(args.book) is None:
        return rebuild.emit_error("book は英数字、ハイフン、アンダースコアだけ使えます")
    if not 0 <= args.max_rounds <= 2:
        return rebuild.emit_error("max-rounds には 0〜2 の整数を指定してください")
    if args.max_edge < 1:
        return rebuild.emit_error("max-edge には正の整数を指定してください")
    try:
        return run(args)
    except Exception as exc:
        return rebuild.emit_error(rebuild.safe_message(exc))


if __name__ == "__main__":
    sys.exit(main())
