# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""表紙・裏表紙の画像から、本の書誌（書名、著者、出版社、ページ数）を得る。

NDL サーチの OpenSearch API について（2026-12-07 に実物の応答で確かめた）:
- 窓口は https://ndlsearch.ndl.go.jp/api/opensearch?isbn=9784873119038（キー不要、応答は RSS 2.0 の XML）。
- 1 冊が item 1 つで、dc:title（書名）、dc:creator（著者。「姓, 名」の形）、dc:publisher（複数あり得る）、
  dc:extent（ページ数。「466p」）が入る。名前空間は dc が purl.org/dc/elements/1.1/。
  古い仕様の dcterms:extent も、dc:extent がなければ見る。
外部に送るのは ISBN だけ。
"""
from __future__ import annotations

import http.client
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_TOTAL_PAGES = 5000  # 総ページ数の上限（紙の本として十分。これを超える値は信用しない）

# MSMF で開くのに数十秒かかるのを避ける（cv2 の import より前に必要。capture.py と同じ）
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")

import cv2  # noqa: E402
import numpy as np  # noqa: E402

NDL_URL = "https://ndlsearch.ndl.go.jp/api/opensearch"
NDL_MAX_BYTES = 2 * 1024 * 1024
USER_AGENT = "book-scan"
NS = {
    "dc": "http://purl.org/dc/elements/1.1/",
    "dcterms": "http://purl.org/dc/terms/",
}
COVER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "author", "publisher", "isbn", "confident"],
    "properties": {
        "title": {"type": "string"},
        "author": {"type": "string"},
        "publisher": {"type": "string"},
        "isbn": {"type": "string"},
        "confident": {
            "type": "object",
            "additionalProperties": False,
            "required": ["title", "author", "publisher"],
            "properties": {
                "title": {"type": "boolean"}, "author": {"type": "boolean"},
                "publisher": {"type": "boolean"},
            },
        },
    },
}
COVER_SYSTEM = "あなたは本の表紙と裏表紙から書誌を読み取る担当です。画像に写っている文字だけを読み取ってください。"
COVER_PROMPT = (
    "1 枚目は本の表紙、2 枚目は裏表紙です。書名、著者、出版社を書き写してください。"
    "副題があれば書名に含めてください。ISBN（978 または 979 で始まる 13 桁）が見えれば isbn に書き、"
    "なければ空文字にしてください。読めない項目は空文字にし、推測しないでください。"
    "confident は、項目をはっきり読み取れたときだけ true にしてください。"
)


def is_book_isbn(text: str) -> bool:
    """EAN-13 の検査数字が合い、978/979 で始まる。"""
    if not re.fullmatch(r"97[89][0-9]{10}", text):
        return False
    total = sum(int(ch) * (1 if index % 2 == 0 else 3) for index, ch in enumerate(text[:12]))
    return (10 - total % 10) % 10 == int(text[12])


def _detector():
    barcode = getattr(cv2, "barcode", None)
    if barcode is not None and hasattr(barcode, "BarcodeDetector"):
        return barcode.BarcodeDetector()
    return cv2.barcode_BarcodeDetector()


def _decode(detector, image) -> list[str]:
    try:
        result = detector.detectAndDecodeWithType(image)
    except cv2.error:
        return []
    # 戻り値は (ok, 文字列, 種類, 点) で、版によって ok がないこともある。
    if len(result) == 4:
        texts = result[1] if result[0] else ()
    else:
        texts = result[0]
    if isinstance(texts, str):
        texts = [texts]
    return [text for text in (texts or ()) if isinstance(text, str)]


def read_isbn(image_bgr) -> str | None:
    """画像のバーコードから ISBN（978/979 の EAN-13）を読む。読めなければ None。"""
    if image_bgr is None or image_bgr.size == 0:
        return None
    try:
        detector = _detector()
    except (AttributeError, cv2.error):
        return None
    height, width = image_bgr.shape[:2]
    for scale in (1.0, 0.5, 0.35):
        if scale == 1.0:
            base = image_bgr
        else:
            base = cv2.resize(image_bgr, (max(1, round(width * scale)), max(1, round(height * scale))),
                              interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(base, cv2.COLOR_BGR2GRAY) if base.ndim == 3 else base
        for variant in (base, gray):
            for turns in (None, cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_180, cv2.ROTATE_90_COUNTERCLOCKWISE):
                image = variant if turns is None else cv2.rotate(variant, turns)
                for text in _decode(detector, image):
                    if is_book_isbn(text):
                        return text
    return None


def _text(node, path: str) -> str:
    found = node.find(path, NS)
    return " ".join((found.text or "").split()) if found is not None else ""


JAPANESE = re.compile(r"[぀-ヿ㐀-鿿]")


def _author(name: str) -> str:
    """「姓, 名」を、日本語なら「姓名」に、欧文ならそのままにする。"""
    if "," in name:
        last, _, first = (part.strip() for part in name.partition(","))
        if JAPANESE.search(last) and JAPANESE.search(first):
            return last + first
    return name


def parse_ndl(body: bytes, isbn: str) -> dict | None:
    """NDL サーチの応答（RSS 2.0）から最初の本の書誌を取る。見つからなければ None。"""
    # DTD（外部実体の宣言を含む）を持つ応答は読まない。
    if b"<!DOCTYPE" in body[:4096].upper() or b"<!ENTITY" in body.upper():
        return None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    for item in root.iter("item"):
        title = _text(item, "dc:title")
        if not title:
            continue
        authors = [" ".join((node.text or "").split()) for node in item.findall("dc:creator", NS)]
        authors = [_author(name) for name in authors if name]
        match = re.search(r"([0-9]+)\s*p", _text(item, "dc:extent") or _text(item, "dcterms:extent"))
        pages = int(match.group(1)) if match else None
        return {
            "title": title, "author": "、".join(authors), "publisher": _text(item, "dc:publisher"),
            "total_pages": pages if pages and 1 <= pages <= MAX_TOTAL_PAGES else None, "isbn": isbn, "source": "ndl",
        }
    return None


class LookupFailed(Exception):
    """NDL サーチにつながらなかった（通信障害）。書誌が見つからなかったこと（None）とは区別する。"""


def lookup_ndl(isbn: str, *, timeout: float = 10) -> dict | None:
    """ISBN で NDL サーチを引く。見つからないとき、応答を受け付けないときは None。

    通信に失敗したとき（接続・読み取りの失敗）は LookupFailed を上げる。"""
    if not is_book_isbn(isbn):
        return None
    url = f"{NDL_URL}?{urllib.parse.urlencode({'isbn': isbn})}"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(NDL_MAX_BYTES + 1)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise LookupFailed(type(exc).__name__) from None
    if len(body) > NDL_MAX_BYTES:
        return None
    return parse_ndl(body, isbn)


def read_cover(front_jpeg: bytes, back_jpeg: bytes, *, backend: str | None = None,
               usage_path: Path | None = None) -> dict:
    """表紙と裏表紙の画像から、Haiku に書名・著者・出版社を読ませる。

    {"title", "author", "publisher", "isbn", "confident": {項目: bool}} を返す。"""
    import llm

    result = llm.call_json(
        prompt=COVER_PROMPT, images=[front_jpeg, back_jpeg], schema=COVER_SCHEMA, system=COVER_SYSTEM,
        purpose="cover", backend=backend, effort="low", max_output_tokens=1024, timeout_s=90.0,
        usage_path=usage_path,
    )
    data = result.data
    confident = data.get("confident") if isinstance(data.get("confident"), dict) else {}
    return {
        **{key: str(data.get(key) or "").strip() for key in ("title", "author", "publisher", "isbn")},
        "confident": {key: confident.get(key) is True for key in ("title", "author", "publisher")},
    }


def decode_image(data: bytes):
    array = np.frombuffer(data, dtype=np.uint8)
    return cv2.imdecode(array, cv2.IMREAD_COLOR) if array.size else None
