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
"""撮影後の工程をまとめる CLI のテスト。"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import process


class ProcessTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.book_dir = Path(directory) / "fixture"
        self.book_dir.mkdir()
        self.base_args = ["--book", "fixture", "--books-dir", directory]
        self.log = self.book_dir / "logs" / "process.jsonl"
        self.calls = []
        self.results = {}
        step_mocks = self.enterContext(ExitStack())
        for module in (
            process.correct, process.ocr, process.rebuild, process.refine, process.ledger,
            process.export, process.issues, process.markdown,
        ):
            step = module.__name__
            self.results[step] = (0, {
                "step": step, "book": "fixture", "ok": True, "elapsed_s": 0.25,
                "pages": ["0001L"], "skipped": ["0001L"], "failed": [], "warnings": [],
            })
            step_mocks.enter_context(patch.object(module, "main", self.fake_main(step)))
        ledger_result = self.results["ledger"][1]
        ledger_result["order"] = ledger_result.pop("pages")
        del ledger_result["skipped"]
        self.results["rebuild"][1].update(
            fallback=[{"page": "0001L", "reason": "画像を使用"}], cost_usd=0.012345, warnings=["画像を使用"],
        )
        self.results["refine"][1].update(cost_usd=0.006211, warnings=["測定のみ"])
        self.results["export"][1].update(
            pdf="pdf/custom.pdf", pages_record="pdf/custom.pages.json", pages=["0001L", "0002L"],
        )
        self.pages_record = json.dumps({"pages": [
            {"page": "0001L", "source": "haiku"},
            {"page": "0002L", "source": "fallback"},
        ]})
        self.results["issues"][1].update(
            output="review.json", pages=["0001L", "0002L"], review_pages=["0001L"], counts={"fallback": 1},
        )
        self.results["markdown"][1].update(output="md/book.md")

    def fake_main(self, step):
        def main(argv):
            self.calls.append((step, argv))
            if step == "ocr":
                print("OCR の詳細", file=sys.stderr)
            code, result = self.results[step]
            if step == "export" and self.pages_record is not None:
                path = self.book_dir / result["pages_record"]
                path.parent.mkdir(exist_ok=True)
                path.write_text(self.pages_record, encoding="utf-8")
            print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False))
            return code
        return main

    def invoke(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = process.main(argv)
        return code, json.loads(stdout.getvalue()), stderr.getvalue().splitlines()

    def read_log(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_no_export_skips_export_and_markdown(self):
        code, summary, stderr = self.invoke(self.base_args + ["--pages", "1-3", "--no-export"])
        self.assertEqual(code, 0)
        page_args = self.base_args + ["--pages", "1-3"]
        self.assertEqual(self.calls, [
            ("correct", page_args), ("ocr", page_args), ("rebuild", page_args), ("refine", page_args),
            ("ledger", self.base_args + ["check"]),
            ("issues", page_args + ["--pdf-name", "book.pdf"]),
        ])
        self.assertEqual([line.split(":")[0] for line in stderr if line.startswith("[process]")], [
            "[process] correct", "[process] ocr", "[process] rebuild", "[process] refine",
            "[process] ledger", "[process] issues",
        ])
        self.assertTrue(summary["ok"])
        self.assertIsNone(summary["stopped_at"])
        self.assertNotIn("pdf", summary)
        self.assertNotIn("markdown", summary)
        self.assertEqual(summary["review"], "review.json")
        self.assertEqual([row["step"] for row in summary["steps"]],
                         ["correct", "ocr", "rebuild", "refine", "ledger", "issues"])
        self.assertEqual(summary["fallback_pages"], ["0001L"])
        record, = self.read_log()
        self.assertEqual(record["summary"], summary)

    def test_all_steps_and_append_log(self):
        flags = ["--pages", "1-3,5", "--force", "--no-haiku", "--pdf-name", "custom.pdf"]
        code, summary, stderr = self.invoke(self.base_args + flags)
        self.assertEqual(code, 0)
        page_args = self.base_args + ["--pages", "1-3,5"]
        work_args = page_args + ["--force"]
        self.assertEqual(self.calls, [
            ("correct", work_args),
            ("ocr", work_args),
            ("rebuild", work_args + ["--no-haiku"]),
            ("refine", work_args + ["--max-rounds", "0"]),
            ("ledger", self.base_args + ["check"]),
            ("export", self.base_args + ["--output", "custom.pdf"]),
            ("issues", page_args + ["--pdf-name", "custom.pdf"]),
            ("markdown", self.base_args),
        ])
        self.assertEqual(stderr, [
            "[process] correct: 1 ページ（済み 1）",
            "OCR の詳細",
            "[process] ocr: 1 ページ（済み 1）",
            "[process] rebuild: 1 ページ（済み 1）",
            "[process] refine: 1 ページ（済み 1）",
            "[process] ledger: 1 ページ（済み 0）",
            "[process] export: 2 ページ（済み 1）",
            "[process] issues: 2 ページ（済み 1）",
            "[process] markdown: 1 ページ（済み 1）",
        ])
        self.assertTrue(summary["ok"])
        self.assertIsNone(summary["stopped_at"])
        self.assertEqual(summary["pages"], ["0001L"])
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["pdf"], "pdf/custom.pdf")
        self.assertEqual(summary["review"], "review.json")
        self.assertEqual(summary["review_pages"], ["0001L"])
        self.assertEqual(summary["counts"], {"fallback": 1})
        self.assertEqual(summary["ledger"], {key: [] for key in ("missing", "duplicates", "mismatches", "messages")})
        self.assertEqual(summary["markdown"], "md/book.md")
        self.assertEqual(summary["fallback_pages"], ["0002L"])
        self.assertEqual(summary["cost_usd"], 0.0186)
        self.assertIsNone(summary["llm_backend"])
        self.assertEqual(summary["warnings"], ["rebuild: 画像を使用", "refine: 測定のみ"])
        self.assertEqual(summary["steps"], [
            {"step": step, "ok": True, "elapsed_s": 0.25, "pages": len(result.get("pages", result.get("order", []))),
             "skipped": len(result.get("skipped", [])), "failed": 0}
            for step, (_, result) in self.results.items()
        ])
        self.assertEqual(summary["log"], "logs/process.jsonl")
        record, = self.read_log()
        self.assertIsNotNone(datetime.fromisoformat(record["time"]).tzinfo)
        # 時刻は秒未満まで持ち、finished は行を書く直前の時刻（開始以降）。
        self.assertRegex(record["time"], r"T\d\d:\d\d:\d\d\.\d{6}[+-]")
        self.assertGreaterEqual(datetime.fromisoformat(record["finished"]), datetime.fromisoformat(record["time"]))
        self.assertRegex(record["finished"], r"T\d\d:\d\d:\d\d\.\d{6}[+-]")
        self.assertEqual(record["argv"], ["--book", "fixture", *flags])
        self.assertEqual(record["summary"], summary)
        self.assertEqual(record["steps"], {step: result for step, (_, result) in self.results.items()})

        self.results["export"][1].update(pdf="pdf/book.pdf", pages_record="pdf/book.pages.json")
        argv = self.base_args[:2] + [f"--books-dir={self.base_args[-1]}"]
        code, summary, _ = self.invoke(argv)
        self.assertEqual(code, 0)
        self.assertEqual(self.calls[-3:], [
            ("export", self.base_args + ["--output", "book.pdf"]),
            ("issues", self.base_args + ["--pdf-name", "book.pdf"]),
            ("markdown", self.base_args),
        ])
        first, second = self.read_log()
        self.assertEqual(first, record)
        self.assertEqual(second["argv"], ["--book", "fixture"])
        self.assertEqual(second["summary"], summary)

    def test_missing_pages_do_not_stop_processing(self):
        message = "p.21 が抜けています（撮影 0001 と 0002 のあいだ）"
        missing = [{"first": 21, "last": 21, "message": message}]
        ledger_summary = {"missing": missing, "duplicates": [], "mismatches": [], "messages": [message]}
        self.results["ledger"][1].update(missing=missing, warnings=[message])
        self.results["issues"][1].update(ledger=ledger_summary, warnings=[message])
        code, summary, _ = self.invoke(self.base_args)
        self.assertEqual(code, 0)
        self.assertIsNone(summary["stopped_at"])
        self.assertEqual([step for step, _ in self.calls][-4:], ["ledger", "export", "issues", "markdown"])
        self.assertEqual(summary["ledger"], ledger_summary)

    def test_pdf_options_are_forwarded_only_to_export(self):
        for flags in ([], ["--layout", "page"], ["--paper", "A5"], ["--layout", "flow", "--paper", "B5"]):
            with self.subTest(flags=flags):
                self.calls.clear()
                code, _, _ = self.invoke(self.base_args + flags)
                self.assertEqual(code, 0)
                self.assertEqual(self.calls[-3:], [
                    ("export", self.base_args + ["--output", "book.pdf"] + flags),
                    ("issues", self.base_args + ["--pdf-name", "book.pdf"]),
                    ("markdown", self.base_args),
                ])

    def test_fallback_pages_follow_print_record_order(self):
        self.results["rebuild"][1]["fallback"] = []
        self.pages_record = json.dumps({"pages": [
            {"page": "0003L", "source": "overflow_fallback"},
            {"page": "0001L", "source": "haiku"},
            {"page": "0002L", "source": "fallback"},
        ]})
        code, summary, _ = self.invoke(self.base_args)
        self.assertEqual(code, 0)
        self.assertEqual(summary["fallback_pages"], ["0003L", "0002L"])
        self.assertEqual(summary["warnings"], ["rebuild: 画像を使用", "refine: 測定のみ"])

    def test_unreadable_print_record_uses_rebuild_fallback(self):
        for record in (None, "{", '{"pages": {}}', '{"pages": [{"page": "0002L"}]}'):
            with self.subTest(record=record):
                self.pages_record = record
                code, summary, _ = self.invoke(self.base_args)
                self.assertEqual(code, 0)
                self.assertEqual(summary["fallback_pages"], ["0001L"])
                self.assertIn(
                    "pdf/custom.pages.json を読めないため fallback_pages は rebuild の結果だけです",
                    summary["warnings"],
                )

    def test_fallback_pages_when_export_or_issues_fails(self):
        for step, fallback_pages in (("export", ["0001L"]), ("issues", ["0002L"])):
            with self.subTest(step=step):
                _, result = self.results[step]
                with patch.dict(self.results, {step: (1, {**result, "ok": False})}):
                    exit_code, summary, _ = self.invoke(self.base_args)
                self.assertEqual(exit_code, 1)
                self.assertEqual(summary["stopped_at"], step)
                self.assertEqual(summary["fallback_pages"], fallback_pages)
                self.assertEqual(summary["warnings"], ["rebuild: 画像を使用", "refine: 測定のみ"])
                if step == "export":
                    self.assertNotIn("pdf", summary)
                else:
                    self.assertEqual(summary["pdf"], "pdf/custom.pdf")
                for key in ("review", "review_pages", "counts", "ledger", "markdown"):
                    self.assertNotIn(key, summary)

    def test_markdown_failure_keeps_pdf_and_review(self):
        failed = [{"page": "0002L", "reason": "ページ HTML がありません"}]
        message = "p.21 が抜けています（撮影 0001 と 0002 のあいだ）"
        missing = [{"first": 21, "last": 21, "message": message}]
        ledger_summary = {"missing": missing, "duplicates": [], "mismatches": [], "messages": [message]}
        self.results["issues"][1]["ledger"] = ledger_summary
        result = self.results["markdown"][1]
        result.update(ok=False, output=None, failed=failed, error="Markdown を書き出せません")
        self.results["markdown"] = (1, result)
        code, summary, _ = self.invoke(self.base_args)
        self.assertEqual(code, 1)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["stopped_at"], "markdown")
        self.assertEqual(summary["error"], "markdown で止まりました: Markdown を書き出せません")
        self.assertEqual(summary["failed"], failed)
        self.assertEqual(summary["pdf"], "pdf/custom.pdf")
        self.assertEqual(summary["review"], "review.json")
        self.assertEqual(summary["review_pages"], ["0001L"])
        self.assertEqual(summary["counts"], {"fallback": 1})
        self.assertEqual(summary["ledger"], ledger_summary)
        self.assertNotIn("markdown", summary)

    def test_stop_on_step_failure(self):
        failed = [{"page": "0002L", "reason": "認識できません"}]
        result = self.results["ocr"][1]
        result.update(ok=False, failed=failed, pages=["0002L"], error="認識に失敗しました")
        self.results["ocr"] = (1, result)
        code, summary, _ = self.invoke(self.base_args)
        self.assertEqual(code, 1)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["stopped_at"], "ocr")
        self.assertEqual(summary["error"], "ocr で止まりました: 認識に失敗しました")
        self.assertEqual(summary["failed"], failed)
        self.assertEqual(summary["pages"], ["0002L"])
        self.assertEqual([step for step, _ in self.calls], ["correct", "ocr"])
        self.assertEqual([step["step"] for step in summary["steps"]], ["correct", "ocr"])
        self.assertEqual(summary["steps"][-1], {
            "step": "ocr", "ok": False, "elapsed_s": 0.25, "pages": 1, "skipped": 1, "failed": 1,
        })
        self.assertNotIn("pdf", summary)
        self.assertNotIn("fallback_pages", summary)
        self.assertEqual(self.read_log()[0]["steps"]["ocr"], result)

    def test_log_failure_preserves_step_results_and_exit_code(self):
        self.log.parent.touch()
        warning = "logs/process.jsonl を書けませんでした（FileExistsError）"
        code, summary, _ = self.invoke(self.base_args)
        self.assertEqual(code, 0)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["pdf"], "pdf/custom.pdf")
        self.assertEqual(len(summary["steps"]), 8)
        self.assertEqual(summary["warnings"], ["rebuild: 画像を使用", "refine: 測定のみ", warning])
        self.assertIsNone(summary["log"])

        failed = [{"page": "0001L", "reason": "認識できません"}]
        self.results["ocr"] = (1, {
            **self.results["ocr"][1], "ok": False, "failed": failed, "error": "認識に失敗しました",
        })
        code, summary, _ = self.invoke(self.base_args)
        self.assertEqual(code, 1)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["stopped_at"], "ocr")
        self.assertEqual(summary["failed"], failed)
        self.assertEqual(summary["error"], "ocr で止まりました: 認識に失敗しました")
        self.assertEqual(summary["warnings"], [warning])
        self.assertIsNone(summary["log"])

    def test_stop_on_invalid_step_output(self):
        for output in ("JSON 以外の出力", "[]", "{}"):
            with self.subTest(output=output):
                self.calls.clear()
                self.results["ocr"] = (0, output)
                code, summary, _ = self.invoke(self.base_args)
                self.assertEqual(code, 1)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["stopped_at"], "ocr")
                self.assertEqual(summary["error"], "ocr で止まりました: 工程の要約を JSON として読めません")
                self.assertEqual(summary["pages"], [])
                self.assertEqual([step for step, _ in self.calls], ["correct", "ocr"])
                self.assertEqual(list(self.read_log()[-1]["steps"]), ["correct", "ocr"])

    def test_stop_on_partial_rebuild_failure(self):
        failed = [{"page": "0002L", "reason": "HTML を作れません"}]
        self.results["rebuild"][1].update(pages=["0001L", "0002L"], failed=failed)
        code, summary, _ = self.invoke(self.base_args)
        self.assertEqual(code, 1)
        self.assertEqual(summary["stopped_at"], "rebuild")
        self.assertEqual(summary["failed"], failed)
        self.assertEqual(summary["fallback_pages"], ["0001L"])
        self.assertEqual(summary["cost_usd"], 0.0123)
        self.assertEqual([step for step, _ in self.calls], ["correct", "ocr", "rebuild"])

    def test_llm_is_forwarded_only_to_rebuild_and_refine(self):
        self.results["rebuild"][1].update(cost_usd=0.0, llm_backend=None)
        self.results["refine"][1].update(cost_usd=0.0, llm_backend="codex-cli")
        flags = ["--llm", "codex-cli"]
        code, summary, _ = self.invoke(self.base_args + flags)
        self.assertEqual(code, 0)
        self.assertEqual(summary["cost_usd"], 0)
        self.assertEqual(summary["llm_backend"], "codex-cli")
        self.assertEqual([(step, args[-2:]) for step, args in self.calls if "--llm" in args], [
            ("rebuild", flags), ("refine", flags),
        ])

    def test_argument_errors(self):
        for argv, book, option in (
            ([], None, "--book"),
            (self.base_args + ["--pages", "4-2"], "fixture", "--pages"),
            (self.base_args + ["--pdf-name", "../book.pdf"], "fixture", "--pdf-name"),
        ):
            with self.subTest(option=option):
                code, summary, stderr = self.invoke(argv)
                self.assertEqual(code, 2)
                self.assertEqual(summary["step"], "process")
                self.assertEqual(summary["book"], book)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["failed"], [])
                self.assertEqual(summary["warnings"], [])
                self.assertGreaterEqual(summary["elapsed_s"], 0)
                self.assertIn(option, summary["error"])
                self.assertEqual(stderr, [])
        self.assertEqual(self.calls, [])
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
