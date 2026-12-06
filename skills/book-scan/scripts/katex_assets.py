"""KaTeX を検証してキャッシュし、本の HTML から使える場所に置く。"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import shutil
import tarfile
import tempfile
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from urllib.request import urlopen

VERSION = "0.16.22"
URL = f"https://registry.npmjs.org/katex/-/katex-{VERSION}.tgz"
INTEGRITY = "sha512-XCHRdUw4lf3SKBaJe4EvgqIuWwkPSo9XoeO8GjQW94Bp7TWv9hNhzZjZ+OH9yf1UmLygb7DIT5GSFQiyt16zYg=="
FONT_NAME = r"KaTeX_[A-Za-z0-9_-]+\.woff2"
FONT_PATH = re.compile(rf"fonts/{FONT_NAME}")
FILES = {
    "package/dist/katex.min.js": "katex.min.js",
    "package/dist/katex.min.css": "katex.min.css",
    "package/LICENSE": "LICENSE",
}


def cache_dir() -> Path:
    override = os.environ.get("BOOK_SCAN_CACHE")
    if override:
        root = Path(override).expanduser()
    elif os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "book-scan"
    else:
        root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "book-scan"
    return root / "katex" / VERSION


def _asset_paths(directory: Path) -> list[str]:
    """CSS が参照する WOFF2 まで揃っていれば、コピーするファイル名を返す。"""
    try:
        css = (directory / "katex.min.css").read_text(encoding="utf-8")
        fonts = sorted(set(FONT_PATH.findall(css)))
        names = [*FILES.values(), *fonts]
        if fonts and all((directory / name).is_file() and (directory / name).stat().st_size for name in names):
            return names
    except (OSError, UnicodeError):
        pass
    return []


def _download() -> bytes:
    with urlopen(URL, timeout=60) as response:
        return response.read()


def _extract(data: bytes, directory: Path) -> None:
    (directory / "fonts").mkdir()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            name = member.name
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name or member.issym() or member.islnk():
                raise ValueError("KaTeX のアーカイブに不正な項目があります")
            relative = FILES.get(name)
            if relative is None and name.startswith("package/dist/"):
                font = name.removeprefix("package/dist/")
                if FONT_PATH.fullmatch(font):
                    relative = font
            if relative is None:
                continue
            if not member.isfile():
                raise ValueError("KaTeX のアーカイブに不正なファイルがあります")
            with archive.extractfile(member) as source, (directory / relative).open("xb") as target:
                shutil.copyfileobj(source, target)


def _ensure_cache(directory: Path) -> tuple[list[str], str | None]:
    names = _asset_paths(directory)
    if names:
        return names, None
    try:
        data = _download()
    except (OSError, HTTPException):
        return [], "npm レジストリからダウンロードできませんでした"
    digest = base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")
    if f"sha512-{digest}" != INTEGRITY:
        return [], "SHA-512 の照合に失敗しました"
    try:
        directory.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
            staging = Path(temp) / VERSION
            staging.mkdir()
            _extract(data, staging)
            names = _asset_paths(staging)
            if not names:
                return [], "アーカイブに必要なファイルが揃っていません"
            try:
                # 取得中に別の処理がキャッシュを置いた場合はそちらを使う。
                existing = _asset_paths(directory)
                if existing:
                    return existing, None
                if directory.exists():
                    directory.replace(Path(temp) / "previous")
                staging.replace(directory)
            except OSError:
                existing = _asset_paths(directory)
                if existing:
                    return existing, None
                raise
    except (OSError, EOFError, ValueError, tarfile.TarError):
        return [], "KaTeX のファイルをキャッシュに保存できませんでした"
    return names, None


def install_for_book(book: Path) -> str | None:
    """使用できなければ、パスを含まない警告用の理由を返す。"""
    try:
        target = book / "katex"
        fonts = target / "fonts"
        if not target.is_symlink() and not fonts.is_symlink() and _asset_paths(target):
            return None
        directory = cache_dir()
        names, error = _ensure_cache(directory)
        if error is not None:
            return error
        if target.is_symlink() or fonts.is_symlink():
            return "本のフォルダに KaTeX を保存できませんでした"
        fonts.mkdir(parents=True, exist_ok=True)
        for name in names:
            contents = (directory / name).read_bytes()
            path = target / name
            if not path.is_symlink() and path.is_file() and path.read_bytes() == contents:
                continue
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                temp = Path(handle.name)
            try:
                temp.write_bytes(contents)
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
    except (OSError, RuntimeError):
        return "本のフォルダに KaTeX を保存できませんでした"
    return None
