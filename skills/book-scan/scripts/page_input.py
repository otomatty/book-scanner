"""ページ画像と OCR 行から入力の識別子を作る。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

FALLBACK_IMAGE_VERSION = 2


def fallback_image_input(page_sha256: str) -> str:
    return f"{FALLBACK_IMAGE_VERSION}:{page_sha256}"


def pages_record_path(pdf: Path) -> Path:
    return pdf.with_suffix(".pages.json")


def is_vertical(value: object) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def _line_fields(line: dict) -> dict:
    return {key: line[key] for key in ("id", "text", "box")}


def _sha256(fields: list[dict]) -> str:
    serialized = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def layout_sha256(lines: list[dict]) -> str:
    return _sha256([_line_fields(line) for line in lines])


def html_input(page_sha256: str, lines: list[dict]) -> str:
    fields = [{**_line_fields(line), "vertical": is_vertical(line.get("vertical"))} for line in lines]
    return f"{page_sha256}:{_sha256(fields)}"


def page_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()
