# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""book-scan の共通 CLI のテスト。"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from unittest.mock import patch

import cli


def assert_summary(summary: dict, step: str, book: str | None, code: int) -> None:
    assert summary["step"] == step
    assert summary["book"] == book
    assert summary["ok"] is (code == 0)
    assert isinstance(summary["failed"], list)
    for failure in summary["failed"]:
        assert set(failure) == {"page", "reason"}
        assert isinstance(failure["page"], (str, int)) and failure["reason"]
    assert isinstance(summary["warnings"], list)
    assert all(isinstance(warning, str) for warning in summary["warnings"])
    assert summary["elapsed_s"] >= 0
    if step in cli.PAGE_STEPS:
        assert isinstance(summary["pages"], list)
        assert isinstance(summary["skipped"], list)
    if code:
        assert summary["error"] and len(summary["error"].splitlines()) == 1
    else:
        assert "error" not in summary


def test_resolve_books_dir() -> None:
    with patch.dict(os.environ, {"BOOK_SCAN_DIR": "env-books"}):
        assert cli.resolve_books_dir("arg-books") == Path("arg-books")
        assert cli.resolve_books_dir(None) == Path("env-books")
        del os.environ["BOOK_SCAN_DIR"]
        assert cli.resolve_books_dir(None) == Path(__file__).resolve().parents[3] / "books"


def test_load_dotenv() -> None:
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CLI_TEST_EXISTING": "existing"}):
        repo = Path(directory)
        (repo / ".env").write_text(
            "# comment\nCLI_TEST_EXISTING=ignored\n CLI_TEST_QUOTED = '空 白' \n無効=ignored\n",
            encoding="utf-8-sig",
        )
        os.environ.pop("CLI_TEST_QUOTED", None)
        with patch.object(cli, "REPO_ROOT", repo):
            cli.load_dotenv()
        assert os.environ["CLI_TEST_EXISTING"] == "existing"
        assert os.environ["CLI_TEST_QUOTED"] == "空 白"
        assert "無効" not in os.environ


def test_parse_errors_and_help() -> None:
    script = Path(__file__).with_name("ocr.py").resolve()
    with tempfile.TemporaryDirectory() as cwd:
        for args, book, option in (
            (["--pages", "5-3", "--book", "fixture"], "fixture", "--pages"),
            (["--book", "../invalid"], None, "--book"),
            ([], None, "--book"),
        ):
            result = subprocess.run(
                [sys.executable, str(script), *args], cwd=cwd, capture_output=True, encoding="utf-8",
            )
            assert result.returncode == 2 and result.stderr == ""
            summary = json.loads(result.stdout)
            assert_summary(summary, "ocr", book, 2)
            assert summary["skipped"] == []
            assert option in summary["error"]
        result = subprocess.run(
            [sys.executable, str(script), "--help"], cwd=cwd, capture_output=True, encoding="utf-8",
        )
        assert result.returncode == 0 and result.stderr == ""
        assert "--pages" in result.stdout


def test_safe_message() -> None:
    absolute = Path.cwd() / "private" / "page.png"
    for filename in (absolute, absolute.as_posix(), PurePosixPath("/", "private", "page.png")):
        assert cli.safe_message(ValueError(f"画像を読めません（{filename}）")) == "ValueError"
    assert cli.safe_message(ValueError("pages/0001L.png を読めません")) == "pages/0001L.png を読めません"


if __name__ == "__main__":
    test_resolve_books_dir()
    test_load_dotenv()
    test_parse_errors_and_help()
    test_safe_message()
    print("OK")
