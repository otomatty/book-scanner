# /// script
# requires-python = ">=3.11"
# dependencies = ["anthropic"]
# ///
"""外部に接続せず Haiku の呼び出し経路を確かめる。"""
import argparse
import base64
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


import llm

JPEG = b"\xff\xd8\xffjpeg"
PNG = b"\x89PNGpng"
DATA = {"text": "認識結果", "blocks": [{"values": [1, None], "kind": "body"}]}
SCHEMA = {
    "type": "object", "required": ["text", "blocks"], "additionalProperties": False,
    "properties": {
        "text": {"type": "string"},
        "blocks": {"type": "array", "items": {
            "type": "object", "required": ["values", "kind"], "additionalProperties": False,
            "properties": {
                "values": {"type": "array", "items": {"type": ["integer", "null"]}},
                "kind": {"type": "string", "enum": ["body", "heading"]},
            },
        }},
    },
}
SECRET = "fixture-api-secret"
DIAGNOSTIC = "偽の CLI が出した診断文"


@contextmanager
def environment(**values):
    llm.reset()
    with (
        patch.dict(os.environ, values, clear=True),
        patch.object(llm.cli, "load_dotenv") as dotenv,
        patch.object(llm.shutil, "which", return_value=None) as which,
    ):
        try:
            yield dotenv, which
        finally:
            llm.reset()


@contextmanager
def raises(error_type, message=None):
    caught = []
    try:
        yield caught
    except error_type as exc:
        if message is not None:
            assert str(exc) == message
        assert SECRET not in str(exc) and DIAGNOSTIC not in str(exc)
        caught.append(exc)
    else:
        raise AssertionError(f"{error_type.__name__} が必要")


def call(**overrides):
    return llm.call_json(**{
        "prompt": "画像を読む", "images": [JPEG, PNG], "schema": SCHEMA, "purpose": "rebuild",
        **overrides,
    })


def completed(command, *events, code=0, stderr=""):
    stdout = "\n".join(event if isinstance(event, str) else json.dumps(event) for event in events)
    return subprocess.CompletedProcess(command, code, stdout, stderr)


def claude_success(**overrides):
    return {
        "type": "result", "subtype": "success", "stop_reason": "tool_use", "is_error": False,
        "structured_output": DATA, "result": "使わない文", "total_cost_usd": 0.00065,
        "usage": {"input_tokens": 2, "cache_creation_input_tokens": 2502, "cache_read_input_tokens": 10,
                  "output_tokens": 296},
        **overrides,
    }


def test_selection():
    parser = argparse.ArgumentParser()
    llm.add_llm_args(parser)
    assert parser.parse_args([]).llm is None
    assert parser.parse_args(["--llm", "auto"]).llm == "auto"
    with environment() as (dotenv, which):
        with raises(llm.LlmUnavailable, llm.NO_BACKEND):
            llm.resolve_backend(None)
        dotenv.side_effect = lambda: os.environ.update(BOOK_SCAN_LLM="codex-cli")
        assert llm.resolve_backend(None) == "codex-cli"
        assert llm.resolve_backend("api") == "api"
        with raises(llm.LlmUnavailable, llm.NO_BACKEND):
            llm.resolve_backend("auto")
        dotenv.side_effect = None
        os.environ["BOOK_SCAN_LLM"] = "invalid"
        with raises(llm.LlmUnavailable, "Haiku の呼び出し経路の指定が不正です（'invalid'）"):
            llm.resolve_backend(None)
        with raises(llm.LlmUnavailable):
            llm.resolve_backend("")
        which.side_effect = lambda name: name
        assert llm.resolve_backend("auto") == "claude-cli"
        os.environ["ANTHROPIC_API_KEY"] = "  "
        assert llm.resolve_backend("auto") == "claude-cli"
        os.environ["ANTHROPIC_API_KEY"] = SECRET
        assert llm.resolve_backend("auto") == "api"
        del os.environ["ANTHROPIC_API_KEY"]
        which.side_effect = lambda name: "codex" if name == "codex" else None
        assert llm.resolve_backend("auto") == "codex-cli"


def test_auto_remembers_fallback():
    def run(command, **kwargs):
        if command[0] == "fake-claude":
            return completed(command, "未設定", code=1, stderr="Please LOGIN " + DIAGNOSTIC)
        assert command[0] == "fake-codex"
        return completed(command, {"type": "item.completed", "item": {
            "type": "agent_message", "text": json.dumps(DATA),
        }}, {"type": "turn.completed", "usage": {"input_tokens": 20}})
    with (
        environment(BOOK_SCAN_CLAUDE_BIN="fake-claude", BOOK_SCAN_CODEX_BIN="fake-codex"),
        patch.object(llm.subprocess, "run", side_effect=run) as command,
    ):
        assert call().backend == "codex-cli"
        assert llm.resolve_backend(None) == "codex-cli"
        assert call().backend == "codex-cli"
        assert [item.args[0][0] for item in command.call_args_list] == ["fake-claude", "fake-codex", "fake-codex"]
        llm.reset()
        assert llm.resolve_backend(None) == "claude-cli"


