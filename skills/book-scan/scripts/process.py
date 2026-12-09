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
"""撮影後の工程を順に実行し、各工程の要約を記録する。"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import time
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

import cli
import correct
import export
import flow
import issues
import ledger
import llm
import markdown
import ocr
import rebuild
import refine


def page_spec(value: str) -> str:
    cli.page_numbers(value)
    return value


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("process", description="撮影後の工程をまとめて実行する")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR またはリポジトリ直下の books）")
    parser.add_argument("--pages", type=page_spec, help="対象の撮影番号（例 1-3,5）。PDF は全ページ")
    parser.add_argument("--force", action="store_true", help="補正、OCR、HTML 再現、再現精度の測定をやり直す")
    parser.add_argument("--no-haiku", action="store_true", help="Haiku を使わず画像のページを作る（見た目は測定のみ）")
    parser.add_argument("--no-export", action="store_true", help="PDF と Markdown の工程を飛ばす（本を閉じるときに作る）")
    parser.add_argument("--pdf-name", default="book.pdf", help="pdf/ に保存するファイル名（既定は book.pdf）")
    parser.add_argument("--layout", choices=("flow", "page"), help="PDF の印刷方式（既定は flow）")
    parser.add_argument("--paper", choices=flow.PAPER_SIZES, help="flow の用紙（省略時は book.json の指定か A4）")
    llm.add_llm_args(parser)
    args = parser.parse_args(argv)
    if args.pdf_name in ("", ".", "..") or re.search(r'[/\\:<>"|?*\x00-\x1f]', args.pdf_name):
        parser.invalid("--pdf-name は pdf/ に保存するファイル名で指定してください")
    if args.layout == "page" and args.paper is not None:
        parser.invalid("--paper は --layout flow のときだけ指定できます")
    return args


def option_args(option: str, value: str) -> list[str]:
    if value.startswith("-"):
        return [f"{option}={value}"]
    return [option, value]


def log_argv(argv: list[str]) -> list[str]:
    filtered = []
    tokens = iter(argv)
    for token in tokens:
        option, separator, _ = token.partition("=")
        if option.startswith("--books") and "--books-dir".startswith(option):
            if not separator:
                next(tokens)
        else:
            filtered.append(token)
    return filtered


def printed_fallback_pages(path: Path) -> list[str]:
    record = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(record, dict) or not isinstance(record.get("pages"), list):
        raise ValueError("印刷の記録の形式が不正です")
    fallback_pages = []
    for row in record["pages"]:
        if (not isinstance(row, dict) or not isinstance(row.get("page"), str)
                or not isinstance(row.get("source"), str)):
            raise ValueError("印刷の記録のページの形式が不正です")
        if row["source"] != "haiku":
            fallback_pages.append(row["page"])
    return fallback_pages


def run(args: argparse.Namespace, argv: list[str]) -> int:
    started = time.perf_counter()
    timestamp = datetime.now().astimezone().isoformat(timespec="microseconds")
    book_args = option_args("--book", args.book)
    if args.books_dir is not None:
        book_args += option_args("--books-dir", args.books_dir)
    page_args = book_args + (["--pages", args.pages] if args.pages is not None else [])
    work_args = page_args + (["--force"] if args.force else [])
    llm_args = ["--llm", args.llm] if args.llm is not None else []
    export_args = book_args + option_args("--output", args.pdf_name)
    if args.layout is not None:
        export_args += option_args("--layout", args.layout)
    if args.paper is not None:
        export_args += option_args("--paper", args.paper)
    steps = (
        ("correct", correct.main, work_args),
        ("ocr", ocr.main, work_args),
        ("rebuild", rebuild.main, work_args + llm_args + (["--no-haiku"] if args.no_haiku else [])),
        ("refine", refine.main, work_args + llm_args + (["--max-rounds", "0"] if args.no_haiku else [])),
        ("ledger", ledger.main, book_args + ["check"]),
        ("export", export.main, export_args),
        ("issues", issues.main, page_args + option_args("--pdf-name", args.pdf_name)),
        # Markdown は副産物なので、失敗しても PDF と確認の一覧が残るよう最後に作る。
        ("markdown", markdown.main, book_args),
    )
    if args.no_export:
        steps = tuple(item for item in steps if item[0] not in ("export", "markdown"))
    summaries = {}
    progress, warnings = [], []
    stopped_at = error = None
    failed = []
    for step, step_main, step_args in steps:
        step_started = time.perf_counter()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = step_main(step_args.copy())
        try:
            summary = json.loads(stdout.getvalue())
            if not isinstance(summary, dict) or type(summary.get("ok")) is not bool:
                raise ValueError("工程の要約の形式が不正です")
        except ValueError:
            summary = {
                "step": step, "book": args.book, "ok": False,
                "failed": [], "warnings": [], "pages": [],
                "elapsed_s": round(time.perf_counter() - step_started, 3),
                "error": "工程の要約を JSON として読めません",
            }

        summaries[step] = summary
        warnings.extend(f"{step}: {message}" for message in summary.get("warnings", []))
        step_failed = summary.get("failed", [])
        ok = code == 0 and summary.get("ok") is True and not (step == "rebuild" and step_failed)
        counts = {key: len(summary.get(key, [])) for key in ("pages", "skipped", "failed")}
        if step == "ledger":
            counts["pages"] = len(summary.get("order", []))
        progress.append({"step": step, "ok": ok, "elapsed_s": summary.get("elapsed_s", 0), **counts})
        status = "" if ok else f"、失敗 {counts['failed']}"
        print(f"[process] {step}: {counts['pages']} ページ（済み {counts['skipped']}{status}）",
              file=sys.stderr, flush=True)
        if not ok:
            stopped_at, failed = step, step_failed
            reason = summary.get("error") or (
                "HTML の再現に失敗したページがあります" if step == "rebuild" and failed else f"終了コード {code}"
            )
            error = f"{step} で止まりました: {reason}"
            break

    book_dir = cli.resolve_books_dir(args.books_dir) / args.book
    log = Path("logs/process.jsonl")
    details = {
        "steps": progress,
        "stopped_at": stopped_at,
        "cost_usd": round(sum(summaries.get(step, {}).get("cost_usd", 0) for step in ("rebuild", "refine")), 4),
        "llm_backend": (summaries.get("rebuild", {}).get("llm_backend")
                        or summaries.get("refine", {}).get("llm_backend")),
        "log": log.as_posix(),
    }
    if "rebuild" in summaries:
        details["fallback_pages"] = [item["page"] for item in summaries["rebuild"].get("fallback", [])]
    if "export" in summaries and stopped_at != "export":
        details["pdf"] = summaries["export"]["pdf"]
        pages_record = summaries["export"].get("pages_record")
        try:
            if not isinstance(pages_record, str) or not pages_record:
                raise ValueError("印刷の記録のパスが不正です")
            details["fallback_pages"] = printed_fallback_pages(book_dir / pages_record)
        except (OSError, ValueError):
            record_name = pages_record if isinstance(pages_record, str) and pages_record else "pages_record"
            warnings.append(f"{record_name} を読めないため fallback_pages は rebuild の結果だけです")
    if "issues" in summaries and stopped_at != "issues":
        details.update(
            review=summaries["issues"]["output"],
            review_pages=summaries["issues"]["review_pages"],
            counts=summaries["issues"]["counts"],
            ledger=summaries["issues"].get("ledger", {key: [] for key in ("missing", "duplicates", "mismatches", "messages")}),
        )
    if stopped_at is None and "markdown" in summaries:
        details["markdown"] = summaries["markdown"]["output"]

    # 共通 CLI が pages を付けるのは個別工程のため、process の対象ページを補う。
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        code = cli.emit_summary("process", args.book, started, failed=failed, warnings=warnings, error=error, **details)
    summary = json.loads(stdout.getvalue())
    summary["pages"] = summaries[stopped_at or "correct"].get("pages", [])
    # time は開始時刻、finished は行を書く直前の時刻（どちらも秒未満まで）。
    finished = datetime.now().astimezone().isoformat(timespec="microseconds")
    record = {"time": timestamp, "finished": finished, "argv": log_argv(argv), "summary": summary, "steps": summaries}
    log_path = book_dir / log
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
    except OSError as exc:
        summary["warnings"].append(f"{log.as_posix()} を書けませんでした（{cli.safe_message(exc)}）")
        summary["log"] = None
    print(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), flush=True)
    return code


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return cli.run_cli("process", argv, parse_args, lambda args: run(args, argv))


if __name__ == "__main__":
    raise SystemExit(main())
