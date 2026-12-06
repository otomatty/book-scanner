"""book-scan の引数、保存先、要約 JSON に共通の処理。"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

REPO_ROOT = Path(__file__).resolve().parents[3]
BOOK_ID_RE = re.compile(r"[0-9A-Za-z_-]+")
PAGE_STEPS = {"correct", "ocr", "rebuild", "refine", "export", "issues", "markdown"}


def resolve_books_dir(arg: str | None) -> Path:
    return Path(arg or os.environ.get("BOOK_SCAN_DIR") or REPO_ROOT / "books")


def load_dotenv() -> None:
    path = REPO_ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is None:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def safe_message(exc: BaseException) -> str:
    if isinstance(exc, OSError) and (exc.filename is not None or exc.filename2 is not None):
        return type(exc).__name__
    message = " ".join(str(exc).splitlines()).strip() or type(exc).__name__
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        message = message.replace(key, "***")
    if re.search(r"[A-Za-z]:[\\/]|\\\\|(?<![\w./-])/[^\s]", message):
        return type(exc).__name__
    return message


def japanese_reason(message: str, detail: str) -> str:
    if re.search(r"[ぁ-んァ-ヶ一-龯]", detail):
        return detail
    return f"{message}（{detail}）"


def failure(page: str, message: str, detail: str | None = None) -> dict[str, str]:
    return {"page": page, "reason": f"{message}（{detail}）" if detail else message}


def parse_pages(spec: str) -> list[int]:
    numbers = {}
    for part in spec.split(","):
        if "-" in part:
            start, end = map(int, part.split("-", 1))
        else:
            start = end = int(part)
        if not 1 <= start <= end <= 9999:
            raise ValueError("range")
        numbers.update(dict.fromkeys(range(start, end + 1)))
    return list(numbers)


def page_numbers(spec: str) -> list[int]:
    try:
        return parse_pages(spec)
    except ValueError:
        raise argparse.ArgumentTypeError("撮影番号を解釈できません") from None


def emit_summary(
    step: str, book: str | None, started: float, *,
    failed: list[dict[str, str]] | None = None, warnings: list[str] | None = None,
    pages: list[str] | None = None, skipped: list[str] | None = None,
    error: str | None = None, code: int = 1,
    log_path: Path | None = None, **details,
) -> int:
    summary = {
        "step": step, "book": book, "ok": error is None, "failed": failed or [], "warnings": warnings or [],
        "elapsed_s": round(time.perf_counter() - started, 3),
    }
    if step in PAGE_STEPS:
        summary["pages"] = pages or []
        summary["skipped"] = skipped or []
    summary.update(details)
    if error is not None:
        summary["error"] = " ".join(error.splitlines())
    if log_path is not None:
        try:
            line = json.dumps(summary, ensure_ascii=False, allow_nan=False)
            with log_path.open("a", encoding="utf-8", newline="\n") as log:
                log.write(line + "\n")
        except OSError as exc:
            summary["warnings"] = [
                *summary["warnings"],
                f"{log_path.name} に書けませんでした（{safe_message(exc)}）",
            ]
    print(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), flush=True)
    return code if error is not None else 0


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, step: str, **kwargs):
        super().__init__(prog=f"{step}.py", **kwargs)
        self.step = step
        self.book = None
        self.started = time.perf_counter()

    def parse_args(self, args=None, namespace=None):
        argv = list(sys.argv[1:] if args is None else args)
        # 型変換で途中終了しても、指定された本の ID を要約に残す。
        for index, token in enumerate(argv):
            if token == "--":
                break
            option, separator, value = token.partition("=")
            if option == "--book":
                if not separator:
                    value = argv[index + 1] if index + 1 < len(argv) else ""
                    if value.startswith("--"):
                        value = ""
                self.book = value if BOOK_ID_RE.fullmatch(value) else None
        parsed = super().parse_args(argv, namespace)
        if BOOK_ID_RE.fullmatch(parsed.book) is None:
            self.book = None
            self.invalid("--book は英数字、ハイフン、アンダースコアだけ使えます")
        self.book = parsed.book
        return parsed

    def error(self, message: str) -> NoReturn:
        option = re.search(r"(?<![\w-])--[A-Za-z][A-Za-z0-9_-]*(?=[:\s=,]|$)", message)
        self.invalid("引数を解釈できません" + (f": {option[0]}" if option else ""))

    def invalid(self, message: str) -> NoReturn:
        raise SystemExit(emit_summary(self.step, self.book, self.started, error=message, code=2))


def run_cli(
    step: str, argv: list[str] | None,
    parse_args: Callable[[list[str] | None], argparse.Namespace],
    run: Callable[[argparse.Namespace], int],
    *, failure_log: str | None = None, failure_details: dict | None = None,
) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    started = time.perf_counter()
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        # scan.py も --help や引数エラーの後に通常の終了処理を通す。
        return int(exc.code or 0)
    try:
        load_dotenv()
        return run(args)
    except Exception as exc:
        log_path = None
        if failure_log is not None:
            log_path = resolve_books_dir(args.books_dir) / args.book / failure_log
        return emit_summary(
            step, args.book, started, error=japanese_reason("処理に失敗しました", safe_message(exc)),
            log_path=log_path, **(failure_details or {}),
        )
