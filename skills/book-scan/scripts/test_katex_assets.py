import base64
import hashlib
import io
import tarfile
from unittest.mock import Mock

import pytest

import katex_assets


ASSETS = {
    "package/dist/katex.min.js": b"/* KaTeX */",
    "package/dist/katex.min.css": b"@font-face{src:url(fonts/KaTeX_Main-Regular.woff2)}",
    "package/dist/fonts/KaTeX_Main-Regular.woff2": b"font",
    "package/LICENSE": b"MIT",
}


def mock_tarball(monkeypatch, *, extra=None, link=None, matches=True):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data in {**ASSETS, **(extra or {})}.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        if link is not None:
            member = tarfile.TarInfo(link)
            member.type = tarfile.SYMTYPE
            member.linkname = "katex.min.js"
            archive.addfile(member)
    tarball = output.getvalue()
    if matches:
        digest = base64.b64encode(hashlib.sha512(tarball).digest()).decode("ascii")
        monkeypatch.setattr(katex_assets, "INTEGRITY", f"sha512-{digest}")
    fetch = Mock(side_effect=lambda *_args, **_kwargs: io.BytesIO(tarball))
    monkeypatch.setattr(katex_assets, "urlopen", fetch)
    return fetch


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOK_SCAN_CACHE", str(tmp_path / "cache"))
    return tmp_path / "book", tmp_path / "cache" / "katex" / "0.16.22"


def test_integrity_mismatch_writes_nothing(paths, monkeypatch):
    book, cache = paths
    fetch = mock_tarball(monkeypatch, matches=False)
    assert "SHA-512" in katex_assets.install_for_book(book)
    assert not cache.parent.parent.exists()
    assert not book.exists()
    fetch.assert_called_once_with("https://registry.npmjs.org/katex/-/katex-0.16.22.tgz", timeout=60)


def test_only_allowed_assets_are_written_and_reused(paths, monkeypatch):
    book, cache = paths
    fetch = mock_tarball(monkeypatch, extra={
        "package/package.json": b"unused",
        "package/dist/fonts/KaTeX_Main-Regular.woff": b"unused",
        "package/dist/fonts/KaTeX_Main-Regular.ttf": b"unused",
        "package/dist/fonts/Other.woff2": b"unused",
    })
    expected = {name.removeprefix("package/").removeprefix("dist/"): data for name, data in ASSETS.items()}
    assert katex_assets.install_for_book(book) is None
    for directory in (cache, book / "katex"):
        assert {path.relative_to(directory).as_posix(): path.read_bytes()
                for path in directory.rglob("*") if path.is_file()} == expected
    script = book / "katex" / "katex.min.js"
    original_mtime = script.stat().st_mtime_ns
    assert katex_assets.install_for_book(book) is None
    assert katex_assets.install_for_book(book.with_name("another-book")) is None
    assert script.stat().st_mtime_ns == original_mtime
    fetch.assert_called_once()

    # 本とキャッシュで CSS に載っているフォントが欠けていれば、取得して置き直す。
    (book / "katex" / "fonts" / "KaTeX_Main-Regular.woff2").unlink()
    (cache / "fonts" / "KaTeX_Main-Regular.woff2").unlink()
    assert katex_assets.install_for_book(book) is None
    assert fetch.call_count == 2
    assert (cache / "fonts" / "KaTeX_Main-Regular.woff2").read_bytes() == b"font"
    assert (book / "katex" / "fonts" / "KaTeX_Main-Regular.woff2").read_bytes() == b"font"


@pytest.mark.parametrize("font_present", [True, False], ids=["complete", "missing-font"])
def test_download_only_when_book_assets_are_incomplete(paths, monkeypatch, font_present):
    book, _ = paths
    for name, data in ASSETS.items():
        relative = name.removeprefix("package/").removeprefix("dist/")
        if not font_present and relative.startswith("fonts/"):
            continue
        path = book / "katex" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    download = Mock(side_effect=OSError("offline"))
    cache_dir = Mock(wraps=katex_assets.cache_dir)
    ensure_cache = Mock(wraps=katex_assets._ensure_cache)
    monkeypatch.setattr(katex_assets, "_download", download)
    monkeypatch.setattr(katex_assets, "cache_dir", cache_dir)
    monkeypatch.setattr(katex_assets, "_ensure_cache", ensure_cache)

    error = katex_assets.install_for_book(book)

    if font_present:
        assert error is None
        cache_dir.assert_not_called()
        ensure_cache.assert_not_called()
        download.assert_not_called()
    else:
        download.assert_called_once_with()
        assert error == "npm レジストリからダウンロードできませんでした"


@pytest.mark.parametrize("extra,link", [
    ({"package/dist/fonts/../katex.min.js": b"unexpected"}, None),
    ({"/package/dist/katex.min.js": b"unexpected"}, None),
    (None, "package/dist/fonts/KaTeX_Other.woff2"),
])
def test_unsafe_members_leave_no_cache(paths, monkeypatch, extra, link):
    book, cache = paths
    mock_tarball(monkeypatch, extra=extra, link=link)
    assert katex_assets.install_for_book(book) is not None
    assert list(cache.parent.iterdir()) == []
    assert not book.exists()
