# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "anthropic",
# ]
# ///
"""撮影ごとのノンブルを保存し、本のページ順と抜けを計算する。"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import cli

LEDGER_FILE = "ledger.json"
MISSING_MAX_PAGES = 2
_REBUILT_NOTICE = "ledger.json が壊れていたため作り直しました（撮影時の読み取りは失われました）"
SOURCES = ("capture", "ocr", "haiku")
_SOURCE_PRIORITY = {"ocr": 0, "capture": 1, "haiku": 2}
_SIDES = ("", "L", "R")
_SERIES = ("roman", "arabic")
_SHOT_RE = re.compile(r"[0-9]{4}")
_DECORATION = r"(?:\s|[-–—−―~·.:/|()\[\]【】〈〉<>]|p\.|頁|ページ)*"
_NUMBER_RE = re.compile(rf"{_DECORATION}(\d+|(?a:[ivxlcdm]+)){_DECORATION}", re.IGNORECASE)
_ROMAN_DIGITS = (
    (1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
    (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
)
_ROMAN_VALUES = {digit: value for value, digit in _ROMAN_DIGITS if len(digit) == 1}
_LOCKS: dict[Path, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_LOCK_WAIT = 10.0
_RETRY_INTERVAL = 0.05


def _roman(number: int) -> str:
    parts = []
    for value, digit in _ROMAN_DIGITS:
        count, number = divmod(number, value)
        parts.append(digit * count)
    return "".join(parts)


def _label(number: int, numbering: str) -> str:
    return _roman(number) if numbering == "roman" else str(number)


def parse_page_number(text: str) -> tuple[int, str] | None:
    """飾りを外し、アラビア数字か正しい表記のローマ数字を読む。"""
    match = _NUMBER_RE.fullmatch(unicodedata.normalize("NFKC", text))
    if match is None:
        return None
    value = match[1].lower()
    if value.isdecimal():
        digits = "".join(str(unicodedata.decimal(digit)) for digit in value).lstrip("0")
        return (int(digits), "arabic") if 1 <= len(digits) <= 4 else None
    if len(value) > 15:
        return None
    digits = [_ROMAN_VALUES[digit] for digit in value]
    number = sum(-digit if digit < following else digit for digit, following in zip(digits, digits[1:] + [0]))
    return (number, "roman") if 1 <= number <= 4000 and _roman(number) == value else None


def _now(*, timespec: str = "seconds") -> str:
    return datetime.now().astimezone().isoformat(timespec=timespec)


def make_reading(
    status: str, *, text: str = "", confidence: float = 0.0, position: str | None = None,
    reason: str | None = None, at: str | None = None,
) -> dict:
    """読み取りを記録する。解釈できない番号は番号なしとする。"""
    parsed = parse_page_number(text) if status == "ok" else None
    if status == "ok" and parsed is None:
        status = "none"
    number, numbering = parsed or (None, None)
    reading = {
        "status": status, "text": text, "value": number, "numbering": numbering,
        "confidence": confidence, "position": position, "at": _now() if at is None else at,
    }
    if status == "failed":
        reading["reason"] = reason or "ページ番号を読み取れませんでした"
    if not _valid_reading(reading):
        raise ValueError("ページ番号の読み取り記録が正しくありません")
    return reading


def _valid_shot(shot: object) -> bool:
    return isinstance(shot, str) and _SHOT_RE.fullmatch(shot) is not None


def _valid_reading(reading: object) -> bool:
    if not isinstance(reading, dict):
        return False
    confidence = reading.get("confidence")
    if (
        reading.get("status") not in ("ok", "none", "failed")
        or not isinstance(reading.get("text"), str)
        or type(confidence) not in (int, float) or not 0 <= confidence <= 1
        or reading.get("position") not in (None, "top", "bottom")
        or not isinstance(reading.get("at"), str)
    ):
        return False
    value, numbering = reading.get("value"), reading.get("numbering")
    if reading["status"] == "ok":
        return (
            type(value) is int and numbering in _SERIES
            and 1 <= value <= (4000 if numbering == "roman" else 9999)
        )
    if reading["status"] == "failed" and not isinstance(reading.get("reason"), str):
        return False
    return value is None and numbering is None


def _valid_readings(readings: object) -> bool:
    return isinstance(readings, dict) and all(
        source in SOURCES and _valid_reading(reading) for source, reading in readings.items()
    )


def _valid_record(record: object) -> bool:
    if (
        not isinstance(record, dict) or not isinstance(record.get("added_at"), str)
        or not isinstance(record.get("sides"), dict) or not isinstance(record.get("retakes"), list)
        or (record.get("after") is not None and not _valid_shot(record["after"]))
        or (record.get("session") is not None and not isinstance(record["session"], str))
    ):
        return False
    return all(
        side in _SIDES and isinstance(entry, dict) and _valid_readings(entry.get("readings"))
        for side, entry in record["sides"].items()
    ) and all(
        isinstance(retake, dict) and isinstance(retake.get("at"), str)
        and isinstance(retake.get("readings"), dict)
        and all(side in _SIDES and _valid_readings(readings) for side, readings in retake["readings"].items())
        for retake in record["retakes"]
    )


def _empty_ledger(book_dir: Path) -> dict:
    return {"version": 1, "book": book_dir.name, "updated_at": None, "shots": {}}


def _valid_visit(visit: object) -> bool:
    return (
        isinstance(visit, dict) and _valid_shot(visit.get("shot")) and _valid_shot(visit.get("latest"))
        and isinstance(visit.get("at"), str) and "session" in visit
        and (visit["session"] is None or isinstance(visit["session"], str))
    )


def _read(book_dir: Path) -> dict:
    try:
        data = json.loads((book_dir / LEDGER_FILE).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return _empty_ledger(book_dir)
    except (ValueError, RecursionError) as exc:
        raise ValueError("ledger.json が壊れています") from exc
    if (
        not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
        or not isinstance(data.get("book"), str) or not isinstance(data.get("updated_at"), str)
        or not isinstance(data.get("shots"), dict)
        or not all(_valid_shot(shot) and _valid_record(record) for shot, record in data["shots"].items())
        or ("visit" in data and not _valid_visit(data["visit"]))
    ):
        raise ValueError("ledger.json の記録形式が正しくありません")
    return data


def load(book_dir: Path) -> dict:
    """台帳を読み、保存された計算結果を作り直す。"""
    data = _read(book_dir)
    data["derived"] = derive(data)
    return data


def _number_parity(number: int) -> str:
    return "odd" if number % 2 else "even"


def _choose(readings: dict, parity: str | None = None) -> tuple[int, str, str, float, bool] | None:
    """同じ系列・番号の信頼度を合計して読みを選ぶ。"""
    totals: dict[tuple[int, str], Decimal] = defaultdict(Decimal)
    best: dict[tuple[int, str], tuple[Decimal, str]] = {}
    priority: dict[tuple[int, str], int] = {}
    suspect_keys = set()
    for source in SOURCES:
        reading = readings.get(source)
        if reading is None or reading["status"] != "ok":
            continue
        number, numbering = key = (reading["value"], reading["numbering"])
        confidence = Decimal(str(reading["confidence"]))
        if numbering == "arabic" and parity is not None and _number_parity(number) != parity:
            suspect_keys.add(key)
        totals[key] += confidence
        priority[key] = max(priority.get(key, -1), _SOURCE_PRIORITY[source])
        previous = best.get(key)
        if previous is None or (confidence, _SOURCE_PRIORITY[source]) > (previous[0], _SOURCE_PRIORITY[previous[1]]):
            best[key] = confidence, source
    if not totals:
        return None
    number, numbering = key = max(totals, key=lambda key: (key not in suspect_keys, totals[key], priority[key]))
    confidence, source = best[key]
    return number, numbering, source, float(confidence), key in suspect_keys


def _direction_and_parity(selected: dict) -> tuple[str, dict[str, str | None]]:
    votes: Counter[int] = Counter()
    counts: dict[str, Counter[str]] = {side: Counter() for side in ("L", "R")}
    for sides in selected.values():
        left, right = sides.get("L"), sides.get("R")
        if left and right and left[1] == right[1]:
            votes[right[0] - left[0]] += 1
        for side, reading in sides.items():
            if side in counts and reading and reading[1] == "arabic":
                counts[side][_number_parity(reading[0])] += 1
    parity: dict[str, str | None] = dict.fromkeys(counts)
    for side, count in counts.items():
        if count.total() >= 3:
            value, votes_for_value = count.most_common(1)[0]
            if votes_for_value * 5 >= count.total() * 4:
                parity[side] = value
    return ("rtl" if votes[-1] > votes[1] else "ltr"), parity


def _make_pages(shots: dict) -> tuple[dict[str, list[dict]], str, dict[str, str | None], set[str]]:
    selected = {
        shot: {side: _choose(entry["readings"]) for side, entry in record["sides"].items()}
        for shot, record in shots.items()
    }
    direction, parity = _direction_and_parity(selected)
    side_order = ("", "R", "L") if direction == "rtl" else _SIDES
    pages = {}
    unnumbered = set()
    for shot, record in shots.items():
        rows = pages[shot] = []
        for side in side_order:
            if side not in record["sides"]:
                continue
            readings = record["sides"][side]["readings"]
            read = _choose(readings, parity.get(side))
            number, numbering, source, confidence, suspect = read or (None, None, None, 0.0, False)
            page = shot + side
            if read is None and any(reading["status"] == "none" for reading in readings.values()):
                unnumbered.add(page)
            rows.append({
                "page": page, "shot": shot, "side": side, "position": None, "number": number,
                "numbering": numbering, "label": None if number is None else _label(number, numbering),
                "source": source, "confidence": confidence, "inferred": False, "suspect": suspect,
            })
    return pages, direction, parity, unnumbered


def _outliers(pages: list[dict]) -> set[str]:
    """前後が連続する番号から外れた中央のページを探す。"""
    counts = Counter((page["numbering"], page["number"]) for page in pages if not page["suspect"])
    return {
        middle["page"] for first, middle, last in zip(pages, pages[1:], pages[2:])
        if first["numbering"] == middle["numbering"] == last["numbering"] is not None
        and not (first["suspect"] or middle["suspect"] or last["suspect"])
        and last["number"] == first["number"] + 2 and middle["number"] != first["number"] + 1
        and counts[middle["numbering"], middle["number"]] == 1
    }


def _reaches(parents: dict[str, str], start: str, target: str) -> bool:
    while start != target and start in parents:
        start = parents[start]
    return start == target


def _placed_shots(shots: dict, keys: dict[str, tuple[str, int]]) -> tuple[list[str], dict[str, list[str]]]:
    """明示された置き場所を先に反映し、番号なしの撮影を親に結びつける。"""
    parents: dict[str, str] = {}
    children: dict[str, list[str]] = defaultdict(list)
    for shot in sorted(shots):
        after = shots[shot].get("after")
        if after in shots:
            if _reaches(parents, after, shot):
                raise ValueError("撮影の置き場所が循環しています")
            parents[shot] = after
            children[after].append(shot)
    previous = None
    for shot in sorted(shots):
        if (
            shot not in parents and shot not in keys and previous is not None
            and (shot not in children or not _reaches(parents, previous, shot))
        ):
            parents[shot] = previous
            children[previous].append(shot)
        previous = shot
    return sorted(shots.keys() - parents.keys()), children


def _move_added_shots(order: list[str], keys: dict[str, tuple[str, int]]) -> None:
    """番号が逆戻りした撮影を、前後の番号が示す区間に入れる。"""
    counts = Counter(keys[shot] for shot in order if shot in keys)
    anchors: dict[str, list[tuple[int, str]]] = defaultdict(list)
    added = []
    for shot in order:
        if shot not in keys:
            continue
        numbering, number = keys[shot]
        series = anchors[numbering]
        if not series or number >= series[-1][0]:
            series.append((number, shot))
        elif counts[numbering, number] == 1:
            added.append(shot)

    # 挿入した撮影も、次の撮り足しの位置を決める目印にする。
    for shot in added:
        numbering, number = keys[shot]
        series = anchors[numbering]
        index = bisect_right(series, number, key=lambda anchor: anchor[0])
        before = series[index][1]
        order.remove(shot)
        order.insert(order.index(before), shot)
        series.insert(index, (number, shot))


def _order_shots(shots: dict, by_shot: dict[str, list[dict]]) -> list[str]:
    """撮影を本の順に並べる（ページの行がない撮影も含む）。"""
    # 並べ替えで読み誤りの前後が崩れると、連続した番号の根拠が失われる。
    capture_order = [page for shot in sorted(shots) for page in by_shot[shot]]
    outliers = _outliers(capture_order)
    keys = {}
    for shot, pages in by_shot.items():
        for page in pages:
            if page["number"] is not None and not page["suspect"] and page["page"] not in outliers:
                keys[shot] = page["numbering"], page["number"]
                break
    roots, children = _placed_shots(shots, keys)
    ranks = {None: 0, "roman": 1, "arabic": 2}
    roots.sort(key=lambda shot: ranks[keys[shot][0] if shot in keys else None])
    _move_added_shots(roots, keys)
    stack = roots[::-1]
    order = []
    while stack:
        shot = stack.pop()
        order.append(shot)
        stack.extend(reversed(children.get(shot, ())))
    return order


def shot_order(shots: dict) -> list[str]:
    """台帳の撮影（ledger["shots"]）を本の順に並べる。ページの行がまだない撮影も台帳の置き場所に従う。"""
    by_shot = _make_pages(shots)[0]
    return _order_shots(shots, by_shot)


def _order_pages(shots: dict, by_shot: dict[str, list[dict]]) -> list[dict]:
    pages = [page for shot in _order_shots(shots, by_shot) for page in by_shot[shot]]
    for position, page in enumerate(pages):
        page["position"] = position
    return pages


def _infer(pages: list[dict]) -> None:
    """番号の読めた前後のページから番号を補う。"""
    outliers = _outliers(pages)
    for page in pages:
        if page["suspect"] or page["page"] in outliers:
            page.update(number=None, numbering=None, label=None, source=None, confidence=0.0, suspect=True)
    anchors = [page for page in pages if page["number"] is not None]
    right_index = 0
    left = None
    for page in pages:
        if page["number"] is not None:
            right_index += 1
            left = page
            continue
        right = anchors[right_index] if right_index < len(anchors) else None
        position = page["position"]
        reference = left or right
        if left and right and left["numbering"] != right["numbering"]:
            if right["position"] - position < position - left["position"]:
                reference = right
        if reference is None:
            continue
        number = reference["number"] + position - reference["position"]
        numbering = reference["numbering"]
        if left and right and left["numbering"] == right["numbering"] and number >= right["number"]:
            continue
        if 1 <= number <= (4000 if numbering == "roman" else 9999):
            page.update(
                number=number, numbering=numbering, label=_label(number, numbering),
                source="inferred", confidence=0.5, inferred=True,
            )


def _range_label(first: int, last: int, numbering: str) -> str:
    label = "p." + _label(first, numbering)
    if first != last:
        label += "–" + _label(last, numbering)
    return label


def _gap(pages: list[dict], before: dict, first: int, last: int, next_shot: dict[str, str]) -> dict:
    after = pages[before["position"] - 1]
    numbering = before["numbering"]
    label = _range_label(first, last, numbering)
    count = last - first + 1
    skipped = count > MISSING_MAX_PAGES
    after_shot, before_shot = after["shot"], before["shot"]
    description = "はまだ撮っていません" if skipped else "が抜けています"
    message = f"{label} {description}（撮影 {after_shot} と {before_shot} のあいだ）"
    cause = None
    if not skipped and next_shot.get(after_shot) == before_shot:
        cause = "double_turn"
        message += "。2 枚同時にめくった可能性があります"
    return {
        "kind": "skipped" if skipped else "missing", "first": first, "last": last, "count": count,
        "numbering": numbering, "label": label, "after_page": after["page"], "before_page": before["page"],
        "after_shot": after_shot, "before_shot": before_shot, "cause": cause, "message": message,
    }


def _duplicate(group: list[dict]) -> dict:
    shots = list(dict.fromkeys(page["shot"] for page in group))
    label = "p." + group[0]["label"]
    shot_label = " と ".join(shots)
    return {
        "kind": "duplicate", "number": group[0]["number"], "label": label,
        "pages": [page["page"] for page in group], "shots": shots,
        "message": f"{label} が {len(group)} 回撮られています（撮影 {shot_label}）",
    }


def _mismatch(page: dict, expected: int) -> dict:
    return {
        "kind": "mismatch", "page": page["page"], "shot": page["shot"],
        "number": page["number"], "expected": expected,
        "message": f"撮影 {page['shot']} の p.{page['label']} は前後のページ番号と合いません",
    }


def _find_issues(pages: list[dict], unnumbered: set[str], next_shot: dict[str, str]) -> dict:
    findings: list[tuple[int, dict]] = []
    for numbering in _SERIES:
        read = [
            page for page in pages if page["numbering"] == numbering and not page["inferred"] and not page["suspect"]
        ]
        by_number: dict[int, list[dict]] = defaultdict(list)
        for page in read:
            by_number[page["number"]].append(page)
        for group in by_number.values():
            if len(group) > 1:
                findings.append((group[0]["position"], _duplicate(group)))
        for left, right in zip(read, read[1:]):
            i, j = left["position"], right["position"]
            distance = j - i
            increase = right["number"] - left["number"]
            expected = left["number"] + distance
            if increase > distance:
                findings.append((j, _gap(pages, right, expected, right["number"] - 1, next_shot)))
            elif increase < 0 and len(by_number[right["number"]]) == 1:
                findings.append((j, _mismatch(right, expected)))
            elif 0 < increase < distance and any(page["page"] not in unnumbered for page in pages[i + 1:j]):
                findings.append((j, _mismatch(right, expected)))
    keys = {"missing": "missing", "skipped": "skipped", "duplicate": "duplicates", "mismatch": "mismatches"}
    issues: dict[str, list] = {key: [] for key in (*keys.values(), "messages", "skipped_messages")}
    for _, finding in sorted(findings, key=lambda row: (row[0], row[1]["kind"] not in ("missing", "skipped"))):
        kind = finding["kind"]
        issues[keys[kind]].append(finding)
        issues["skipped_messages" if kind == "skipped" else "messages"].append(finding["message"])
    return issues


def _read_ranges(pages: list[dict]) -> list[dict]:
    ranges = []
    for numbering in _SERIES:
        numbers = sorted({page["number"] for page in pages if page["numbering"] == numbering})
        for number in numbers:
            if ranges and ranges[-1]["numbering"] == numbering and ranges[-1]["last"] + 1 == number:
                ranges[-1]["last"] = number
            else:
                ranges.append({"numbering": numbering, "first": number, "last": number})
    for span in ranges:
        span["label"] = _range_label(span["first"], span["last"], span["numbering"])
    return ranges


def _session_time(group: dict) -> float:
    session = group["session"]
    if session is not None:
        try:
            return datetime.fromisoformat(session).timestamp()
        except (ValueError, OSError, OverflowError):
            pass
    return -math.inf


def _sessions(shots: dict, captures: list[str], pages: list[dict]) -> list[dict]:
    groups = {}
    for shot in captures:
        session = shots[shot].get("session")
        group = groups.setdefault(session, {
            "session": session, "shots": [], "pages": 0, "first_label": None, "last_label": None,
        })
        group["shots"].append(shot)
    for page in pages:
        group = groups[shots[page["shot"]].get("session")]
        group["pages"] += 1
        if page["label"] is not None:
            if group["first_label"] is None:
                group["first_label"] = page["label"]
            group["last_label"] = page["label"]
    return sorted(groups.values(), key=_session_time)


def _bookmark(shot: str, pages: list[dict], *, visited: bool) -> dict:
    page = pages[-1] if pages else {}
    number = page.get("number")
    return {
        "shot": shot, "page": page.get("page"), "number": number, "label": page.get("label"),
        "next_label": _label(number + 1, page["numbering"]) if number is not None else None,
        "visited": visited,
    }


def derive(ledger: dict) -> dict:
    """入力の撮影記録を変えずに、本の順番と確認事項を計算する。"""
    shots = ledger["shots"]
    by_shot, direction, parity, unnumbered = _make_pages(shots)
    pages = _order_pages(shots, by_shot)
    _infer(pages)
    captures = sorted(shots)
    bookmark = None
    if captures:
        latest = captures[-1]
        visit = ledger.get("visit")
        visited = visit is not None and visit["shot"] in shots and visit["latest"] == latest
        shot = visit["shot"] if visited else latest
        bookmark = _bookmark(shot, by_shot[shot], visited=visited)
    return {
        "direction": direction, "parity": parity, "order": [page["page"] for page in pages],
        "pages": pages, **_find_issues(pages, unnumbered, dict(zip(captures, captures[1:]))),
        "read_ranges": _read_ranges(pages), "sessions": _sessions(shots, captures, pages),
        "bookmark": bookmark,
    }


def _lock_stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def _unlink_lock(path: Path, expected: os.stat_result) -> None:
    current = _lock_stat(path)
    if current is not None and os.path.samestat(current, expected) and current.st_mtime_ns == expected.st_mtime_ns:
        path.unlink(missing_ok=True)


@contextmanager
def _file_lock(path: Path) -> Iterator[os.stat_result]:
    deadline = time.monotonic() + _LOCK_WAIT
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("台帳の書き込みが終わるまで待ちましたが、ロックを取得できませんでした") from None
            existing = _lock_stat(path)
            if existing is None:
                continue
            if time.time() - existing.st_mtime > _LOCK_WAIT:
                _unlink_lock(path, existing)
                continue
            time.sleep(min(_RETRY_INTERVAL, remaining))
        else:
            try:
                owned = path.stat()
            finally:
                os.close(fd)
            break
    try:
        yield owned
    finally:
        _unlink_lock(path, owned)


def _write(path: Path, data: dict, lock_path: Path, owned: os.stat_result) -> None:
    content = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        temporary.write_text(content, encoding="utf-8", newline="\n")
        for attempt in range(4):
            current = _lock_stat(lock_path)
            if current is None or not os.path.samestat(current, owned) or current.st_mtime_ns != owned.st_mtime_ns:
                raise TimeoutError("台帳の書き込み中にロックが失われました")
            try:
                os.replace(temporary, path)
            except PermissionError:
                if os.name != "nt" or attempt == 3:
                    raise
                time.sleep(_RETRY_INTERVAL)
            else:
                break
    finally:
        temporary.unlink(missing_ok=True)


def _change(book_dir: Path, change: Callable[[dict, str], bool | None], *, notes: list[str] | None = None) -> dict:
    book_dir = book_dir.resolve()
    path = book_dir / LEDGER_FILE
    lock_path = book_dir / "ledger.lock"
    with _LOCKS_GUARD:
        if path not in _LOCKS:
            _LOCKS[path] = threading.Lock()
        local_lock = _LOCKS[path]
    book_dir.mkdir(parents=True, exist_ok=True)
    with local_lock, _file_lock(lock_path) as owned:
        try:
            ledger = _read(book_dir)
            if notes is not None:
                _placed_shots(ledger["shots"], {})
        except ValueError:
            if notes is None:
                raise
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = book_dir / f"ledger.broken-{stamp}.json"
            suffix = 1
            while backup.exists():
                backup = book_dir / f"ledger.broken-{stamp}-{suffix}.json"
                suffix += 1
            path.rename(backup)
            ledger = _empty_ledger(book_dir)
            notes.append(_REBUILT_NOTICE)
        now = _now()
        changed = change(ledger, now)
        ledger["derived"] = derive(ledger)
        if changed is not False:
            ledger["updated_at"] = now
            _write(path, ledger, lock_path, owned)
    return ledger


def _ensure(shots: dict, shot: str, sides: Iterable[str], now: str) -> dict:
    if not _valid_shot(shot):
        raise ValueError("撮影番号は 4 桁の数字で指定してください")
    entry = shots.setdefault(shot, {"added_at": now, "session": None, "after": None, "retakes": [], "sides": {}})
    for side in sides:
        if side not in _SIDES:
            raise ValueError("ページの左右は L、R、または空文字で指定してください")
        entry["sides"].setdefault(side, {"readings": {}})
    return entry


def _ocr_reading(layout: dict) -> dict:
    height = layout["height"]
    if type(height) is not int or height <= 0:
        raise ValueError("layout の高さが正しくありません")
    candidates = []
    for line in layout["lines"]:
        box, text, confidence = line["box"], line["text"], line["confidence"]
        if (not isinstance(box, list) or len(box) != 4 or any(type(value) is not int for value in box)
                or not isinstance(text, str) or type(confidence) not in (int, float) or not math.isfinite(confidence)):
            raise ValueError("layout に不正な OCR 行があります")
        _, top, _, bottom = box
        if parse_page_number(text) is not None:
            if bottom * 10 <= height:
                candidates.append((confidence, text, "top"))
            elif top * 10 >= height * 9:
                candidates.append((confidence, text, "bottom"))
    if not candidates:
        return make_reading("none", confidence=0.2)
    confidence, text, position = max(candidates, key=lambda candidate: candidate[0])
    return make_reading("ok", text=text, confidence=min(1.0, max(0.0, confidence)), position=position)


def _retaken_after(entry: dict, started: datetime) -> bool:
    if not entry["retakes"]:
        return False
    try:
        return datetime.fromisoformat(entry["retakes"][-1]["at"]).astimezone() > started
    except (ValueError, OSError, OverflowError):
        return False


def refresh_from_results(book_dir: Path) -> tuple[dict, list[str]]:
    """OCR と有効な保存済み Haiku 応答をまとめて記録する。"""
    started = datetime.fromisoformat(_now(timespec="microseconds")).astimezone()
    if not book_dir.is_dir():
        raise FileNotFoundError("本のフォルダがありません")

    import page_input
    import rebuild

    pages_dir, html_dir = book_dir / "pages", book_dir / "html"
    notes: list[str] = []
    pages = rebuild._page_ids(pages_dir, None, []) if pages_dir.is_dir() else []
    raw_shots = [path.stem for path in sorted((book_dir / "raw").glob("*.jpg"))
                 if _valid_shot(path.stem) and path.is_file()]
    updates: dict[str, dict[str, dict]] = defaultdict(dict)
    unreadable = (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError)
    for page in pages:
        shot, side = page[:4], page[4:]
        readings = updates[shot][side] = {"ocr": None, "haiku": None}
        try:
            layout = json.loads((book_dir / "layout" / f"{page}.json").read_text(encoding="utf-8-sig"))
            lines = layout["lines"]
            if not isinstance(lines, list):
                continue
            image = pages_dir / f"{page}.png"
            image_size = image.stat().st_size
            image_sha256 = page_input.page_sha256(image)
            source = layout.get("source")
            if (not isinstance(source, dict)
                    or type(source.get("bytes")) is not int
                    or source["bytes"] != image_size
                    or source.get("sha256") != image_sha256):
                continue
            readings["ocr"] = _ocr_reading(layout)
        except unreadable:
            continue
        try:
            meta = json.loads((html_dir / f"{page}.haiku.meta.json").read_text(encoding="utf-8-sig"))
            width, height = meta["page_width"], meta["page_height"]
            hashes = {
                "page_sha256": image_sha256,
                "layout_sha256": page_input.layout_sha256(lines),
            }
            data, _, _ = rebuild._read_saved_response(html_dir, page, width, height, hashes)
        except unreadable:
            continue
        if data is not None:
            block = next((block for block in data["blocks"] if block["kind"] == "page_number"), None)
            readings["haiku"] = (make_reading("none", confidence=0.5) if block is None
                                 else make_reading("ok", text=block["text"], confidence=0.9))

    def change(ledger: dict, now: str) -> None:
        shots = ledger["shots"]
        for shot in raw_shots:
            _ensure(shots, shot, (), now)
        for shot in sorted(shots.keys() | updates.keys()):
            entry = _ensure(shots, shot, (), now)
            if _retaken_after(entry, started):
                continue
            by_side = updates.get(shot, {})
            _ensure(shots, shot, by_side, now)
            if by_side:
                entry["sides"] = {side: entry["sides"][side] for side in by_side}
            for side, page in entry["sides"].items():
                readings = page["readings"]
                # ページ画像がない撮影も、古い処理時の読み取りは消す。
                for source, reading in by_side.get(side, {"ocr": None, "haiku": None}).items():
                    if reading is None:
                        readings.pop(source, None)
                    else:
                        readings[source] = reading

    return _change(book_dir, change, notes=notes), notes


def record_reading(book_dir: Path, shot: str, side: str, source: str, reading: dict) -> dict:
    """ページの読み取りを出どころごとに保存する。"""
    return record_readings(book_dir, [(shot, side, source, reading)])


def record_readings(book_dir: Path, updates: list[tuple[str, str, str, dict]]) -> dict:
    """複数の読み取りを一度に保存する。"""
    def change(ledger: dict, now: str) -> None:
        for shot, side, source, reading in updates:
            if source not in SOURCES or not _valid_reading(reading):
                raise ValueError("ページ番号の読み取り記録が正しくありません")
            entry = _ensure(ledger["shots"], shot, (side,), now)
            entry["sides"][side]["readings"][source] = reading.copy()

    return _change(book_dir, change)


def ensure_shot(book_dir: Path, shot: str, sides: list[str], *, session: str | None = None) -> dict:
    """撮影とページを登録する。登録済みの読み取りは引き継ぐ。"""
    def change(ledger: dict, now: str) -> None:
        entry = _ensure(ledger["shots"], shot, sides, now)
        if entry.get("session") is None:
            entry["session"] = session

    return _change(book_dir, change)


def record_retake(book_dir: Path, shot: str) -> dict:
    """撮り直す前の読み取りを履歴に移し、その撮影への訪問を解除する。"""
    def change(ledger: dict, now: str) -> None:
        entry = _ensure(ledger["shots"], shot, (), now)
        readings = {side: page["readings"] for side, page in entry["sides"].items()}
        entry["retakes"].append({"at": _now(timespec="microseconds"), "readings": readings})
        entry["sides"] = {}
        if ledger.get("visit", {}).get("shot") == shot:
            del ledger["visit"]

    return _change(book_dir, change)


def set_after(book_dir: Path, shot: str, after: str | None) -> dict:
    """登録済みの撮影の置き場所を指定または解除する。"""
    def change(ledger: dict, now: str) -> None:
        shots = ledger["shots"]
        if shot not in shots or (after is not None and after not in shots):
            raise ValueError("置き場所に指定した撮影が台帳にありません")
        shots[shot]["after"] = after

    return _change(book_dir, change)


def set_afters(book_dir: Path, afters: dict) -> dict:
    """複数の撮影の置き場所を 1 回の台帳の更新でまとめて指定または解除する。

    検証は set_after と同じ。1 件でも不正なら何も書かない。"""
    afters = dict(afters)

    def change(ledger: dict, now: str) -> None:
        shots = ledger["shots"]
        for shot, after in afters.items():
            if shot not in shots or (after is not None and after not in shots):
                raise ValueError("置き場所に指定した撮影が台帳にありません")
        for shot, after in afters.items():
            shots[shot]["after"] = after

    return _change(book_dir, change)


def remove_shot(book_dir: Path, shot: str) -> dict:
    """撮影を取り除き、その撮影を参照していた置き場所や訪問を解除する。"""
    def change(ledger: dict, now: str) -> None:
        shots = ledger["shots"]
        shots.pop(shot, None)
        for record in shots.values():
            if record["after"] == shot:
                record["after"] = None
        if ledger.get("visit", {}).get("shot") == shot:
            del ledger["visit"]

    return _change(book_dir, change)


def record_visit(book_dir: Path, shot: str, *, session: str | None = None, latest: str | None = None) -> dict:
    """すでに撮影したページをいま読んでいることを記録する。"""
    if latest is not None and not _valid_shot(latest):
        raise ValueError("latest は 4 桁の撮影番号で指定してください")

    def change(ledger: dict, _unused: str) -> None:
        shots = ledger["shots"]
        if shot not in shots:
            raise ValueError(f"{shot} は台帳にありません")
        if session is not None and not isinstance(session, str):
            raise ValueError("session は文字列か null で指定してください")
        latest_shot = max(shots)
        if latest is not None:
            latest_shot = max(latest, latest_shot)
        # 同じ撮影番号への訪問を区別できるよう、時刻はマイクロ秒まで記録する。
        ledger["visit"] = {"shot": shot, "at": _now(timespec="microseconds"), "session": session, "latest": latest_shot}

    return _change(book_dir, change)


def clear_visit(book_dir: Path, shot: str | None = None, at: str | None = None) -> dict:
    """訪問を消す。撮影を指定した場合は、その撮影への訪問だけを消す。

    at を指定した場合は、記録時刻も一致する訪問だけを消す（同じ番号を再利用した新しい訪問を守る）。
    """
    def change(ledger: dict, _unused: str) -> bool:
        visit = ledger.get("visit", {})
        if shot is not None and visit.get("shot") != shot:
            return False
        if at is not None and visit.get("at") != at:
            return False
        return ledger.pop("visit", None) is not None

    return _change(book_dir, change)


def _page_sort_key(page_id: str) -> tuple[int, str]:
    # export.page_sort_key と同じ撮影順を使う。
    return int(page_id[:4]), page_id[4:]


def book_order(book_dir: Path, page_ids: Iterable[str]) -> list[str]:
    """渡されたページを本の順に並べる。台帳が読めなければ撮影順にする。"""
    capture_order = sorted(page_ids, key=_page_sort_key)
    try:
        order = load(book_dir)["derived"]["order"]
    except (OSError, ValueError):
        return capture_order
    if not order:
        return capture_order
    capture_counts = Counter(capture_order)
    buckets: dict[str | None, list[str]] = defaultdict(list)
    current = None
    known = set(order)
    for page in sorted(known | set(capture_order), key=_page_sort_key):
        if page in known:
            current = page
        # 台帳にだけあるページも、未知のページの位置を決める目印にする。
        buckets[current].extend([page] * capture_counts[page])
    return buckets[None] + [page for anchor in order for page in buckets[anchor]]


def bookmark(book_dir: Path) -> dict | None:
    """いま読んでいるページの栞を返す。"""
    return load(book_dir)["derived"]["bookmark"]


def match_candidates(ledger: dict, *, span: int, limit: int, exclude: Iterable[str] = ()) -> list[str]:
    """栞から近いページの撮影を、照合する順で返す。"""
    derived = ledger["derived"]
    bookmark = derived["bookmark"]
    if bookmark is None or limit <= 0:
        return []
    pages = derived["pages"]
    anchors: dict[str, list[int]] = {}
    for page in pages:
        if page["shot"] == bookmark["shot"] and page["number"] is not None:
            anchors.setdefault(page["numbering"], []).append(page["number"])
    if not anchors:
        return []

    excluded = set(exclude)
    distances: dict[str, int] = {}
    for page in pages:
        shot, number = page["shot"], page["number"]
        numbers = anchors.get(page["numbering"])
        if shot in excluded or number is None or not numbers:
            continue
        distance = min(abs(number - anchor) for anchor in numbers)
        if distance <= span:
            distances[shot] = min(distances.get(shot, distance), distance)
    return sorted(distances, key=lambda shot: (distances[shot], -int(shot)))[:limit]


def find_page(book_dir: Path, number: int, numbering: str = "arabic", *, inferred: bool = False) -> list[dict]:
    """指定番号のページと、照合に使える画像のパスを本の順で返す。"""
    matches = []
    for page in load(book_dir)["derived"]["pages"]:
        if page["number"] != number or page["numbering"] != numbering or (page["inferred"] and not inferred):
            continue
        image = Path("pages") / f"{page['page']}.png"
        matches.append({
            **{key: page[key] for key in ("page", "shot", "side", "label", "inferred")},
            "raw": f"raw/{page['shot']}.jpg",
            "page_image": image.as_posix() if (book_dir / image).is_file() else None,
        })
    return matches


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = cli.ArgumentParser("ledger", description="ページの台帳を更新し、抜けと重複を調べる")
    parser.add_argument("--book", required=True, help="本の ID")
    parser.add_argument("--books-dir", help="本の親フォルダ（既定は BOOK_SCAN_DIR またはリポジトリ直下の books）")
    parser.add_argument("command", nargs="?", default="check", choices=("check", "place", "find"), help="確認・配置・検索")
    parser.add_argument("--finish", action="store_true", help="仕上げ時の確認で未読も知らせる")
    parser.add_argument("--number", type=int, help="検索するページ番号")
    parser.add_argument("--roman", action="store_true", help="ローマ数字のページ番号を検索する")
    parser.add_argument("--inferred", action="store_true", help="推定したページ番号も検索する")
    parser.add_argument("--shot", help="移動する撮影番号")
    placement = parser.add_mutually_exclusive_group()
    placement.add_argument("--after", help="直前に置く撮影の番号")
    placement.add_argument("--clear", action="store_true", help="指定した置き場所を解除する")
    args = parser.parse_args(argv)
    if args.command == "place":
        if not _valid_shot(args.shot) or (not args.clear and not _valid_shot(args.after)):
            parser.invalid("place には 4 桁の --shot と、4 桁の --after または --clear が必要です")
        if args.shot == args.after:
            parser.invalid("--shot と --after には異なる撮影番号を指定してください")
    elif args.shot is not None or args.after is not None or args.clear:
        parser.invalid("--shot、--after、--clear は place で指定してください")
    if args.finish and args.command != "check":
        parser.invalid("--finish は check で指定してください")
    if args.command == "find":
        if args.number is None or args.number < 1:
            parser.invalid("find には正の整数の --number が必要です")
    elif args.number is not None or args.roman or args.inferred:
        parser.invalid("--number、--roman、--inferred は find で指定してください")
    return args


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    book_dir = cli.resolve_books_dir(args.books_dir) / args.book
    if args.command == "find":
        matches = find_page(book_dir, args.number, "roman" if args.roman else "arabic", inferred=args.inferred)
        return cli.emit_summary("ledger", args.book, started, matches=matches)
    notes = []
    if args.command == "place":
        ledger = set_after(book_dir, args.shot, args.after)
    else:
        ledger, notes = refresh_from_results(book_dir)
    derived = ledger["derived"]
    warnings = notes + derived["messages"]
    if args.finish:
        warnings += derived["skipped_messages"]
    # cli.emit_summary の skipped はページ処理用で、台帳の要約には出力されない。
    summary = {
        "step": "ledger", "book": args.book, "ok": True, "failed": [], "warnings": warnings,
        "elapsed_s": round(time.perf_counter() - started, 3), "order": derived["order"],
        "unread": [page["page"] for page in derived["pages"] if page["number"] is None],
        **{key: derived[key] for key in (
            "missing", "duplicates", "mismatches", "skipped", "read_ranges", "bookmark", "sessions",
        )},
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    return cli.run_cli(
        "ledger", argv, parse_args, run,
        failure_details={"order": [], "missing": [], "duplicates": [], "mismatches": [], "unread": []},
    )


if __name__ == "__main__":
    sys.exit(main())