def test_claude_success_and_usage():
    directories = []
    def run(command, *, input, cwd, env, timeout, capture_output, encoding, errors):
        assert command[:6] == ["fake-claude", "-p", "--model", "requested", "--input-format", "stream-json"]
        assert command[command.index("--tools") + 1] == ""
        assert "--setting-sources=" in command and "--bare" not in command
        assert "--no-session-persistence" in command and "--strict-mcp-config" in command
        assert json.loads(command[command.index("--json-schema") + 1]) == SCHEMA
        assert command[command.index("--effort") + 1] == "medium"
        system_path = Path(command[command.index("--system-prompt-file") + 1])
        directories.append(Path(cwd))
        assert list(Path(cwd).iterdir()) == [system_path]
        assert system_path.read_text(encoding="utf-8") == "指示\n画像"
        assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
        assert "CLAUDE_CODE_USE_BEDROCK" not in env
        assert "CLAUDE_CODE_USE_VERTEX" not in env
        assert "CLAUDE_CODE_USE_FOUNDRY" not in env
        assert env["CLAUDECODE"] == "1"
        assert timeout == 12 and capture_output and encoding == "utf-8" and errors == "replace"
        assert input.endswith("\n") and len(input.splitlines()) == 1
        event = json.loads(input)
        assert event["type"] == "user" and event["message"]["role"] == "user"
        *images, text = event["message"]["content"]
        assert text == {"type": "text", "text": "画像を読む"}
        for image, kind, data in zip(images, ("jpeg", "png"), (JPEG, PNG), strict=True):
            assert image["type"] == "image"
            assert image["source"] == {
                "type": "base64", "media_type": f"image/{kind}", "data": base64.b64encode(data).decode("ascii"),
            }
        return completed(command, DIAGNOSTIC, [], {
            "type": "system", "subtype": "init", "apiKeySource": "none", "model": "actual",
        }, {"type": "result", "is_error": True}, claude_success())
    with (
        environment(
            BOOK_SCAN_CLAUDE_BIN="fake-claude", ANTHROPIC_API_KEY=SECRET,
            ANTHROPIC_AUTH_TOKEN="fixture-token", CLAUDECODE="1",
            CLAUDE_CODE_USE_BEDROCK="1", CLAUDE_CODE_USE_VERTEX="1", CLAUDE_CODE_USE_FOUNDRY="1",
        ),
        tempfile.TemporaryDirectory() as tmp,
        patch.object(llm.subprocess, "run", side_effect=run),
    ):
        log = Path(tmp) / "usage.jsonl"
        result = call(backend="claude-cli", system="指示\n画像", model="requested", effort="medium",
                      usage_path=log, page="0001L", timeout_s=12)
        assert result.data == DATA and result.raw == json.dumps(DATA, ensure_ascii=False)
        assert result.backend == "claude-cli" and result.model == "actual"
        assert result.usage == {"input_tokens": 2514, "output_tokens": 296}
        assert result.stop_reason == "end_turn"
        assert result.cost_usd == 0.0 and result.estimated_cost_usd == 0.00065
        line, = log.read_text(encoding="utf-8").splitlines()
        entry = json.loads(line)
        assert datetime.fromisoformat(entry.pop("time")).tzinfo is not None
        assert entry == {
            "stage": "rebuild", "page": "0001L", "backend": "claude-cli", "model": "actual", "effort": "medium",
            **result.usage, "cost_usd": 0.0, "estimated_cost_usd": 0.00065, "elapsed_s": result.elapsed_s,
            "stop_reason": "end_turn",
        }
        assert all(not directory.exists() for directory in directories)


