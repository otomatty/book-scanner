# /// script
# requires-python = ">=3.11"
# dependencies = ["anthropic"]
# ///
"""ページ画像を送り、指定されたスキーマの JSON を受け取る。"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import anthropic

import cli

BACKENDS = ("auto", "api", "claude-cli", "codex-cli")
CLI_COMMANDS = {"claude-cli": ("BOOK_SCAN_CLAUDE_BIN", "claude"), "codex-cli": ("BOOK_SCAN_CODEX_BIN", "codex")}
NO_BACKEND = "Haiku を呼べる経路がありません（API キーがなく、claude と codex のコマンドも見つかりません）"
CLAUDE_LOGIN = "claude にログインしていません（claude を起動して /login でログインしてください）"
CODEX_LOGIN = "codex にログインしていません（codex login でログインしてください）"
RATE_LIMIT = "Haiku のレート制限"
INVALID_JSON = "Haiku の応答を JSON として読めませんでした"
INVALID_SCHEMA = "Haiku の応答がスキーマに合いませんでした"
SCHEMA_RETRIES = 1
MAX_SCHEMA_RETRIES = 5
LOGIN_WORDS = re.compile(r"login|authenticat|401|403|invalid api key|oauth", re.IGNORECASE)
CODEX_LIMIT_WORDS = re.compile(r"rate limit|usage limit|429", re.IGNORECASE)
SECRET_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")
CLAUDE_EXCLUDED_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


def _empty_usage() -> dict:
    return {"input_tokens": None, "output_tokens": None}


def _redact(text: str | None) -> str | None:
    if text is None:
        return None
    secrets = {os.environ[name] for name in SECRET_NAMES if os.environ.get(name)}
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


class LlmUnavailable(Exception):
    pass


class LlmError(Exception):
    def __init__(self, message: str):
        super().__init__(_redact(message))
        self.usage = _empty_usage()
        self.cost_usd: float | None = None
        self.estimated_cost_usd: float | None = None
        self.stop_reason: str | None = None
        self.raw: str | None = None
        self.backend: str | None = None
        self.elapsed_s = 0.0
        self.attempts = 0
        self.mismatch: str | None = None
        self.retryable = False


class LlmRefused(LlmError):
    pass


@dataclass
class LlmResult:
    data: dict
    backend: str
    model: str
    usage: dict
    cost_usd: float | None
    stop_reason: str | None
    raw: str = ""
    elapsed_s: float = 0.0
    estimated_cost_usd: float | None = None
    attempts: int = 1


@dataclass
class _Reply:
    model: str
    usage: dict = field(default_factory=_empty_usage)
    cost_usd: float | None = None
    stop_reason: str | None = None
    raw: str | None = None
    estimated_cost_usd: float | None = None
    error: LlmError | None = None


_unavailable: dict[str, str] = {}
_last_backend: str | None = None


def reset() -> None:
    global _last_backend
    _unavailable.clear()
    _last_backend = None


def add_llm_args(parser) -> None:
    parser.add_argument("--llm", choices=BACKENDS, help="Haiku の呼び出し経路（既定: BOOK_SCAN_LLM、なければ auto）")


def _selection(backend: str | None) -> str:
    cli.load_dotenv()
    selected = os.environ.get("BOOK_SCAN_LLM", "auto") if backend is None else backend
    if selected not in BACKENDS:
        raise LlmUnavailable(f"Haiku の呼び出し経路の指定が不正です（{_redact(selected)!r}）")
    return selected


def _executable(backend: str) -> str | None:
    env_name, command = CLI_COMMANDS[backend]
    binary = os.environ.get(env_name) or shutil.which(command)
    if binary and os.path.dirname(binary):
        return os.path.abspath(binary)
    return binary


def _candidates() -> list[str]:
    available = []
    for backend in BACKENDS[1:]:
        if backend in _unavailable:
            continue
        if backend == "api":
            if os.environ.get("ANTHROPIC_API_KEY", "").strip():
                available.append(backend)
        elif _executable(backend):
            available.append(backend)
    if _last_backend in available:
        available.remove(_last_backend)
        available.insert(0, _last_backend)
    return available


def _no_backend() -> LlmUnavailable:
    return LlmUnavailable(next(reversed(_unavailable.values())) if _unavailable else NO_BACKEND)


def resolve_backend(backend: str | None) -> str:
    selected = _selection(backend)
    if selected != "auto":
        return selected
    candidates = _candidates()
    if not candidates:
        raise _no_backend()
    return candidates[0]


def _image_type(image: bytes) -> str:
    if image.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if image.startswith(b"\x89PNG"):
        return "png"
    raise ValueError("Haiku に送る画像は JPEG か PNG にしてください")


def _content(prompt: str, images: list[bytes], image_types: list[str]) -> list[dict]:
    return [
        {"type": "image", "source": {
            "type": "base64", "media_type": f"image/{kind}", "data": base64.b64encode(image).decode("ascii"),
        }}
        for image, kind in zip(images, image_types, strict=True)
    ] + [{"type": "text", "text": prompt}]


def _get(value, name: str):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _tokens(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _usage(value) -> dict:
    return {name: _tokens(_get(value, name)) for name in _empty_usage()}


def cost_usd(input_tokens: int, output_tokens: int) -> float:
    return round((input_tokens * 0.10 + output_tokens * 0.50) / 1_000_000, 6)


def _response_text(response) -> str:
    parts = []
    for block in _get(response, "content") or []:
        text = _get(block, "text")
        if _get(block, "type") == "text" and isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _stop_error(stop_reason: str | None) -> LlmError | None:
    if stop_reason == "refusal":
        return LlmRefused("refusal")
    if stop_reason == "max_tokens":
        return LlmError("max_tokens")
    return None


def _api(content, schema, system, model, effort, max_output_tokens, timeout_s, api_client) -> _Reply:
    output_config = {"format": {"type": "json_schema", "schema": schema}}
    if effort is not None:
        output_config["effort"] = effort
    kwargs = {
        "model": model, "max_tokens": max_output_tokens, "timeout": timeout_s,
        "output_config": output_config, "messages": [{"role": "user", "content": content}],
    }
    if system is not None:
        kwargs["system"] = system
    try:
        if api_client is None:
            with anthropic.Anthropic() as client:
                response = client.messages.create(**kwargs)
        else:
            response = api_client.messages.create(**kwargs)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        raise LlmUnavailable("API キーが無効です") from None
    except anthropic.RateLimitError:
        raise LlmError(RATE_LIMIT) from None
    except anthropic.APIStatusError as exc:
        raise LlmError(f"Haiku の API が状態 {exc.status_code} を返しました") from None
    except anthropic.APIConnectionError:
        raise LlmError("Haiku に接続できませんでした") from None
    except anthropic.APIError:
        raise LlmError("Haiku の通信に失敗しました") from None

    usage = _usage(_get(response, "usage"))
    stop_reason = _get(response, "stop_reason")
    return _Reply(
        model, usage, cost_usd(usage["input_tokens"] or 0, usage["output_tokens"] or 0),
        stop_reason, _response_text(response), error=_stop_error(stop_reason),
    )


def _run_cli(command, stdin, directory, timeout_s, excluded_env, name) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key not in excluded_env}
    try:
        return subprocess.run(
            command, input=stdin, capture_output=True, timeout=timeout_s,
            encoding="utf-8", errors="replace", cwd=directory, env=env,
        )
    except subprocess.TimeoutExpired:
        raise LlmError(f"{name} の応答が時間内に返りませんでした") from None
    except OSError:
        raise LlmUnavailable(f"{name} を起動できませんでした") from None


def _events(stdout: str):
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _claude(binary, content, schema, system, model, effort, timeout_s) -> _Reply:
    command = [
        binary, "-p", "--model", model, "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--tools", "", "--json-schema", json.dumps(schema, ensure_ascii=False),
        "--no-session-persistence", "--setting-sources=", "--disable-slash-commands", "--strict-mcp-config",
    ]
    stdin = json.dumps({"type": "user", "message": {"role": "user", "content": content}}, ensure_ascii=False) + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        if system is not None:
            system_path = Path(tmp) / "system.txt"
            system_path.write_text(system, encoding="utf-8")
            command += ["--system-prompt-file", str(system_path)]
        if effort is not None:
            command += ["--effort", effort]
        process = _run_cli(command, stdin, tmp, timeout_s, CLAUDE_EXCLUDED_ENV, "claude")

    init, result = {}, None
    stops = set()
    for event in _events(process.stdout):
        match event.get("type"):
            case "system" if event.get("subtype") == "init":
                init = event
            case "assistant":
                stop = _get(event.get("message"), "stop_reason")
                if stop in ("refusal", "max_tokens"):
                    stops.add(stop)
            case "result":
                result = event
    if result is None:
        if process.returncode and any(LOGIN_WORDS.search(stream) for stream in (process.stdout, process.stderr)):
            raise LlmUnavailable(CLAUDE_LOGIN)
        raise LlmError(f"claude の実行に失敗しました（終了コード {process.returncode}）")

    raw = result.get("result")
    raw = raw if isinstance(raw, str) else None
    source = result.get("usage")
    usage = _usage(source)
    if usage["input_tokens"] is not None:
        for name in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            if isinstance(source, dict) and name in source:
                cached = _tokens(source[name])
                if cached is None:
                    usage["input_tokens"] = None
                    break
                usage["input_tokens"] += cached
    estimate = result.get("total_cost_usd")
    if type(estimate) not in (int, float) or not math.isfinite(estimate) or estimate < 0:
        estimate = None
    actual_model = init.get("model")
    reply = _Reply(
        actual_model if isinstance(actual_model, str) and actual_model else model, usage,
        0.0 if init.get("apiKeySource") == "none" else estimate,
        raw=raw, estimated_cost_usd=estimate,
    )
    if result.get("is_error"):
        status = str(result.get("api_error_status"))
        if status in ("401", "403") or (raw and LOGIN_WORDS.search(raw)):
            raise LlmUnavailable(CLAUDE_LOGIN)
        reply.raw = None
        subtype = result.get("subtype")
        if subtype not in ("error_during_execution", "error_max_turns", "error_max_budget_usd",
                           "error_max_structured_output_retries"):
            subtype = "不明"
        reply.error = LlmError(RATE_LIMIT if status == "429" else f"claude が失敗を返しました（{subtype}）")
    elif isinstance(result.get("structured_output"), dict):
        reply.raw = json.dumps(result["structured_output"], ensure_ascii=False)
        reply.stop_reason = "end_turn"
    elif stops:
        reply.stop_reason = "refusal" if "refusal" in stops else "max_tokens"
        reply.error = _stop_error(reply.stop_reason)
    else:
        reply.error = LlmError(INVALID_SCHEMA)
    return reply


def _codex(binary, prompt, images, image_types, schema, system, effort, timeout_s) -> _Reply:
    model = os.environ.get("BOOK_SCAN_CODEX_MODEL")
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        schema_path, last_message = directory / "schema.json", directory / "last-message.txt"
        schema_path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
        command = [
            binary, "exec", "--json", "--output-schema", str(schema_path), "-o", str(last_message),
            "-s", "read-only", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
            "-c", 'approval_policy="never"', "-c", "features.shell_tool=false", "-c", 'web_search="disabled"',
            "-c", 'developer_instructions="道具を使わず、渡された画像と文章だけで答える。"', "-C", tmp,
        ]
        for index, (image, kind) in enumerate(zip(images, image_types, strict=True), 1):
            image_path = directory / f"image{index}.{'jpg' if kind == 'jpeg' else kind}"
            image_path.write_bytes(image)
            command += ["-i", str(image_path)]
        if model:
            command += ["-m", model]
        if effort is not None:
            command += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
        stdin = system + "\n\n" + prompt if system is not None else prompt
        process = _run_cli(command + ["-"], stdin, tmp, timeout_s, SECRET_NAMES, "codex")
        try:
            raw = last_message.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            raw = None

    reply = _Reply(model or "codex-default", cost_usd=0.0, raw=raw)
    failed = bool(process.returncode)
    last_text = None
    for event in _events(process.stdout):
        match event.get("type"):
            case "turn.failed" | "error":
                failed = True
            case "turn.completed":
                reply.usage = _usage(event.get("usage"))
                reply.stop_reason = "end_turn"
            case "item.completed":
                item = event.get("item")
                if _get(item, "type") == "agent_message" and isinstance(_get(item, "text"), str):
                    last_text = item["text"]
    if reply.raw is None:
        reply.raw = last_text
    if failed:
        streams = (process.stdout, process.stderr)
        if any(CODEX_LIMIT_WORDS.search(stream) for stream in streams):
            reply.error = LlmError("codex の利用上限に達しました")
        elif any(LOGIN_WORDS.search(stream) for stream in streams):
            raise LlmUnavailable(CODEX_LOGIN)
        else:
            reply.error = LlmError("codex の実行に失敗しました")
    return reply


def _schema_mismatch(data, schema: dict, path: str = "$") -> str | None:
    kinds = {
        "object": dict, "array": list, "string": str, "boolean": bool,
        "integer": int, "number": (int, float), "null": type(None),
    }
    if "type" in schema:
        names = schema["type"]
        if isinstance(names, str):
            names = [names]
        if not any(type(data) in accepted if isinstance(accepted, tuple) else type(data) is accepted
                   for accepted in (kinds.get(name) for name in names)):
            return f"{path}: 型が {', '.join(names)} ではない"
    if type(data) is float and not math.isfinite(data):
        return f"{path}: 有限でない数値"
    if "enum" in schema and not any(type(data) is type(value) and data == value for value in schema["enum"]):
        return f"{path}: enum に無い値"
    if isinstance(data, dict):
        props = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in data:
                return f"{path}.{name}: 必須の項目が無い"
        if schema.get("additionalProperties") is False:
            extra = [name for name in data if name not in props]
            if extra:
                return f"{path}: 余分な項目 {', '.join(map(str, extra))}"
        for name, value in data.items():
            if name in props:
                mismatch = _schema_mismatch(value, props[name], f"{path}.{name}")
                if mismatch is not None:
                    return mismatch
    elif isinstance(data, list) and "items" in schema:
        for index, item in enumerate(data):
            mismatch = _schema_mismatch(item, schema["items"], f"{path}[{index}]")
            if mismatch is not None:
                return mismatch
    return None


def _save_rejected(usage_path: Path | None, backend, model, effort, purpose, page, attempt,
                   reason: str, mismatch: str | None, raw, stop_reason) -> str | None:
    if usage_path is None:
        return None
    now = datetime.now().astimezone()
    safe = lambda text: re.sub(r"[^\w.-]", "_", text)
    name = f"{now.strftime('%Y%m%dT%H%M%S%f')}_{safe(purpose)}_{safe(page) if page else '-'}_{attempt}.json"
    content = {
        "time": now.isoformat(timespec="seconds"), "stage": purpose, "page": page, "attempt": attempt,
        "backend": backend, "model": model, "effort": _redact(effort), "reason": reason,
        "mismatch": _redact(mismatch), "stop_reason": stop_reason, "raw": raw,
    }
    try:
        directory = usage_path.parent / "rejected"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(
            json.dumps(content, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8",
        )
    except (OSError, ValueError):
        return None
    return name


def _finish(reply, backend, schema, effort, purpose, page, elapsed, usage_path, attempt=1,
            validate=None) -> LlmResult:
    raw = _redact(reply.raw)
    model = _redact(reply.model)
    stop_reason = _redact(reply.stop_reason)

    error = reply.error
    mismatch = None
    data = None
    if error is None:
        try:
            data = json.loads(raw if raw is not None else "")
        except ValueError:
            error = LlmError(INVALID_JSON)
        else:
            if not isinstance(data, dict):
                mismatch = "$: 型が object ではない"
            else:
                mismatch = _schema_mismatch(data, schema)
                if mismatch is None and validate is not None:
                    mismatch = validate(data)
            if mismatch is not None:
                error = LlmError(INVALID_SCHEMA)
    elif str(error) == INVALID_SCHEMA:
        mismatch = "$: structured_output が返りませんでした"

    rejected = None
    if error is not None and str(error) in (INVALID_JSON, INVALID_SCHEMA) and not isinstance(error, LlmRefused):
        rejected = _save_rejected(
            usage_path, backend, model, effort, purpose, page, attempt, str(error), mismatch, raw, stop_reason,
        )
    if usage_path is not None and any(value is not None for value in reply.usage.values()):
        entry = {
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "stage": purpose, "page": page, "backend": backend, "model": model,
            "effort": _redact(effort), **reply.usage, "cost_usd": reply.cost_usd,
            "estimated_cost_usd": reply.estimated_cost_usd, "elapsed_s": elapsed, "stop_reason": stop_reason,
            "attempt": attempt,
        }
        if rejected is not None:
            entry["rejected"] = rejected
        with usage_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")

    if error is None:
        return LlmResult(
            data, backend, model, reply.usage, reply.cost_usd, stop_reason,
            raw, elapsed, reply.estimated_cost_usd,
        )
    error.usage = reply.usage
    error.cost_usd = reply.cost_usd
    error.estimated_cost_usd = reply.estimated_cost_usd
    error.stop_reason = stop_reason
    error.raw = raw
    error.mismatch = _redact(mismatch)
    error.retryable = str(error) == INVALID_SCHEMA and not isinstance(error, LlmRefused)
    raise error


def _sum(values: list):
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _schema_retries(value: int | None) -> int:
    if value is None:
        value = SCHEMA_RETRIES
        try:
            configured = int(os.environ.get("BOOK_SCAN_SCHEMA_RETRIES", "").strip())
        except ValueError:
            configured = -1
        if configured >= 0:
            value = configured
    return max(0, min(value, MAX_SCHEMA_RETRIES))


def call_json(*, prompt: str, images: list[bytes], schema: dict, system: str | None = None,
              purpose: str, backend: str | None = None, max_output_tokens: int = 4096,
              timeout_s: float = 180.0, model: str = "claude-haiku-5-5", effort: str | None = None,
              usage_path: Path | None = None, page: str | None = None, api_client=None,
              validate: Callable[[dict], str | None] | None = None,
              schema_retries: int | None = None) -> LlmResult:
    global _last_backend
    selected = _selection(backend)
    retries = _schema_retries(schema_retries)
    image_types = [_image_type(image) for image in images]
    candidates = _candidates() if selected == "auto" else [selected]
    for candidate in candidates:
        history: list[tuple] = []
        attempt = 0

        def totals(outcome):
            outcome.attempts = attempt
            outcome.usage = {name: _sum([entry[0][name] for entry in history]) for name in _empty_usage()}
            outcome.cost_usd = _sum([entry[1] for entry in history])
            outcome.elapsed_s = round(sum(entry[3] for entry in history), 3)
            outcome.estimated_cost_usd = _sum([entry[2] for entry in history])

        while True:
            attempt += 1
            started = time.perf_counter()
            try:
                if candidate == "api":
                    if api_client is None and not os.environ.get("ANTHROPIC_API_KEY", "").strip():
                        raise LlmUnavailable("API キーがありません")
                    reply = _api(
                        _content(prompt, images, image_types), schema, system, model, effort,
                        max_output_tokens, timeout_s, api_client,
                    )
                else:
                    binary = _executable(candidate)
                    if not binary:
                        raise LlmUnavailable(f"{CLI_COMMANDS[candidate][1]} のコマンドが見つかりません")
                    if candidate == "claude-cli":
                        reply = _claude(binary, _content(prompt, images, image_types), schema, system, model,
                                        effort, timeout_s)
                    else:
                        reply = _codex(binary, prompt, images, image_types, schema, system, effort, timeout_s)
                elapsed = round(time.perf_counter() - started, 3)
                result = _finish(reply, candidate, schema, effort, purpose, page, elapsed, usage_path,
                                 attempt, validate)
            except LlmUnavailable as exc:
                if selected != "auto":
                    raise
                _unavailable[candidate] = str(exc)
                break
            except LlmError as exc:
                exc.backend = candidate
                elapsed = round(time.perf_counter() - started, 3)
                history.append((exc.usage, exc.cost_usd, exc.estimated_cost_usd, elapsed))
                if exc.retryable and attempt <= retries:
                    continue
                totals(exc)
                raise
            else:
                history.append((result.usage, result.cost_usd, result.estimated_cost_usd, result.elapsed_s))
                totals(result)
                if selected == "auto":
                    _last_backend = candidate
                return result
    raise _no_backend()
