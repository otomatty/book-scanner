from __future__ import annotations

import http.client
import io
import urllib.request

import cv2
import numpy as np
import pytest

import bookinfo

# EAN-13 の符号化表（左: L と G、右: R）
L_CODE = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"]
G_CODE = ["0100111", "0110011", "0011011", "0100001", "0011101", "0111001", "0000101", "0010001", "0001001", "0010111"]
R_CODE = ["1110010", "1100110", "1101100", "1000010", "1011100", "1001110", "1010000", "1000100", "1001000", "1110100"]
PARITY = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]


def check_digit(first12: str) -> str:
    total = sum(int(ch) * (1 if index % 2 == 0 else 3) for index, ch in enumerate(first12))
    return str((10 - total % 10) % 10)


def barcode_image(code: str, module=4, height=160):
    bits = "101"
    for index, digit in enumerate(code[1:7]):
        bits += (L_CODE if PARITY[int(code[0])][index] == "L" else G_CODE)[int(digit)]
    bits += "01010"
    bits += "".join(R_CODE[int(digit)] for digit in code[7:])
    bits += "101"
    row = np.array([0 if bit == "1" else 255 for bit in bits], dtype=np.uint8).repeat(module)
    quiet = np.full(module * 12, 255, dtype=np.uint8)
    row = np.concatenate([quiet, row, quiet])
    image = np.tile(row, (height, 1))
    pad = np.full((height // 2, image.shape[1]), 255, dtype=np.uint8)
    gray = np.vstack([pad, image, pad])
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


ISBN = "978" + "4297130596"[:9]
ISBN = ISBN + check_digit(ISBN)


def test_check_digit_rules():
    assert bookinfo.is_book_isbn(ISBN)
    assert not bookinfo.is_book_isbn(ISBN[:-1] + str((int(ISBN[-1]) + 1) % 10))
    assert not bookinfo.is_book_isbn("192" + "0000000000")
    assert not bookinfo.is_book_isbn("abc")


def test_read_isbn_from_synthetic_barcode():
    assert bookinfo.read_isbn(barcode_image(ISBN)) == ISBN
    # 90 度回っていても読める。
    assert bookinfo.read_isbn(cv2.rotate(barcode_image(ISBN), cv2.ROTATE_90_CLOCKWISE)) == ISBN


def test_read_isbn_discards_non_isbn_barcode():
    other = "192" + "3045012345"[:9]
    other += check_digit(other)
    assert bookinfo.read_isbn(barcode_image(other)) is None
    assert bookinfo.read_isbn(np.full((100, 100, 3), 255, dtype=np.uint8)) is None
    assert bookinfo.read_isbn(None) is None


# 実物の応答（ISBN 9784873119038）から item 1 件分を抜き出したもの。
NDL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:openSearch="http://a9.com/-/spec/opensearchrss/1.0/" xmlns:dcndl="http://ndl.go.jp/dcndl/terms/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" version="2.0">
  <channel>
    <title>9784873119038 - 国立国会図書館サーチ OpenSearch</title>
    <openSearch:totalResults>1</openSearch:totalResults>
    <item>
      <title>Real World HTTP : 歴史とコードに学ぶインターネットとウェブ技術</title>
      <author>渋川, よしき,渋川よしき 著</author>
      <dc:title>Real World HTTP : 歴史とコードに学ぶインターネットとウェブ技術</dc:title>
      <dc:creator>渋川, よしき</dc:creator>
      <dcndl:edition>第2版</dcndl:edition>
      <dc:publisher>オライリー・ジャパン</dc:publisher>
      <dc:publisher>オーム社 (発売)</dc:publisher>
      <dcterms:issued>2020.4</dcterms:issued>
      <dc:extent>466p</dc:extent>
      <dc:identifier xsi:type="dcndl:ISBN">978-4-87311-903-8</dc:identifier>
    </item>
  </channel>
</rss>""".encode()


def test_parse_ndl():
    data = bookinfo.parse_ndl(NDL_XML, ISBN)
    assert data == {"title": "Real World HTTP : 歴史とコードに学ぶインターネットとウェブ技術",
                    "author": "渋川よしき", "publisher": "オライリー・ジャパン",
                    "total_pages": 466, "isbn": ISBN, "source": "ndl"}
    assert bookinfo.parse_ndl(b"<rss><channel></channel></rss>", ISBN) is None
    assert bookinfo.parse_ndl(b"not xml", ISBN) is None
    evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss><channel/></rss>'
    assert bookinfo.parse_ndl(evil, ISBN) is None
    # 有効な書誌を含む XML は、宣言がなければ書誌を返し、同じ XML に DTD を足すと None を返す。
    assert bookinfo.parse_ndl(NDL_XML, ISBN)["title"].startswith("Real World HTTP")
    declaration = b'<!DOCTYPE rss [<!ENTITY a "b">]>\n'
    with_dtd = NDL_XML.replace(b"<rss ", declaration + b"<rss ", 1)
    assert bookinfo.parse_ndl(with_dtd, ISBN) is None
    # ENTITY を含まない DTD（<!DOCTYPE rss>）だけでも拒否する。
    plain_dtd = NDL_XML.replace(b"<rss ", b"<!DOCTYPE rss>\n<rss ", 1)
    assert plain_dtd != NDL_XML
    assert bookinfo.parse_ndl(plain_dtd, ISBN) is None
    # 総ページ数の上限を超える値は使わない。
    huge = NDL_XML.replace(b"466p", b"10000000p")
    assert bookinfo.parse_ndl(huge, ISBN)["total_pages"] is None
    no_pages = NDL_XML.replace("466p".encode(), "21cm".encode())
    assert bookinfo.parse_ndl(no_pages, ISBN)["total_pages"] is None
    # 古い仕様の dcterms:extent も読む。
    old = NDL_XML.replace(b"dc:extent", b"dcterms:extent")
    assert bookinfo.parse_ndl(old, ISBN)["total_pages"] == 466


def test_parse_ndl_authors():
    western = NDL_XML.replace("<dc:creator>渋川, よしき</dc:creator>".encode(),
                              "<dc:creator>Knuth, Donald E.</dc:creator>"
                              "<dc:creator>山田, 太郎</dc:creator>".encode())
    # 欧文は「姓, 名」のまま残し、日本語は区切りを取る。複数は「、」でつなぐ。
    assert bookinfo.parse_ndl(western, ISBN)["author"] == "Knuth, Donald E.、山田太郎"
    mixed = NDL_XML.replace("渋川, よしき</dc:creator>".encode(), "渋川, Yoshiki</dc:creator>".encode())
    assert bookinfo.parse_ndl(mixed, ISBN)["author"] == "渋川, Yoshiki"


def test_lookup_ndl_uses_isbn_only(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append((request.full_url, request.get_header("User-agent"), timeout))
        return io.BytesIO(NDL_XML)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert bookinfo.lookup_ndl(ISBN)["title"].startswith("Real World HTTP")
    assert seen == [(f"{bookinfo.NDL_URL}?isbn={ISBN}", "book-scan", 10)]
    # 検査数字が違う ISBN は送らない。
    seen.clear()
    assert bookinfo.lookup_ndl("9784297130590") is None and not seen


def test_lookup_ndl_failures(monkeypatch):
    def broken(request, timeout=None):
        raise OSError("down")

    monkeypatch.setattr(urllib.request, "urlopen", broken)
    # 通信障害は「書誌なし」（None）と区別できるよう LookupFailed にする（Haiku には送らない）。
    with pytest.raises(bookinfo.LookupFailed):
        bookinfo.lookup_ndl(ISBN)

    # 応答の途中で切れても、LookupFailed にする。
    class Truncated:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            raise http.client.IncompleteRead(b"<rss>", 100)

    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: Truncated())
    with pytest.raises(bookinfo.LookupFailed):
        bookinfo.lookup_ndl(ISBN)
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda request, timeout=None: io.BytesIO(b"x" * (bookinfo.NDL_MAX_BYTES + 10)))
    assert bookinfo.lookup_ndl(ISBN) is None


def test_read_cover_uses_call_json(monkeypatch):
    import llm
    from types import SimpleNamespace

    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(data={"title": " 題 ", "author": "著", "publisher": "", "isbn": "",
                                     "confident": {"title": True, "author": False, "publisher": False}})

    monkeypatch.setattr(llm, "call_json", fake)
    data = bookinfo.read_cover(b"a", b"b", backend="api")
    assert data["title"] == "題" and data["confident"] == {"title": True, "author": False, "publisher": False}
    assert calls[0]["images"] == [b"a", b"b"] and calls[0]["purpose"] == "cover" and calls[0]["backend"] == "api"


def _run_python(code, **env):
    import os
    import subprocess
    import sys

    full = {key: value for key, value in os.environ.items() if key != "OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS"}
    full.update(env)
    scripts = os.path.dirname(os.path.abspath(__file__))
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                            env=full, cwd=scripts)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_import_sets_msmf_option_before_cv2():
    # cv2 を先に読むとカメラを開くのに数十秒かかるので、bookinfo を読む前は cv2 が無く、
    # cv2 が読み込まれた時点で環境変数が "0" になっていること。別のプロセスで確かめる。
    code = (
        "import os, sys\n"
        "assert 'cv2' not in sys.modules\n"
        "import bookinfo\n"
        "assert 'cv2' in sys.modules\n"
        "print(os.environ.get('OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS'))\n"
    )
    assert _run_python(code) == "0"
    # 利用者が値を決めていれば上書きしない。
    assert _run_python(code, OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS="1") == "1"
    # cv2 を読み込む import の前にある（cv2 を読む import の行より前で設定している）。
    source = open(bookinfo.__file__, encoding="utf-8").read()
    assert source.index("setdefault(") < source.index("\nimport cv2")