def test_claude_errors():
    refusal = {"type": "assistant", "message": {"stop_reason": "refusal"}}
    with (
        environment(BOOK_SCAN_CLAUDE_BIN="fake-claude", BOOK_SCAN_CODEX_BIN="fake-codex",
                    OPENAI_API_KEY=SECRET),
        tempfile.TemporaryDirectory() as tmp,
        patch.object(llm.subprocess, "run") as run,
    ):
        log = Path(tmp) / "usage.jsonl"
        run.return_value = completed([], refusal, claude_success(structured_output=None, result=SECRET))
        with raises(llm.LlmRefused, "refusal") as caught:
            call(usage_path=log)
        assert caught[0].raw == "***" and caught[0].backend == "claude-cli"
        assert caught[0].stop_reason == "refusal" and caught[0].cost_usd == 0.00065
        assert caught[0].usage == {"input_tokens": 2514, "output_tokens": 296}
        line, = log.read_text(encoding="utf-8").splitlines()
        assert json.loads(line)["stop_reason"] == "refusal"
        assert run.call_count == 1

        run.return_value = completed([], claude_success(is_error=True, api_error_status=401, result=SECRET))
        with raises(llm.LlmUnavailable, llm.CLAUDE_LOGIN):
            call(backend="claude-cli")

        run.return_value = completed([], DIAGNOSTIC, code=2, stderr=DIAGNOSTIC + SECRET)
        with raises(llm.LlmError, "claude の実行に失敗しました（終了コード 2）"):
            call(backend="claude-cli", usage_path=log)

        run.side_effect = subprocess.TimeoutExpired("fake-claude", 1, stderr=DIAGNOSTIC)
        with raises(llm.LlmError, "claude の応答が時間内に返りませんでした") as caught:
            call(backend="claude-cli", timeout_s=1, usage_path=log)
        assert caught[0].usage == {"input_tokens": None, "output_tokens": None}
        assert caught[0].raw is None and caught[0].backend == "claude-cli"
        assert log.read_text(encoding="utf-8").splitlines() == [line]
        run.side_effect = None
        run.return_value = completed([], claude_success(is_error=True, api_error_status=429, result=DIAGNOSTIC))
        run.reset_mock()
        with raises(llm.LlmError, llm.RATE_LIMIT) as caught:
            call()
        run.assert_called_once()
        assert caught[0].raw is None


