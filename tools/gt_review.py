# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""正解テキストを添削するローカル画面。"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

BOOK_ID_RE = re.compile(r"[0-9A-Za-z_-]+")
PAGE_ID_RE = re.compile(r"\d{4}[LR]?")
MAX_BODY = 5_000_000

PAGE_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>正解テキストの添削</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; background: #fff; color: #1a1a1a; }
  body {
    display: grid;
    grid-template-columns: 16rem minmax(0, 1fr) minmax(0, 1fr);
    grid-template-rows: minmax(0, 1fr) minmax(0, 1fr);
    height: 100vh;
    font-family: "Segoe UI", sans-serif;
  }
  button, select { font: inherit; cursor: pointer; }
  #list { grid-column: 1; grid-row: 1 / span 2; overflow: auto; border-right: 1px solid #ccc; }
  #view {
    grid-column: 2; grid-row: 1 / span 2;
    display: flex; flex-direction: column; min-width: 0; min-height: 0;
  }
  #diff {
    grid-column: 3; grid-row: 1; overflow: auto;
    border-bottom: 1px solid #ccc; padding: 0.5rem 0.7rem; min-height: 0;
    background: #fff;
  }
  #editor { grid-column: 3; grid-row: 2; display: flex; flex-direction: column; min-height: 0; }
  .hd { font-weight: 600; padding: 0.55rem 0.7rem 0.2rem; }
  #viewhead, #tools { display: flex; flex-wrap: wrap; gap: 0.35rem; align-items: center; padding: 0.45rem 0.6rem; }
  #canvas { overflow: auto; flex: 1; background: #eee; }
  #canvas img { display: block; }
  button.page {
    display: flex; gap: 0.4rem; width: 100%; text-align: left;
    padding: 0.4rem 0.7rem; border: 0; border-bottom: 1px solid #eee; background: #fff;
  }
  button.page.on, button.on { outline: 2px solid #246; background: #e7f0fa; }
  .done { color: #0a7a32; }
  .set { margin-left: auto; color: #555; font-size: 0.85rem; }
  #legend { font-size: 0.85rem; margin: 0 0 0.4rem; }
  #count { margin: 0 0 0.5rem; }
  #diffbody { white-space: pre-wrap; font-family: Consolas, "Courier New", monospace; margin: 0; background: #fff; color: #1a1a1a; }
  .del { background: #f4c7c3; text-decoration: line-through; }
  .ins { background: #b7e1cd; }
  #empty { margin: 0.4rem 0.7rem; }
  textarea {
    flex: 1; width: 100%; min-height: 0; resize: none;
    font-family: Consolas, "Courier New", monospace; font-size: 0.95rem;
    border: 0; border-top: 1px solid #ccc; padding: 0.5rem;
  }
  #status { color: #0a7a32; }
</style>
</head>
<body>
<aside id="list">
  <div class="hd">ページ</div>
</aside>
<main id="view">
  <div id="viewhead">
    <span id="viewtitle">ページ</span>
    <div id="zoombar">
      <button type="button" data-zoom="fit">幅に合わせる</button>
      <button type="button" data-zoom="100">100%</button>
      <button type="button" data-zoom="200">200%</button>
    </div>
  </div>
  <div id="canvas"><img id="page" alt="ページ画像"></div>
</main>
<section id="diff">
  <div class="hd">食い違い</div>
  <p id="legend">凡例: 一致はそのまま。<span class="del">ローカルだけ</span> <span class="ins">Haiku だけ</span></p>
  <p id="count"></p>
  <pre id="diffbody"></pre>
</section>
<section id="editor">
  <div class="hd">正解テキスト</div>
  <div id="tools">
    <button type="button" id="use-haiku">Haiku の下書きを入れる</button>
    <button type="button" id="use-local">ローカルの下書きを入れる</button>
    <label>組
      <select id="set">
        <option value="">未設定</option>
        <option value="tune">調整用</option>
        <option value="eval">評価用</option>
      </select>
    </label>
    <button type="button" id="save">保存</button>
    <button type="button" id="prev">前へ</button>
    <button type="button" id="next">次へ</button>
    <span id="status"></span>
  </div>
  <textarea id="text" spellcheck="false"></textarea>
</section>
<script>
(function () {
  var pages = [];
  var currentId = "";
  var pageData = null;
  var savedText = "";
  var savedSet = "";
  var zoom = "fit";
  var saving = false;
  var editor = document.getElementById("text");
  var setSelect = document.getElementById("set");
  var status = document.getElementById("status");
  var list = document.getElementById("list");

  function setLabel(value) {
    if (value === "tune") return "調整用";
    if (value === "eval") return "評価用";
    return "未設定";
  }

  function dirty() {
    return editor.value !== savedText || setSelect.value !== savedSet;
  }

  function initialText(data) {
    if (data.gt != null) return data.gt;
    if (data.haiku != null) return data.haiku;
    if (data.local != null) return data.local;
    return "";
  }

  function markZoom() {
    var buttons = document.querySelectorAll("#zoombar button");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].classList.toggle("on", buttons[i].dataset.zoom === zoom);
    }
  }

  function applyZoom() {
    var img = document.getElementById("page");
    markZoom();
    if (zoom === "fit") {
      img.style.width = "100%";
      img.style.height = "auto";
      return;
    }
    if (!img.naturalWidth) return;
    var scale = zoom === "200" ? 2 : 1;
    img.style.width = (img.naturalWidth * scale) + "px";
    img.style.height = "auto";
  }

  function renderDiff(data) {
    var body = document.getElementById("diffbody");
    body.replaceChildren();
    document.getElementById("count").textContent = "食い違う文字数: " + data.diff_chars;
    if (data.local == null || data.haiku == null) {
      var note = document.createElement("p");
      note.textContent = "ローカルと Haiku の両方があるときだけ食い違いを表示します";
      body.appendChild(note);
      return;
    }
    for (var i = 0; i < data.diff.length; i++) {
      var part = data.diff[i];
      if (part.op === "equal") {
        body.appendChild(document.createTextNode(part.a));
      } else if (part.op === "delete") {
        var removed = document.createElement("span");
        removed.className = "del";
        removed.textContent = part.a;
        body.appendChild(removed);
      } else if (part.op === "insert") {
        var added = document.createElement("span");
        added.className = "ins";
        added.textContent = part.b;
        body.appendChild(added);
      } else {
        var before = document.createElement("span");
        before.className = "del";
        before.textContent = part.a;
        var after = document.createElement("span");
        after.className = "ins";
        after.textContent = part.b;
        body.appendChild(before);
        body.appendChild(after);
      }
    }
  }

  function renderList() {
    var heading = list.querySelector(".hd");
    list.replaceChildren(heading);
    if (!pages.length) {
      var empty = document.createElement("p");
      empty.id = "empty";
      empty.textContent = "ページがありません";
      list.appendChild(empty);
      return;
    }
    for (var i = 0; i < pages.length; i++) {
      var page = pages[i];
      var button = document.createElement("button");
      button.type = "button";
      button.className = "page";
      if (page.id === currentId) button.classList.add("on");
      var name = document.createElement("span");
      name.textContent = page.id;
      button.appendChild(name);
      if (page.gt) {
        var mark = document.createElement("span");
        mark.className = "done";
        mark.textContent = "済";
        button.appendChild(mark);
      }
      var group = document.createElement("span");
      group.className = "set";
      group.textContent = setLabel(page.set);
      button.appendChild(group);
      button.addEventListener("click", openFromButton);
      button.dataset.id = page.id;
      list.appendChild(button);
    }
  }

  function openFromButton(ev) {
    openPage(ev.currentTarget.dataset.id);
  }

  function updateNav() {
    var index = -1;
    for (var i = 0; i < pages.length; i++) {
      if (pages[i].id === currentId) index = i;
    }
    document.getElementById("prev").disabled = index <= 0;
    document.getElementById("next").disabled = index < 0 || index >= pages.length - 1;
  }

  function loadList() {
    return fetch("/api/pages").then(function (res) {
      if (!res.ok) throw new Error("list");
      return res.json();
    }).then(function (data) {
      pages = data;
      renderList();
      updateNav();
    });
  }

  function loadPage(id) {
    return fetch("/api/page/" + id).then(function (res) {
      if (!res.ok) throw new Error("page");
      return res.json();
    }).then(function (data) {
      currentId = id;
      pageData = data;
      editor.value = initialText(data);
      setSelect.value = data.set || "";
      savedText = editor.value;
      savedSet = setSelect.value;
      status.textContent = "";
      renderDiff(data);
      document.getElementById("viewtitle").textContent = id;
      var img = document.getElementById("page");
      img.onload = applyZoom;
      img.alt = "ページ " + id;
      img.src = "/img/" + id + "?t=" + Date.now();
      renderList();
      updateNav();
    }).catch(function () {
      status.textContent = "ページを読めませんでした";
    });
  }

  function openPage(id) {
    if (!id || id === currentId) return;
    if (dirty() && !window.confirm("保存していない変更があります。移動しますか？")) return;
    loadPage(id);
  }

  function move(delta) {
    var index = -1;
    for (var i = 0; i < pages.length; i++) {
      if (pages[i].id === currentId) index = i;
    }
    var next = pages[index + delta];
    if (!next) return;
    openPage(next.id);
  }

  function useDraft(kind) {
    var text = pageData ? pageData[kind] : null;
    if (text == null) {
      status.textContent = kind === "haiku" ? "Haiku の下書きがありません" : "ローカルの下書きがありません";
      return;
    }
    var label = kind === "haiku" ? "Haiku の下書き" : "ローカルの下書き";
    if (!window.confirm(label + "で編集欄を置き換えますか？")) return;
    editor.value = text;
    status.textContent = "";
  }

  function save() {
    if (!currentId || saving) return;
    saving = true;
    status.textContent = "保存しています";
    fetch("/api/page/" + currentId, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: editor.value, set: setSelect.value || null })
    }).then(function (res) {
      if (!res.ok) throw new Error("save");
      savedText = editor.value;
      savedSet = setSelect.value;
      status.textContent = "保存しました";
      return loadList();
    }).catch(function () {
      status.textContent = "保存に失敗しました";
    }).then(function () {
      saving = false;
    });
  }

  document.getElementById("zoombar").addEventListener("click", function (ev) {
    var button = ev.target.closest("button");
    if (!button) return;
    zoom = button.dataset.zoom;
    applyZoom();
  });
  document.getElementById("use-haiku").addEventListener("click", function () { useDraft("haiku"); });
  document.getElementById("use-local").addEventListener("click", function () { useDraft("local"); });
  document.getElementById("save").addEventListener("click", save);
  document.getElementById("prev").addEventListener("click", function () { move(-1); });
  document.getElementById("next").addEventListener("click", function () { move(1); });
  document.addEventListener("keydown", function (ev) {
    if (ev.ctrlKey && !ev.shiftKey && !ev.altKey && (ev.key === "s" || ev.key === "S")) {
      ev.preventDefault();
      save();
    }
  });
  markZoom();
  loadList().then(function () {
    if (pages.length) return loadPage(pages[0].id);
  }).catch(function () {
    status.textContent = "ページ一覧を読めませんでした";
  });
})();
</script>
</body>
</html>
"""


def diff_texts(a: str | None, b: str | None) -> list[dict]:
    if a is None or b is None:
        return []
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return [
        {"op": tag, "a": a[i1:i2], "b": b[j1:j2]}
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
    ]


def diff_char_count(ops: list[dict]) -> int:
    total = 0
    for op in ops:
        if op["op"] == "equal":
            continue
        if op["op"] == "insert":
            total += len(op["b"])
        elif op["op"] == "delete":
            total += len(op["a"])
        else:
            total += max(len(op["a"]), len(op["b"]))
    return total


def normalize_gt_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.rstrip("\n") + "\n"


def save_gt_text(path: Path, text: str) -> None:
    path.write_bytes(normalize_gt_text(text).encode("utf-8"))


def save_review(gt_dir: Path, page_id: str, text: str, set_name: str | None) -> None:
    if not isinstance(text, str):
        raise ValueError("text がありません")
    if set_name == "":
        set_name = None
    if set_name not in (None, "tune", "eval"):
        raise ValueError("組は tune、eval、未設定だけです")
    gt_dir.mkdir(parents=True, exist_ok=True)
    save_gt_text(gt_dir / f"{page_id}.txt", text)
    sets_path = gt_dir / "sets.json"
    sets = _load_sets(sets_path)
    if set_name is None:
        sets.pop(page_id, None)
    else:
        sets[page_id] = set_name
    _write_json(sets_path, sets)


def resolve_books_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    env = os.environ.get("BOOK_SCAN_DIR")
    if env:
        return Path(env)
    return Path("books")


def emit_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False, indent=2), flush=True)
    return 1


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="正解テキストを添削する画面を開く")
    parser.add_argument("--book", required=True, help="本の ID（英数字、ハイフン、アンダースコア）")
    parser.add_argument(
        "--books-dir",
        help="保存先の親フォルダ（既定: 環境変数 BOOK_SCAN_DIR、なければ ./books）",
    )
    parser.add_argument("--port", type=int, default=8765, help="待ち受けるポート（既定: 8765）")
    parser.add_argument("--no-browser", action="store_true", help="ブラウザを開かない")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = parse_args(argv)
    if BOOK_ID_RE.fullmatch(args.book) is None:
        return emit_error("book は英数字、ハイフン、アンダースコアだけ使えます")
    if args.port < 1 or args.port > 65535:
        return emit_error("port は 1 から 65535 にしてください")
    gt_dir = resolve_books_dir(args.books_dir) / args.book / "gt"
    url = f"http://127.0.0.1:{args.port}/"
    try:
        server = _Server(("127.0.0.1", args.port), _make_handler(gt_dir))
    except OSError:
        return emit_error(f"ポート {args.port} を開けませんでした")
    print(url, flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _make_handler(gt_dir: Path):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        root = gt_dir

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.command, urlsplit(self.path).path))

        def do_GET(self):
            path = unquote(urlsplit(self.path).path)
            if path == "/":
                self._send(200, "text/html; charset=utf-8", PAGE_HTML.encode("utf-8"))
                return
            if path == "/api/pages":
                try:
                    rows = list_page_status(self.root)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    self._send_json(500, {"error": "ページ一覧を読めませんでした"})
                    return
                self._send_json(200, rows)
                return
            if path.startswith("/api/page/"):
                page_id = path.removeprefix("/api/page/")
                if PAGE_ID_RE.fullmatch(page_id) is None:
                    self._send_text(404, "見つかりません")
                    return
                try:
                    payload = page_payload(self.root, page_id)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    self._send_json(500, {"error": "ページを読めませんでした"})
                    return
                self._send_json(200, payload)
                return
            if path.startswith("/img/"):
                page_id = path.removeprefix("/img/")
                if PAGE_ID_RE.fullmatch(page_id) is None:
                    self._send_text(404, "見つかりません")
                    return
                image = self.root / "pages" / f"{page_id}.jpg"
                if not image.is_file():
                    self._send_text(404, "見つかりません")
                    return
                self._send(200, "image/jpeg", image.read_bytes())
                return
            self._send_text(404, "見つかりません")

        def do_POST(self):
            path = unquote(urlsplit(self.path).path)
            if not path.startswith("/api/page/"):
                self._send_text(404, "見つかりません")
                return
            page_id = path.removeprefix("/api/page/")
            if PAGE_ID_RE.fullmatch(page_id) is None:
                self._send_text(404, "見つかりません")
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._send_json(400, {"error": "本文を読めませんでした"})
                return
            if length < 0 or length > MAX_BODY:
                self._send_json(400, {"error": "本文が大きすぎます"})
                return
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "JSON を読めませんでした"})
                return
            if not isinstance(data, dict):
                self._send_json(400, {"error": "JSON を読めませんでした"})
                return
            try:
                save_review(self.root, page_id, data.get("text"), data.get("set", None))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except OSError:
                self._send_json(500, {"error": "保存に失敗しました"})
                return
            self._send_json(200, {"ok": True})

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, code: int, text: str) -> None:
            self._send(code, "text/plain; charset=utf-8", text.encode("utf-8"))

        def _send_json(self, code: int, data) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send(code, "application/json; charset=utf-8", body)

    return Handler


def list_page_status(gt_dir: Path) -> list[dict]:
    pages_dir = gt_dir / "pages"
    page_ids = []
    if pages_dir.is_dir():
        for path in pages_dir.iterdir():
            if path.is_file() and path.suffix.lower() == ".jpg" and PAGE_ID_RE.fullmatch(path.stem):
                page_ids.append(path.stem)
    page_ids.sort()
    sets = _load_sets(gt_dir / "sets.json")
    rows = []
    for page_id in page_ids:
        value = sets.get(page_id)
        if value not in ("tune", "eval"):
            value = None
        rows.append(
            {
                "id": page_id,
                "local": (gt_dir / "draft" / f"{page_id}.local.txt").is_file(),
                "haiku": (gt_dir / "draft" / f"{page_id}.haiku.txt").is_file(),
                "gt": (gt_dir / f"{page_id}.txt").is_file(),
                "set": value,
            }
        )
    return rows


def page_payload(gt_dir: Path, page_id: str) -> dict:
    local = _read_optional(gt_dir / "draft" / f"{page_id}.local.txt")
    haiku = _read_optional(gt_dir / "draft" / f"{page_id}.haiku.txt")
    gt_text = _read_optional(gt_dir / f"{page_id}.txt")
    ops = diff_texts(local, haiku)
    value = _load_sets(gt_dir / "sets.json").get(page_id)
    if value not in ("tune", "eval"):
        value = None
    return {
        "local": local,
        "haiku": haiku,
        "gt": gt_text,
        "set": value,
        "diff": ops,
        "diff_chars": diff_char_count(ops),
    }


def _read_optional(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _load_sets(path: Path) -> dict:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("sets.json の形式が不正です")
    return data


def _write_json(path: Path, data: dict) -> None:
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


if __name__ == "__main__":
    sys.exit(main())