def test_codex_success_and_errors():
    def run(command, *, input, cwd, env, **kwargs):
        assert command[:3] == ["fake-codex", "exec", "--json"] and command[-1] == "-"
        assert command[command.index("-s") + 1] == "read-only"
        assert command[command.index("-C") + 1] == cwd
        assert "--ignore-user-config" in command and "--ephemeral" in command and "--ignore-rules" in command
        assert 'approval_policy="never"' in command
        assert "features.shell_tool=false" in command and 'web_search="disabled"' in command
        assert any(arg.startswith('developer_instructions="道具を使わず') for arg in command)
        assert 'model_reasoning_effort="medium"' in command
        assert command[command.index("-m") + 1] == "codex-fixture"
        assert input == "指示\n\n画像を読む"
        assert all(key not in env for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY"))
        images = [Path(command[i + 1]) for i, part in enumerate(command) if part == "-i"]
        assert [path.name for path in images] == ["image1.jpg", "image2.png"]
        assert [path.read_bytes() for path in images] == [JPEG, PNG]
        schema_path = Path(command[command.index("--output-schema") + 1])
        assert schema_path.parent == Path(cwd) and json.loads(schema_path.read_text(encoding="utf-8")) == SCHEMA
        last = Path(command[command.index("-o") + 1])
        last.write_text(json.dumps(DATA, ensure_ascii=False), encoding="utf-8")
        return completed(command, {"type": "item.completed", "item": {
            "type": "agent_message", "text": "無視する応答",
        }}, {"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 50}})
    with (
        environment(BOOK_SCAN_CODEX_BIN="fake-codex", BOOK_SCAN_CODEX_MODEL="codex-fixture",
                    OPENAI_API_KEY=SECRET, CODEX_API_KEY=SECRET, ANTHROPIC_API_KEY=SECRET),
        patch.object(llm.subprocess, "run", side_effect=run) as command,
    ):
        result = call(backend="codex-cli", system="指示", effort="medium", model="渡さないモデル")
        assert result.data == DATA and result.raw == json.dumps(DATA, ensure_ascii=False)
        assert result.backend == "codex-cli" and result.model == "codex-fixture"
        assert result.usage == {"input_tokens": 120, "output_tokens": 50}
        assert result.cost_usd == 0.0 and result.estimated_cost_usd is None and result.stop_reason == "end_turn"
        assert "渡さないモデル" not in command.call_args.args[0]
        assert not Path(command.call_args.kwargs["cwd"]).exists()

        del os.environ["BOOK_SCAN_CODEX_MODEL"]
        command.side_effect = None
        command.return_value = completed([], {"type": "item.completed", "item": {
            "type": "agent_message", "text": json.dumps(DATA),
        }})
        result = call(backend="codex-cli")
        assert result.model == "codex-default" and result.stop_reason is None
        assert "-m" not in command.call_args.args[0]
        for status, event, stderr, kind, reason in [
            (0, {"type": "turn.failed", "error": {"message": "usage limit"}}, DIAGNOSTIC,
             llm.LlmError, "codex の利用上限に達しました"),
            (1, {"type": "error", "message": "oauth"}, "429",
             llm.LlmError, "codex の利用上限に達しました"),
            (1, {"type": "error", "message": "OAuth"}, DIAGNOSTIC, llm.LlmUnavailable, llm.CODEX_LOGIN),
            (3, DIAGNOSTIC, SECRET, llm.LlmError, "codex の実行に失敗しました"),
            (0, {"type": "item.completed", "item": {"type": "agent_message", "text": "{"}}, "",
             llm.LlmError, llm.INVALID_JSON),
        ]:
            command.return_value = completed([], event, code=status, stderr=stderr)
            with raises(kind, reason):
                call(backend="codex-cli")


def test_api_arguments_schema_and_redaction():
    with environment(ANTHROPIC_API_KEY=SECRET), tempfile.TemporaryDirectory() as tmp:
        raw = ' {"text":"' + SECRET + '","blocks":[]}\n'
        reply = SimpleNamespace(content=[
            SimpleNamespace(type="thinking", thinking="思考"),
            SimpleNamespace(type="text", text=raw[:15]), {"type": "text", "text": raw[15:]},
        ], usage=SimpleNamespace(input_tokens=100, output_tokens=40), stop_reason="end_turn")
        client = SimpleNamespace(messages=SimpleNamespace(create=Mock(return_value=reply)))
        result = call(backend="api", api_client=client, model="api-fixture", system="指示",
                      effort="medium", max_output_tokens=8000, timeout_s=12)
        assert result.data == {"text": "***", "blocks": []} and result.raw == raw.replace(SECRET, "***")
        assert result.cost_usd == 0.00003
        client.messages.create.assert_called_once_with(
            model="api-fixture", max_tokens=8000, timeout=12, system="指示",
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {
                    "type": "base64", "media_type": f"image/{kind}", "data": base64.b64encode(image).decode("ascii"),
                }} for kind, image in (("jpeg", JPEG), ("png", PNG))
            ] + [{"type": "text", "text": "画像を読む"}]}],
        )
        log = Path(tmp) / "usage.jsonl"
        for invalid in (
            {"text": "文字列"},
            {**DATA, "other": 0},
            {**DATA, "blocks": [{"values": [True], "kind": "body"}]},
            {**DATA, "blocks": [{"values": [], "kind": "other"}]},
            {**DATA, "blocks": [{"values": "array", "kind": "body"}]},
        ):
            reply.content = [{"type": "text", "text": json.dumps(invalid)}]
            with raises(llm.LlmError, llm.INVALID_SCHEMA) as caught:
                call(backend="api", api_client=client, usage_path=log)
            assert caught[0].raw == reply.content[0]["text"]
            assert caught[0].usage == result.usage and caught[0].cost_usd == result.cost_usd
        assert "system" not in client.messages.create.call_args.kwargs
        assert "effort" not in client.messages.create.call_args.kwargs["output_config"]
        assert len(log.read_text(encoding="utf-8").splitlines()) == 5
        with raises(ValueError, "Haiku に送る画像は JPEG か PNG にしてください"):
            call(backend="api", api_client=client, images=[b"GIF"])
        assert client.messages.create.call_count == 6


def test_api_errors():
    request = object()
    with environment(), patch.object(llm.subprocess, "run") as run:
        client = SimpleNamespace(messages=SimpleNamespace(create=Mock()))
        for error, status, kind, reason in [
            (llm.anthropic.AuthenticationError, 401, llm.LlmUnavailable, "API キーが無効です"),
            (llm.anthropic.PermissionDeniedError, 403, llm.LlmUnavailable, "API キーが無効です"),
            (llm.anthropic.RateLimitError, 429, llm.LlmError, llm.RATE_LIMIT),
            (llm.anthropic.APIStatusError, 500, llm.LlmError, "Haiku の API が状態 500 を返しました"),
        ]:
            response = SimpleNamespace(status_code=status, request=request, headers={})
            client.messages.create.side_effect = error(SECRET + DIAGNOSTIC, response=response, body={})
            with raises(kind, reason):
                call(backend="api", api_client=client)
        client.messages.create.side_effect = llm.anthropic.APITimeoutError(request)
        with raises(llm.LlmError, "Haiku に接続できませんでした"):
            call(backend="api", api_client=client)
        run.assert_not_called()


if __name__ == "__main__":
    with patch.object(llm.subprocess, "run", side_effect=AssertionError("実際の CLI は呼ばない")):
        test_selection()
        test_auto_remembers_fallback()
        test_claude_success_and_usage()
        test_claude_errors()
        test_codex_success_and_errors()
        test_api_arguments_schema_and_redaction()
        test_api_errors()
