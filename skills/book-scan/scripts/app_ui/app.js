"use strict";

const app = document.querySelector("#app");
const connection = document.querySelector("#connection");
const message = document.querySelector("#message");
const token = document.querySelector('meta[name="scan-token"]').content;
const states = {
  read: "読んだ", today: "今日読んだ", unread: "未読", gap: "抜けの疑い",
  processing: "処理中", review: "確認が必要",
};
const detectorStates = { dark: "照明が暗い", no_book: "本なし", moving: "動いています",
  hand: "手が写っています", settling: "静止待ち", same_page: "同じページ",
  stable: "静止", waiting: "待機中", captured: "撮影済み", turning: "めくり中" };
const attentionCopy = {
  lost: ["カメラが本を見失いました", "本をマットの中央に戻してください"],
  edge: ["本が画面の端にかかっています", "本をマットの中央に寄せてください"],
  dark: ["照明が暗い", "本に照明を当ててください"],
};

const escape = value => String(value ?? "").replace(/[&<>"']/g, c => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[c]);
const pageLabel = value => value == null ? "—" : `p.${escape(value)}`;
const dateLabel = (value, full = false) => {
  const date = new Date(value);
  if (!value || Number.isNaN(date.getTime())) return "—";
  const day = `${date.getMonth() + 1}/${date.getDate()}`;
  return full ? `${date.getFullYear()}/${day}` : day;
};
const query = params => new URLSearchParams(params).toString();
const hash = (scene, book, session, page, extra) => "#" + query({
  scene, ...(book ? { book } : {}), ...(session ? { session } : {}), ...(page ? { page } : {}),
  ...(extra || {}),
});
const button = (action, label, kind = "", book = "", extra = "") =>
  `<button type="button" data-action="${action}" data-book="${escape(book)}" class="${kind}" aria-label="${escape(label)}" ${extra}>${escape(label)}</button>`;
const link = (url, label, kind = "") =>
  `<a href="${escape(url)}" class="${kind}" aria-label="${escape(label)}">${escape(label)}</a>`;

let scene = null;
let currentKey = "";
let active = null;
let data = null;
let dataKey = "";
let selected = null;
let timer;
let controlsTimer;
let quitTimer;
let flashTimer, frameTimer;
let count = null;
let readingPanel;
let lastNotice = "";
let captureSound = false;
let audio;
let busy = false;
let pendingHash = false;
let quitting = false;
let review = null;
let noteTimer;
let capture = null;
let captureIntent = false;
let returnTimer;

class RequestError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function request(path, body) {
  let response;
  try {
    response = await fetch(path, {
      ...(body === undefined ? {} : {
        method: "POST", headers: { "Content-Type": "application/json", "X-Scan-Token": token },
        body: JSON.stringify(body),
      }),
      ...(body === undefined ? { signal: AbortSignal.timeout(4500) } : {}),
    });
  } catch (error) {
    // 場面の切り替えなどで要求を中断したのは、接続の失敗ではない。
    if (error?.name !== "AbortError") connection.hidden = false;
    throw error;
  }
  connection.hidden = true;
  const result = await response.json();
  if (!response.ok) throw new RequestError(result.error, response.status);
  return result;
}

function report(error) {
  if (!(error instanceof RequestError)) return;
  message.textContent = error.message;
  message.hidden = false;
}

function clearMessage() {
  message.hidden = true;
}

function initializeAudio() {
  try {
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) return;
    audio ??= new Audio();
    if (audio.state !== "running") audio.resume().then(updateSoundButton).catch(() => {});
  } catch {
    // 音が使えないブラウザでも画面の知らせを出す。
  }
}

for (const event of ["click", "keydown"]) {
  document.addEventListener(event, initializeAudio, { once: true });
}

function updateSoundButton() {
  const enable = document.querySelector('[data-action="enable-sound"]');
  if (!enable || audio?.state !== "running") return;
  enable.disabled = true;
  enable.textContent = "音は有効";
  enable.setAttribute("aria-label", "音は有効");
}

function playSound(warning) {
  if (audio?.state !== "running") return;
  const duration = warning ? .15 : .12;
  const start = audio.currentTime;
  for (const offset of warning ? [0, .23] : [0]) {
    const oscillator = audio.createOscillator();
    const gain = audio.createGain();
    const when = start + offset;
    oscillator.frequency.value = warning ? 440 : 1200;
    gain.gain.setValueAtTime(0, when);
    gain.gain.linearRampToValueAtTime(.045, when + .012);
    gain.gain.setValueAtTime(.045, when + duration - .02);
    gain.gain.linearRampToValueAtTime(0, when + duration);
    oscillator.connect(gain).connect(audio.destination);
    oscillator.start(when);
    oscillator.stop(when + duration);
  }
}

function heading(title, detail, actions = "") {
  return `<header class="heading"><div><h1>${title}</h1><p>${detail}</p></div>${actions}</header>`;
}

function frame(content, shelf = false) {
  return `<main class="frame">
    ${shelf ? "" : `<nav class="topline" aria-label="画面の移動">${link(hash("shelf"), "← 本棚")}</nav>`}
    ${content}
  </main>`;
}

const stepNames = {
  correct: "補正", ocr: "OCR", rebuild: "再現", refine: "見た目の補正", ledger: "台帳",
  issues: "確認一覧", export: "PDF", markdown: "Markdown",
};

function processingNote(processing) {
  if (!processing) return "";
  if (processing.running) {
    const previous = processing.last_error
      ? ` <small title="${escape(processing.last_error)}">（前回: 止まりました）</small>` : "";
    return `<p class="processing-note">いま: ${escape(stepNames[processing.step] ?? processing.step ?? "準備")}${previous}</p>`;
  }
  if (processing.last_error) return `<p class="processing-note">処理が止まりました: ${escape(processing.last_error)}</p>`;
  return "";
}

function readButton(item) {
  return button("read", item.has_shots ? "続きを読む" : "読み始める", "primary", item.id);
}

const fileSize = bytes => {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1)} GB`;
  if (bytes >= 1e6) return `${Math.round(bytes / 1e6)} MB`;
  return `${Math.max(1, Math.round(bytes / 1e3))} KB`;
};

// 表紙のない本の仮の表紙。色は ID から決める。
const palettes = [
  { bg: "#27465a", ink: "#f4efe3", accent: "#d6a24c" },
  { bg: "#e9e1cf", ink: "#2f3a2f", accent: "#6f8f6a" },
  { bg: "#8f3f35", ink: "#fbf1e4", accent: "#e8c58a" },
  { bg: "#1f2740", ink: "#eef0f8", accent: "#c9d3f0" },
  { bg: "#d8c9a5", ink: "#3a2f1e", accent: "#8a5a2b" },
  { bg: "#3f6b66", ink: "#f2f6f1", accent: "#f0d9a0" },
  { bg: "#f1ece0", ink: "#4a2a2a", accent: "#b5483c" },
  { bg: "#5d7f58", ink: "#f6f3e6", accent: "#e6d7a3" },
];

function fakeCover(item) {
  const sum = [...String(item.id)].reduce((total, char) => (total * 31 + char.codePointAt(0)) >>> 0, 7);
  const color = palettes[sum % palettes.length];
  const chars = [...String(item.title ?? item.id)];
  const width = chars.length > 12 ? 6 : 5;
  const lines = [];
  for (let at = 0; at < chars.length && lines.length < 4; at += width) lines.push(chars.slice(at, at + width).join(""));
  if (chars.length > width * 4) lines[3] = `${[...lines[3]].slice(0, -1).join("")}…`;
  const text = lines.map((line, row) => `<text class="cv-title" x="50" y="${50 + row * 13}" font-size="${width > 5 ? 8.2 : 10.5}"
    text-anchor="middle" fill="${color.ink}">${escape(line)}</text>`).join("");
  const author = item.author ? `<text x="50" y="122" font-size="4.6" text-anchor="middle" fill="${color.ink}">${escape([...item.author].slice(0, 18).join(""))}</text>` : "";
  return `<svg viewBox="0 0 100 141.4" preserveAspectRatio="xMidYMid slice" aria-hidden="true" focusable="false">
    <rect width="100" height="141.4" fill="${color.bg}"/><rect width="100" height="9" fill="${color.accent}"/>${text}
    <rect x="40" y="${54 + lines.length * 13}" width="20" height=".8" fill="${color.accent}"/>${author}</svg>`;
}

function coverBox(item, url, extra = "", alt = "") {
  return `<span class="cv ${extra}">${url
    ? `<img src="${escape(url)}" alt="${escape(alt)}" loading="lazy" decoding="async">` : fakeCover(item)}</span>`;
}

const SORTS = { recent: "最近読んだ順", registered: "登録順", title: "書名" };
let shelfSort = (() => {
  try {
    const saved = localStorage.getItem("shelf-sort");
    return Object.hasOwn(SORTS, saved) ? saved : "recent";
  } catch {
    return "recent";
  }
})();
let shelfCols = 0;

function sortedBooks(books) {
  const list = [...books];
  if (shelfSort === "title") return list.sort((a, b) => a.title.localeCompare(b.title, "ja"));
  if (shelfSort === "registered") return list.sort((a, b) => String(b.created_at ?? "").localeCompare(String(a.created_at ?? "")));
  return list.sort((a, b) => String(b.last_read ?? b.created_at ?? "").localeCompare(String(a.last_read ?? a.created_at ?? "")));
}

function shelfSlot(item) {
  const reading = item.bookmark != null && !(item.total_pages && item.pages >= item.total_pages);
  const marked = item.review > 0 || item.missing > 0;
  const unclosed = Boolean(item.unclosed) || item.pending_shots > 0;
  const notes = [reading ? "読みかけ" : "", marked ? "確認が必要、または抜けの疑い" : "",
    unclosed ? "閉じずに終えた回がある" : ""].filter(Boolean);
  const label = `${item.title}${item.author ? `（${item.author}）` : ""}${notes.length ? `、${notes.join("、")}` : ""}`;
  return `<li class="slot"><a class="spine-link" href="${escape(hash("detail", item.id))}" title="${escape(item.title)}" aria-label="${escape(label)}">
    ${coverBox(item, item.cover && `${item.cover}&size=360`)}${reading ? '<span class="ribbon-mark" aria-hidden="true"></span>' : ""}${marked
      ? '<span class="dot-mark" aria-hidden="true"></span>' : ""}${unclosed ? '<span class="open-mark" aria-hidden="true"></span>' : ""}</a></li>`;
}

function shelfCells(list, cols) {
  const cells = list.map(shelfSlot);
  cells.push(`<li class="slot"><button type="button" class="add-link" data-action="register-new" title="新しい本" aria-label="新しい本を登録する"><span class="cv add"><b>＋</b><span>新しい本</span></span></button></li>`);
  while (cells.length % cols) cells.push('<li class="slot" aria-hidden="true"></li>');
  return cells.join("");
}

function shelfColumns() {
  const grid = document.querySelector(".shelf-grid");
  return grid ? Math.max(1, getComputedStyle(grid).gridTemplateColumns.split(" ").length) : 4;
}

function fitShelf() {
  const grid = document.querySelector(".shelf-grid");
  if (!grid || scene?.name !== "shelf" || !data?.books) return;
  const cols = shelfColumns();
  if (cols === shelfCols) return;
  shelfCols = cols;
  grid.innerHTML = shelfCells(sortedBooks(data.books), cols);
}

function newBookDialog(defaultId = "") {
  return `<dialog id="new-book" aria-labelledby="new-title"><h2 id="new-title">カメラを使わずに登録</h2>
    <form data-form="new">
      <label>書名<input name="title" required autofocus></label>
      <label>総ページ数（任意）<input name="total_pages" type="number" min="1" step="1"></label>
      <label>ID（任意）<input name="id" pattern="[A-Za-z0-9_\\-]+" placeholder="${escape(defaultId)}"></label>
      <div class="form-error" role="status"></div>
      <div class="actions"><button type="submit" class="primary" aria-label="登録する">登録する</button>${button("cancel", "戻る")}</div>
    </form>
  </dialog>`;
}

function shelf({ books, default_id }) {
  const options = Object.entries(SORTS).map(([key, label]) =>
    `<option value="${key}" ${shelfSort === key ? "selected" : ""}>${label}</option>`).join("");
  const tools = `<div class="actions"><label class="sort">並び順 <select data-sort ${books.length ? "" : "disabled"}>${options}</select></label>
    ${books.length ? button("batch", "まとめて撮る", "plain") : ""}${button("quit", "終了", "plain")}</div>`;
  const body = books.length
    ? `<div class="shelf-case"><ul class="shelf-grid" aria-label="本棚">${shelfCells(sortedBooks(books), shelfCols || 4)}</ul></div>`
    : `<div class="shelf-case empty-case"><div class="empty-body"><p>まだ本がありません。</p>${button("register-new", "表紙を撮って最初の本を登録する", "primary")}</div><div class="plank" aria-hidden="true"></div></div>`;
  return frame(`<section class="shelf">
    ${heading("本棚", `<b>${books.length}</b> 冊`, tools)}
    ${body}
    <ul class="shelf-legend" aria-label="印の意味">
      <li><span class="ribbon-mark sample" aria-hidden="true"></span>読みかけ（栞）</li>
      <li><span class="dot-mark sample" aria-hidden="true"></span>確認が必要、または抜けの疑い</li>
      <li><span class="open-mark sample" aria-hidden="true"></span>閉じずに終えた回がある</li>
    </ul>
    <p class="shelf-foot">${button("new", "カメラを使わずに書名を入れて登録する", "plain small")}</p>
    ${newBookDialog(default_id)}
    <dialog id="batch-book" aria-labelledby="batch-title"><h2 id="batch-title">まとめて撮る</h2>
      <form data-form="batch">
        <label>本を選ぶ<select name="book" autofocus>${books.map(item => `<option value="${escape(item.id)}">${escape(item.title)}</option>`).join("")}</select></label>
        <div class="form-error" role="status"></div>
        <div class="actions"><button type="submit" class="primary" aria-label="撮影を始める">撮影を始める</button>${button("cancel", "戻る")}</div>
      </form>
    </dialog>
  </section>`, true);
}

// 知らせ（元に戻す付き）
let toast = null;
let toastTimer;
const toastArea = document.querySelector("#toast-area");

function drawToast() {
  toastArea.innerHTML = toast ? `<div class="toast" role="status"><span>${escape(toast.text)}</span>${toast.undo
    ? `<button type="button" data-action="undo" data-undo="${escape(toast.undo)}" data-title="${escape(toast.title ?? "")}">元に戻す</button>` : ""}</div>` : "";
}

function showToast(text, undo = null, title = "") {
  clearTimeout(toastTimer);
  toast = { text, undo, title };
  drawToast();
  toastTimer = setTimeout(() => { toast = null; drawToast(); }, 9000);
}

// 本の詳細（8-64）
let detailUi = { face: "front", editing: false };

function detailView(item) {
  const weak = key => item.uncertain?.includes(key);
  const mark = key => weak(key) ? ' <small class="weak-note">確認してください</small>' : "";
  const id = encodeURIComponent(item.id);
  const front = item.covers?.front;
  const back = item.covers?.back;
  const face = detailUi.face === "back"
    ? (back ? coverBox(item, `${back}&size=640`, "big", `${item.title}の裏表紙`)
      : '<span class="cv big empty-cv"><span>裏表紙の画像がありません</span></span>')
    : coverBox(item, front && `${front}&size=640`, "big", `${item.title}の表紙`);
  const titleBlock = detailUi.editing
    ? `<form class="edit-grid" data-form="edit">
        <label>書名<input name="title" value="${escape(item.title)}" maxlength="200" required autofocus></label>
        <label>著者<input name="author" value="${escape(item.author ?? "")}" maxlength="200"></label>
        <label>出版社<input name="publisher" value="${escape(item.publisher ?? "")}" maxlength="200"></label>
        <label>総ページ数<input name="total_pages" type="number" min="1" step="1" value="${escape(item.total_pages ?? "")}"></label>
        <div class="form-error" role="status"></div>
        <div class="actions"><button type="submit" class="primary" aria-label="保存する">保存する</button>${button("cancel-edit", "やめる")}</div>
      </form>`
    : `<div><h1 class="d-title ${weak("title") ? "weak" : ""}">${escape(item.title)}</h1>${mark("title")}
        <p class="d-author ${weak("author") ? "weak" : ""}">${escape(item.author || "著者の記録なし")}</p>${mark("author")}</div>`;
  const progress = item.total_pages
    ? `<div class="progress-line"><strong>${item.pages} / ${item.total_pages} ページ</strong><span>${item.percent}%</span></div>
       <progress value="${item.pages}" max="${item.total_pages}" aria-label="読んだページ"></progress>`
    : `<div class="progress-line"><strong>${item.pages} ページ撮影</strong></div>`;
  const left = `${item.processing_left}${item.processing?.running ? ' <small class="running">処理中</small>' : ""}${item.finalize_pending
    ? ' <small class="running">仕上げ待ち</small>' : ""}`;
  const counts = [
    ["栞", item.bookmark?.label == null ? "なし" : pageLabel(item.bookmark.label)],
    ["最後に読んだ日", dateLabel(item.last_read, true)],
    ["未読", item.unread], ["抜けの疑い", item.missing], ["確認が必要", item.review], ["処理の残り", left],
  ];
  const notices = [];
  if (item.unclosed) {
    notices.push(`<p class="notice">前回（${dateLabel(item.unclosed.ended_at || item.unclosed.started_at)}）は読み終えの画面を見ずに閉じています。</p>`);
  }
  if (item.pending_shots) notices.push(`<p class="notice">読書の途中で閉じた回の撮影が ${item.pending_shots} 枚、まだ取り込まれていません。</p>`);
  const file = (label, url, has) => has
    ? `<a class="button" href="${escape(url)}" target="_blank" rel="noopener" aria-label="${label}を開く">${label}</a>`
    : `<button type="button" disabled>${label}（まだありません）</button>`;
  const papers = item.papers.map(paper => `<option value="${escape(paper)}"${paper === item.paper ? " selected" : ""}>${escape(paper === "B5" ? "B5（JIS）" : paper)}</option>`).join("");
  const reason = item.deletable ? ""
    : `<p class="reason" id="delete-reason">削除できません: ${escape(item.delete_reason ?? "いまは操作できません")}。終わってから削除してください。</p>`;
  return frame(`<section class="detail">
    <div class="d-cover">
      <div class="d-face">${face}</div>
      <div class="seg" role="group" aria-label="表紙と裏表紙">
        ${button("face", "表紙", "", "", `data-index="front" aria-pressed="${detailUi.face === "front"}"`)}${button("face", "裏表紙", "", "", `data-index="back" aria-pressed="${detailUi.face === "back"}"`)}
      </div>
    </div>
    <div class="d-main">
      ${titleBlock}
      <dl class="meta">
        <div><dt>出版社</dt><dd class="${weak("publisher") ? "weak" : ""}">${escape(item.publisher || "—")}${mark("publisher")}</dd></div>
        <div><dt>ISBN</dt><dd>${escape(item.isbn || "—")}</dd></div>
        <div><dt>総ページ数</dt><dd>${item.total_pages ?? "—"}</dd></div>
        <div><dt>登録日</dt><dd>${dateLabel(item.created_at, true)}</dd></div>
      </dl>
      <section class="status" aria-label="読書の状態"><h2>読書の状態</h2>
        ${progress}
        <dl class="counts">${counts.map(([label, value]) => `<div><dt>${label}</dt><dd>${value}</dd></div>`).join("")}</dl>
        ${processingNote(item.processing)}
      </section>
      ${notices.join("")}
      <div class="actions main-actions">
        ${button("read", item.has_shots ? "続きを読む" : "読み始める", "primary big-button", item.id)}
        ${link(hash("book", item.id), "1 冊の全体", "button")}
        ${item.review >= 1 ? link(hash("review", item.id), `確認が必要なページ（${item.review}）`, "button")
    : button("none", "確認が必要なページ（0）", "plain", "", "disabled")}
        ${item.unclosed ? link(hash("close", item.id, item.unclosed.session), "読み終えの画面を開く", "button plain unclosed") : ""}
      </div>
      <section class="files" aria-label="書き出したファイル"><h2>書き出したファイル</h2>
        <div class="actions">${file("PDF", `/book/${id}/pdf/book.pdf`, item.has_pdf)}${file("Markdown", `/book/${id}/md/book.md`, item.has_markdown)}</div>
        <label class="pdf-paper">PDF の用紙<select name="paper">${papers}</select></label>
      </section>
      <div class="actions edit-actions">
        ${button("edit", "書誌を直す", "", "", `aria-pressed="${detailUi.editing}"`)}${button("cover-retake", "表紙を撮り直す", "", item.id)}
      </div>
      <div class="danger-zone">
        ${button("ask-delete", "この本を削除する…", "danger", item.id, item.deletable ? "" : 'disabled aria-describedby="delete-reason"')}${reason}
      </div>
    </div>
    ${deleteDialog(item)}
  </section>`);
}

function deleteDialog(item) {
  return `<dialog id="delete-book" aria-labelledby="delete-title"><form data-form="delete">
    <h2 id="delete-title">『${escape(item.title)}』を削除します</h2>
    <p>次のものが消えます。</p>
    <ul class="del-list"><li>撮影した画像 ${item.shot_count} 枚</li><li>表紙と裏表紙の画像</li><li>補正・OCR・再現の結果</li><li>PDF と Markdown</li><li>台帳</li></ul>
    <p class="del-size">ディスクの使用量 <b>${fileSize(item.size_bytes)}</b></p>
    <fieldset class="del-choice"><legend class="sr">削除の方法</legend>
      <label><input type="radio" name="how" value="trash" checked> <span><b>ごみ箱に移す</b>（おすすめ）<small>元に戻せます。アプリを終了すると OS のごみ箱に入ります。</small></span></label>
      <label><input type="radio" name="how" value="permanent"> <span><b>完全に削除する</b><small>元に戻せません。</small></span></label>
    </fieldset>
    <label class="perm-box" hidden>確認のため、書名を入力してください<input name="confirm_title" autocomplete="off" placeholder="${escape(item.title)}"></label>
    <div class="form-error" role="status"></div>
    <div class="actions end">${button("cancel", "やめる")}<button type="submit" class="primary" data-do aria-label="ごみ箱に移す">ごみ箱に移す</button></div>
  </form></dialog>`;
}

function updateDeleteDialog() {
  const form = document.querySelector("#delete-book form");
  if (!form || !data) return;
  const permanent = form.elements.how.value === "permanent";
  const submit = form.querySelector("[data-do]");
  form.querySelector(".perm-box").hidden = !permanent;
  submit.textContent = permanent ? "完全に削除する" : "ごみ箱に移す";
  submit.setAttribute("aria-label", submit.textContent);
  submit.classList.toggle("danger-solid", permanent);
  submit.disabled = permanent && form.elements.confirm_title.value.trim() !== data.title;
}

function fillButton(book, after, before) {
  return button("fill", "今開いて撮り足す", "plain", book,
    `data-after="${escape(after)}" data-before="${escape(before ?? "")}"`);
}

function closeView(item) {
  const missing = item.missing.length
    ? `<ul class="missing-list">${item.missing.map(gap =>
      `<li><strong>${escape(gap.label)}</strong><p>${escape(gap.message)}</p>
      ${gap.cause === "double_turn" && !gap.message?.includes("2 枚同時") ? "<p>2 枚同時にめくった可能性</p>" : ""}
      ${gap.after_shot ? fillButton(item.book, gap.after_shot, gap.before_shot) : ""}</li>`).join("")}</ul>`
    : "<strong>なし</strong>";
  return frame(`<section class="close-page">
    ${heading("今日はここまで", `${dateLabel(item.started_at, true)} <span class="divider">／</span> ${escape(item.title)}`,
      link(hash("book", item.book), "1 冊の全体", "button plain"))}
    <div class="day-stats">
      <div><span>今日読んだ範囲</span><strong>${escape(item.range || "番号の記録なし")}</strong></div>
      <div><span>読書時間</span><strong>${item.minutes == null ? "—" : `${item.minutes} <small>分</small>`}</strong></div>
      <div><span>撮ったページ</span><strong>${item.pages} <small>ページ</small></strong></div>
    </div>
    <div class="close-rows">
      <div class="close-row ${item.missing.length ? "gap-row" : ""}"><h2>抜けの疑い</h2><div>${missing}</div></div>
      <div class="close-row"><h2>未読</h2><div><strong>${escape(item.skipped.join("、") || "なし")}</strong><p>拾い読みで飛ばした範囲。読んだときに撮れる</p></div></div>
      <div class="close-row"><h2>確認が必要</h2><div><strong>${item.review} ページ</strong><p>後で確認できる</p>
        ${item.review >= 1 ? link(hash("review", item.book), "今確認する", "button plain") : ""}</div></div>
      <div class="close-row"><h2>処理の残り</h2><div><strong>${item.processing_left} ページ</strong>${processingNote(item.processing)}</div></div>
    </div>
    <footer class="close-footer"><div><b>エージェントへの要約</b><p>${escape(item.summary)}</p></div>
      ${button("close", "本を閉じる", "primary", item.book)}</footer>
  </section>`);
}

function cellLabel(cell) {
  return `p.${cell.label} ${states[cell.state]}${cell.inferred ? "（推定）" : ""}${cell.duplicate ? "（重複）" : ""}`;
}

function mapView(item) {
  const legend = [...Object.entries(states), ["estimated", "推定（番号なし）"], ["duplicate", "重複"]]
    .map(([key, label]) => `<span><i class="${key}" aria-hidden="true"></i>${label}</span>`).join("");
  let offset = 0;
  const bands = item.bands.map(band => {
    const first = offset;
    const cells = band.cells.map(cell => {
      const index = offset++;
      const css = `map-cell ${cell.state}${cell.current ? " current" : ""}${cell.inferred ? " estimated" : ""}${cell.duplicate ? " duplicate" : ""}`;
      return `<button type="button" class="${css}" data-action="page" data-index="${index}"
        aria-pressed="${selected === index}" tabindex="${selected === index || (index === first && selected >= first + band.cells.length)
        || (index === first && selected < first) ? 0 : -1}"
        title="${escape(cellLabel(cell))}" aria-label="${escape(cellLabel(cell))}">${escape(cell.label)}</button>`;
    });
    return `<div class="chapter"><h2>${escape(band.title)}</h2><div class="ribbon" role="group" aria-label="${escape(band.title)}">${cells.join("")}</div></div>`;
  }).join("");
  return frame(`<section class="ledger">
    ${heading("1 冊の全体", escape(item.title) + (item.total_pages ? ` <span class="divider">／</span> 全 ${item.total_pages} ページ` : ""), readButton(item))}
    <div class="legend" aria-label="凡例">${legend}</div>
    <div class="ledger-map">${bands}${item.unnumbered ? `<p class="unnumbered">番号のないページ ${item.unnumbered}</p>` : ""}</div>
    <div class="page-detail" role="status"></div>
  </section>`);
}

function selectPage(index, focus = false) {
  const cells = data.bands.flatMap(band => band.cells);
  const cell = cells[index];
  if (!cell) return;
  selected = index;
  const target = document.querySelector(`.map-cell[data-index="${index}"]`);
  for (const row of document.querySelectorAll(".ribbon")) {
    const buttons = [...row.querySelectorAll(".map-cell")];
    const tab = row.contains(target) ? target : buttons[0];
    for (const control of buttons) {
      control.tabIndex = control === tab ? 0 : -1;
      control.setAttribute("aria-pressed", String(control === target));
    }
  }
  const notes = [states[cell.state]];
  if (cell.shots.length) notes.push(`撮影 ${cell.shots.join("、")}`);
  if (cell.today && cell.state !== "today") notes.push(states.today);
  if (cell.processing && cell.state !== "processing") notes.push(states.processing);
  if (cell.inferred) notes.push("前後のページから推定");
  if (cell.duplicate) notes.push("同じ番号を複数撮影");
  const check = cell.review_pages?.length
    ? link(hash("review", data.id, null, cell.review_pages[0]), "確認する", "button plain") : "";
  const fill = cell.state === "gap" && cell.after_shot
    ? button("fill", "撮り足す", "plain", data.id,
      `data-after="${escape(cell.after_shot)}" data-before="${escape(cell.before_shot ?? "")}"`) : "";
  document.querySelector(".page-detail").innerHTML =
    `<strong>${pageLabel(cell.label)}${cell.inferred ? ' <span class="estimate-label">推定</span>' : ""}</strong><span>${escape(notes.join(" · "))}</span>${check}${fill}`;
  if (focus) target.focus();
}

const reasonNames = {
  blur: "ぼけ", fallback: "再現できず画像のページ", not_rebuilt: "再現がない", stale: "再現が古い",
  haiku_response_unreadable: "Haiku の応答が読めない", low_confidence: "信頼度の低い行",
  unplaced_lines: "領域に入らなかった行", equation_latex: "数式（Haiku の書き起こし）",
  code_text_differs: "コードの食い違い", code_text_missing: "コードの文字がない（Haiku が空）",
  table_text_differs: "表の食い違い", page_number_gap: "ページ番号の飛び",
  page_number_duplicate: "ページ番号の重複", page_number_mismatch: "ページ番号の食い違い",
  unknown_line_ids: "不明な行",
};
const DECISIONS = ["ok", "later", "retake"];
const circled = number => number <= 20 ? String.fromCodePoint(0x2460 + number - 1) : String(number);
const clip = (value, length = 60) => {
  const text = String(value ?? "").replace(/\s+/g, " ").trim();
  return text.length > length ? `${text.slice(0, length)}…` : text;
};

function itemDetail(item) {
  const haiku = item.haiku_text ?? item.latex;
  if (item.ocr_text !== undefined || haiku !== undefined) {
    return `OCR『${clip(item.ocr_text)}』→ Haiku『${clip(haiku)}』`;
  }
  if (typeof item.text === "string") return `『${clip(item.text)}』`;
  const note = item.message ?? item.reason;
  return typeof note === "string" ? clip(note, 100) : "";
}

function reviewPaper(source, page, size) {
  const marks = page.items.map((item, index) => item.box ? `<button type="button" class="mark" data-action="mark"
    data-index="${index}" aria-pressed="${review.active === index}" aria-label="${circled(index + 1)} ${escape(reasonNames[item.kind] ?? item.kind)}"
    ${size ? "" : "hidden"}>${circled(index + 1)}</button>` : "").join("");
  const id = encodeURIComponent(data.book);
  const name = encodeURIComponent(page.page);
  const badge = page.processing ? ' <span class="badge">処理中</span>' : "";
  if (source) {
    return `<section class="paper-panel"><h2>元ページ${badge}</h2><div class="paper paper-source">${page.has_image
      ? `<img src="/book/${id}/pages/${name}.png" alt="元ページ ${escape(page.label ?? page.page)}">` : '<p class="paper-empty">元ページの画像がありません</p>'}${marks}</div></section>`;
  }
  return `<section class="paper-panel"><h2>再現${badge}</h2><div class="paper paper-render">${page.has_html
    ? `<iframe sandbox="allow-scripts" src="/book/${id}/html/${name}.html" title="再現 ${escape(page.label ?? page.page)}"></iframe>`
    : '<p class="paper-empty">まだ再現していません（処理中）</p>'}${marks}</div></section>`;
}

function reviewSummary() {
  const outcomes = Object.values(review.outcomes);
  const count = key => outcomes.filter(value => value === key).length;
  const base = review.queue.length
    ? `確認 ${outcomes.length} ページ: OK ${count("ok")}、あとで ${count("later")}、撮り直し ${count("retake")}`
    : "確認が必要なページはありません";
  const text = base + (review.resolved ? `、解消 ${review.resolved}` : "")
    + (review.excluded ? `、除外 ${review.excluded}` : "");
  return frame(`<section class="review review-summary">
    ${heading("確認", escape(data.title))}
    <p class="review-result" role="status">${escape(text)}</p>
    <div class="actions">${link(hash("shelf"), "本棚へ", "button primary")}${link(hash("book", data.book), "1 冊の全体", "button plain")}</div>
  </section>`);
}

function reviewView() {
  const { queue, index } = review;
  if (!queue.length || review.finished) return reviewSummary();
  const page = queue[index];
  const size = review.sizes[page.page];
  const locked = page.can_decide === false ? "disabled" : "";
  const excludedLabels = page.shot_pages.map(row => row.label == null ? row.page : `p.${row.label}`).join(" と ");
  const list = page.items.map((item, number) => `<li><button type="button" data-action="issue" data-index="${number}"
    aria-pressed="${review.active === number}"><b>${circled(number + 1)}</b>
    <span class="issue-kind">${escape(reasonNames[item.kind] ?? item.kind)}</span>
    ${item.box ? "" : '<em class="whole">ページ全体</em>'}
    <span class="issue-detail">${escape(itemDetail(item))}</span></button></li>`).join("");
  return frame(`<section class="review">
    ${heading(`確認 <span>p.${escape(page.label ?? page.page)}</span>`,
      `${escape(data.title)} <span class="divider">／</span> 後で確認できる`,
      `<div class="review-progress"><span>${index + 1} / ${queue.length} ページ</span><progress value="${index + 1}" max="${queue.length}" aria-label="確認の進み具合"></progress></div>`)}
    <div class="paper-comparison">${reviewPaper(true, page, size)}${reviewPaper(false, page, size)}</div>
    <ol class="issue-list" aria-label="確認が必要な箇所">${list}</ol>
    <div class="review-actions">
      <button type="button" data-action="review-prev" aria-label="前のページ" ${index === 0 ? "disabled" : ""}>← 前</button>
      <div class="actions">
        <button type="button" data-action="decide" data-decision="ok" class="primary" aria-label="OK" ${locked}>OK <kbd>Enter</kbd></button>
        <button type="button" data-action="decide" data-decision="retake" aria-label="撮り直す" ${locked}>撮り直す <kbd>R</kbd></button>
        <button type="button" data-action="decide" data-decision="later" aria-label="あとで" ${locked}>あとで <kbd>S</kbd></button>
        <button type="button" data-action="review-exclude" class="danger" aria-label="この撮影を除く">この撮影を除く <kbd>X</kbd></button>
      </div>
      <span class="review-note" role="status">${escape(page.can_decide === false ? "撮り直した画像を処理しています。終わると判定できます" : review.note)}</span>
      <button type="button" data-action="review-next" aria-label="次のページ" ${index === queue.length - 1 ? "disabled" : ""}>次 →</button>
    </div>
    <dialog id="retake-confirm" aria-labelledby="retake-title"><h2 id="retake-title">撮り直し</h2>
      <p>見開き ${escape(page.shot)}${page.spread ? `（${escape(page.spread)}）` : ""}を撮り直します。カメラの場面に移ります</p>
      <div class="actions">
        <button type="button" class="primary" data-action="retake-go" aria-label="進む" autofocus>進む <kbd>Enter</kbd></button>
        <button type="button" data-action="retake-cancel" aria-label="戻る">戻る <kbd>Esc</kbd></button>
      </div>
    </dialog>
    <dialog id="exclude-confirm" aria-labelledby="exclude-title"><h2 id="exclude-title">この撮影を除く</h2>
      <p>撮影 ${escape(page.shot)} を除きます。${escape(excludedLabels)} が本から外れます。写真は消さずに退避します。</p>
      <div class="actions">
        <button type="button" class="danger-solid" data-action="exclude-go">除く</button>
        <button type="button" data-action="exclude-cancel" aria-label="戻る" autofocus>戻る <kbd>Esc</kbd></button>
      </div>
    </dialog>
  </section>`);
}

function layoutReview() {
  if (!review || review.finished) return;
  const page = review.queue[review.index];
  const source = document.querySelector(".paper-source");
  const render = document.querySelector(".paper-render");
  const image = source?.querySelector("img");
  const size = page && review.sizes[page.page];
  if (!size || !image || !image.clientWidth) return;
  for (const mark of document.querySelectorAll(".mark")) {
    const box = page.items[Number(mark.dataset.index)]?.box;
    if (!Array.isArray(box) || box.length !== 4) continue;
    const [x0, y0, x1, y1] = box;
    const percent = (value, whole) => Math.min(100, Math.max(0, 100 * value / whole));
    const left = percent(Math.min(x0, x1), size.w);
    const top = percent(Math.min(y0, y1), size.h);
    mark.style.cssText = `left:${left}%;top:${top}%;width:${Math.max(0, percent(Math.max(x0, x1), size.w) - left)}%;`
      + `height:${Math.max(0, percent(Math.max(y0, y1), size.h) - top)}%`;
    mark.hidden = false;
  }
  render.style.width = `${image.clientWidth}px`;
  render.style.height = `${image.clientHeight}px`;
  const frameElement = render.querySelector("iframe");
  if (frameElement) {
    // 再現の HTML はページ画像の画素を 11.7 画素/mm の mm に換えた大きさ。縦横比は元ページと同じ。
    const width = size.w / 11.7 * 96 / 25.4;
    const height = size.h / 11.7 * 96 / 25.4;
    frameElement.style.cssText = `width:${width}px;height:${height}px;transform:scale(${image.clientWidth / width})`;
  }
}

function renderReview() {
  app.innerHTML = reviewView();
  const page = review.queue[review.index];
  const image = document.querySelector(".paper-source img");
  if (!image || !page || review.finished) return;
  const ready = () => {
    if (!image.naturalWidth) return;
    review.sizes[page.page] = { w: image.naturalWidth, h: image.naturalHeight };
    layoutReview();
  };
  if (image.complete) ready();
  else image.addEventListener("load", ready, { once: true });
}

window.addEventListener("resize", () => layoutReview());

function initReview(result, wanted) {
  const queue = result.pages.map(page => ({ ...page }));
  const found = queue.findIndex(page => page.page === wanted);
  review = { queue, index: Math.max(0, found), active: 0, sizes: {}, outcomes: {}, resolved: 0, excluded: 0, finished: false, note: "" };
}

function updateReview(result) {
  if (!review) {
    initReview(result, scene.page);
    renderReview();
    return;
  }
  const shown = review.queue[review.index];
  const before = JSON.stringify([shown, review.queue.length, review.resolved]);
  for (const fresh of result.pages) {
    const known = review.queue.findIndex(page => page.page === fresh.page);
    if (known >= 0) review.queue[known] = { ...fresh, decision: review.outcomes[fresh.page] ?? fresh.decision };
    else if (!review.finished) review.queue.push({ ...fresh });
  }
  // 裏の処理で問題が解消したページ（返ってこず、この画面で判定もしていない）は列から外す。
  const returned = new Set(result.pages.map(page => page.page));
  const gone = review.queue.filter(page => !returned.has(page.page) && !(page.page in review.outcomes));
  dropReviewPages(gone);
  if (JSON.stringify([review.queue[review.index], review.queue.length, review.resolved]) !== before) renderReview();
}

function dropReviewPages(gone, { excluded = false } = {}) {
  if (!gone.length) return;
  const dropped = new Set(gone.map(page => page.page));
  const current = review.queue[review.index];
  const after = review.queue.slice(review.index + 1).filter(page => !dropped.has(page.page));
  review.queue = review.queue.filter(page => !dropped.has(page.page));
  if (excluded) review.excluded += gone.length;
  else review.resolved += gone.length;
  if (!current || !dropped.has(current.page)) {
    review.index = Math.max(0, review.queue.findIndex(page => page.page === current?.page));
  } else {
    // 表示中のページが外れたら、次の未判定のページへ移る。なければまとめを出す。
    const undecided = page => !(page.page in review.outcomes);
    const next = after.find(undecided) ?? review.queue.find(undecided);
    if (next) {
      review.index = review.queue.indexOf(next);
      review.active = 0;
      review.note = "";
    } else {
      review.finished = true;
      review.index = Math.min(review.index, Math.max(0, review.queue.length - 1));
    }
  }
}

function reviewMove(delta) {
  if (!review || review.finished) return;
  const index = review.index + delta;
  if (index < 0 || index >= review.queue.length) return;
  review.index = index;
  review.active = 0;
  review.note = "";
  renderReview();
}

function reviewSelect(index) {
  review.active = review.active === index ? null : index;
  for (const control of document.querySelectorAll(".mark, .issue-list button")) {
    control.setAttribute("aria-pressed", String(Number(control.dataset.index) === review.active));
  }
}

function reviewRetake() {
  const dialog = document.querySelector("#retake-confirm");
  if (dialog && !dialog.open) dialog.showModal();
}

function reviewGoRetake() {
  const page = review?.queue[review.index];
  document.querySelector("#retake-confirm")?.close();
  if (!page) return;
  action(async () => {
    await decideRequest(page, "retake");
    page.decision = "retake";
    review.outcomes[page.page] = "retake";
    captureIntent = true;
    go("capture", data.book, null, false, null,
      { kind: "retake", shot: page.shot, return: hash("review", data.book, null, page.page) });
  });
}

function reviewExclude() {
  const page = review?.queue[review.index];
  if (busy || !page) return;
  const dialog = document.querySelector("#exclude-confirm");
  if (dialog && !dialog.open) dialog.showModal();
}

function reviewGoExclude() {
  const dialog = document.querySelector("#exclude-confirm");
  const page = review?.queue[review.index];
  if (busy || !dialog?.open || !page) return;
  dialog.close();
  action(async () => {
    const { shot } = await request("/api/review/exclude", { book: data.book, shot: page.shot });
    const gone = review.queue.filter(row => row.shot === shot);
    for (const row of gone) {
      delete review.outcomes[row.page];
      delete review.sizes[row.page];
    }
    dropReviewPages(gone, { excluded: true });
    renderReview();
    showToast(`撮影 ${shot} を除きました`);
  });
}

function reviewDecide(decision) {
  if (!review || review.finished || !DECISIONS.includes(decision)) return;
  if (review.queue[review.index]?.can_decide === false) return;
  if (decision === "retake") {
    reviewRetake();
    return;
  }
  const page = review.queue[review.index];
  if (!page || page.can_decide === false) return;
  action(async () => {
    await decideRequest(page, decision);
    page.decision = decision;
    review.outcomes[page.page] = decision;
    review.note = "";
    if (review.index + 1 >= review.queue.length) review.finished = true;
    else review.index += 1;
    review.active = 0;
    renderReview();
  });
}

// 見ている確認の内容（items_sig）を付けて判定を送る。内容が変わっていた（409）ら、保存されていないので、
// 一覧を取り直して表示し直す。
async function decideRequest(page, decision) {
  try {
    await request("/api/review/decide", { book: data.book, page: page.page, decision, items_sig: page.items_sig });
  } catch (error) {
    if (error instanceof RequestError && error.status === 409) {
      try {
        const fresh = await request(`/api/review?${query({ book: data.book })}`);
        updateReview(fresh);
      } catch {
        // 取り直せなくても、次の更新で最新になる。
      }
      if (review) {
        review.note = error.message;
        renderReview();
      }
    }
    throw error;
  }
}

function readingView(info, opening = false) {
  const batch = info.mode === "batch";
  return `<main class="reading" aria-label="${batch ? "まとめて撮る" : "読書中"}">
    <div class="reading-controls">
      ${link(hash("shelf"), "← 本棚")}
      <div><b>${escape(info.title || info.book)}</b><span id="reading-page">—</span></div>
      ${button("stop", "今日はここまで", "", "", opening ? "disabled" : "")}
      ${button("sound", "音", "sound-toggle", "", 'aria-expanded="false" aria-controls="sound-settings"')}
      <div id="sound-settings" class="sound-settings" hidden>
        ${button("enable-sound", "音を有効にする")}
        <label><input type="checkbox" id="capture-sound" ${captureSound ? "checked" : ""}> 撮れた音</label>
        <small>人の操作が必要なときに通知音</small>
      </div>
    </div>
    <div class="camera-view">
      <div class="camera-feed" hidden>
        <div class="camera-image">
          <img class="camera-preview" alt="カメラのプレビュー">
          <div class="gutter-handle" tabindex="0" role="slider" aria-label="本の中央線"
            aria-valuemin="5" aria-valuemax="95" aria-valuenow="50"></div>
        </div>
        <div class="gutter-controls">
          <small>中央線: 自動</small>
          <button type="button" hidden>自動に戻す</button>
        </div>
      </div>
      <aside>
        <div class="camera-state"><span id="camera-state" role="status"></span>
          <b>${batch ? "撮影" : "この回"} <span id="camera-count">0</span> 枚</b></div>
        <ol class="shot-strip" aria-label="撮れた見開き" tabindex="0"></ol>
      </aside>
    </div>
    <div class="camera-note" role="status">${opening ? "カメラを準備しています" : ""}</div>
    <div class="warning" role="status" hidden><strong></strong><span></span></div>
    <div class="reading-count">
      <span class="capture-dot" aria-hidden="true"></span><span class="capture-note" role="status"></span>
      <span class="today-count" role="status">今日 <b>0</b> ページ</span>
    </div>
  </main>`;
}

function mountReading(info, opening = false) {
  lastNotice = "";
  count = opening ? 0 : null;
  captureSound = info.mode === "batch";
  document.body.classList.add("dark");
  app.innerHTML = readingView(info, opening);
  readingPanel = {
    gutter: mountGutter(info.gutter ?? null, info.book, info.session, info.reading_id),
    strip: mountShotStrip(info.book),
  };
  updateSoundButton();
  showControls();
}

function mountGutter(initial, book, session, readingId) {
  const handle = app.querySelector(".gutter-handle");
  const automatic = app.querySelector(".gutter-controls small");
  const reset = app.querySelector(".gutter-controls button");
  let value = initial;
  let saved = initial;
  let pointer, origin, offset, resumeKeys;
  let keyTimer;
  let sending;
  let queued;
  let revision = 0;

  function draw(x) {
    value = x;
    const percent = Number(((x ?? 0.5) * 100).toFixed(2));
    handle.style.left = `${percent}%`;
    handle.classList.toggle("automatic", x === null);
    handle.setAttribute("aria-valuenow", percent);
    automatic.hidden = x !== null;
    reset.hidden = x === null;
  }

  function move(x) {
    revision++;
    draw(Number(Math.max(0.05, Math.min(0.95, x)).toFixed(4)));
  }

  function send(x) {
    if (!handle.isConnected || session == null || readingId == null) return;
    revision++;
    queued = x;
    sending ??= drain();
  }

  async function drain() {
    while (queued !== undefined && handle.isConnected) {
      const x = queued;
      queued = undefined;
      try {
        const result = await request("/api/reading/gutter", { book, session, reading_id: readingId, x });
        saved = result.gutter;
      } catch (error) {
        if (handle.isConnected) report(error);
      }
      revision++;
    }
    sending = undefined;
    if (handle.isConnected && pointer === undefined && keyTimer === undefined) draw(saved);
  }

  function saveKeys() {
    clearTimeout(keyTimer);
    keyTimer = setTimeout(() => {
      keyTimer = undefined;
      void send(value);
    }, 400);
  }

  handle.addEventListener("pointerdown", event => {
    if (busy || event.button !== 0 || pointer !== undefined) return;
    pointer = event.pointerId;
    origin = value;
    offset = event.clientX - handle.getBoundingClientRect().left - handle.offsetWidth / 2;
    handle.setPointerCapture(pointer);
    handle.focus({ preventScroll: true });
    resumeKeys = keyTimer !== undefined;
    clearTimeout(keyTimer);
    keyTimer = undefined;
  });
  handle.addEventListener("pointermove", event => {
    if (event.pointerId !== pointer) return;
    const image = handle.parentElement.getBoundingClientRect();
    move((event.clientX - offset - image.left) / image.width);
  });
  handle.addEventListener("pointerup", event => {
    if (event.pointerId !== pointer) return;
    pointer = undefined;
    if (value !== origin || resumeKeys) void send(value);
  });
  handle.addEventListener("lostpointercapture", event => {
    if (event.pointerId !== pointer) return;
    pointer = undefined;
    draw(origin);
    if (resumeKeys) saveKeys();
  });
  handle.addEventListener("keydown", event => {
    if (busy || pointer !== undefined || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    const step = event.shiftKey ? 0.01 : 0.001;
    move((value ?? 0.5) + (event.key === "ArrowRight" ? step : -step));
    saveKeys();
  });
  reset.addEventListener("click", () => {
    if (busy) return;
    clearTimeout(keyTimer);
    keyTimer = undefined;
    draw(null);
    handle.focus({ preventScroll: true });
    void send(null);
  });
  draw(initial);
  return {
    async flush() {
      const pending = keyTimer !== undefined || (pointer !== undefined && (value !== origin || resumeKeys));
      clearTimeout(keyTimer);
      keyTimer = undefined;
      if (pointer !== undefined) {
        const id = pointer;
        pointer = undefined;
        if (handle.hasPointerCapture(id)) handle.releasePointerCapture(id);
      }
      if (pending) send(value);
      await sending;
    },
    // 読書を始めた直後など、後から届いた撮影の回と読書の ID を使う。
    identify(nextSession, nextReadingId) {
      if (typeof nextSession === "string" && typeof nextReadingId === "string") {
        session = nextSession;
        readingId = nextReadingId;
      }
    },
    pollVersion: () => sending || pointer !== undefined || keyTimer !== undefined ? null : revision,
    update(x, version) {
      if (version === revision && !sending && pointer === undefined && keyTimer === undefined) {
        saved = x;
        draw(x);
      }
    },
  };
}

function mountShotStrip(book) {
  const strip = app.querySelector(".shot-strip");
  const cards = new Map();
  let signature;
  let latest;
  let lastRequest = -Infinity;
  let lastCount;
  let shownCount = 0;
  let lastImprovements;
  let manualScroll = -Infinity;
  let loading = false;
  const markManualScroll = () => { manualScroll = performance.now(); };
  for (const event of ["wheel", "touchmove", "pointerdown"]) {
    strip.addEventListener(event, markManualScroll, { passive: true });
  }
  strip.addEventListener("keydown", event => {
    if (["ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "PageDown", "PageUp", "Home", "End", " "].includes(event.key)) {
      markManualScroll();
    }
  });

  function render(result) {
    const nodes = [];
    const seen = new Set();
    const occurrences = new Map();
    latest = undefined;
    for (const row of result.items) {
      if (row.gap) {
        const gap = document.createElement("li");
        gap.className = row.kind === "skipped" ? "strip-gap skipped" : "strip-gap";
        gap.title = row.message ?? "";
        gap.textContent = `${row.label} ${row.kind === "skipped" ? "は未読" : "が抜けています"}`;
        nodes.push(gap);
        continue;
      }
      const version = `${row.shot}/${row.v}`;
      const occurrence = occurrences.get(version) ?? 0;
      occurrences.set(version, occurrence + 1);
      const key = `${version}/${occurrence}`;
      seen.add(key);
      let card = cards.get(key);
      if (!card) {
        card = document.createElement("li");
        card.innerHTML = `<img src="/book/${encodeURIComponent(book)}/raw/${encodeURIComponent(row.shot)}.jpg?v=${row.v}"
          loading="lazy" decoding="async" alt="見開き ${escape(row.shot)}">
          <div class="strip-caption"><span></span><small>${escape(row.shot)}</small><small class="strip-duplicate">二重</small></div>`;
        cards.set(key, card);
      }
      const isLatest = row.shot === result.latest;
      card.classList.toggle("strip-latest", isLatest);
      card.classList.toggle("strip-session", row.session);
      card.querySelector(".strip-duplicate").hidden = !row.duplicate;
      const labels = row.labels.map(label => label ?? "?").join("–");
      card.querySelector(".strip-caption span").textContent = row.pending ? "番号を読んでいます"
        : `p.${labels}${row.inferred ? "（推定）" : ""}`;
      if (isLatest) latest = card;
      nodes.push(card);
    }
    for (const key of cards.keys()) {
      if (!seen.has(key)) cards.delete(key);
    }
    const keep = new Set(nodes);
    for (const child of Array.from(strip.children)) {
      if (!keep.has(child)) child.remove();
    }
    nodes.forEach((node, index) => {
      if (strip.children[index] !== node) strip.insertBefore(node, strip.children[index] ?? null);
    });
  }

  return async info => {
    const now = performance.now();
    if (loading || (info.count === lastCount && info.improvements === lastImprovements && now - lastRequest < 3000)) return;
    loading = true;
    lastRequest = now;
    lastCount = info.count;
    lastImprovements = info.improvements;
    try {
      const result = await request("/api/reading/strip");
      if (!strip.isConnected) return;
      const next = JSON.stringify(result);
      const changed = next !== signature;
      if (changed) {
        render(result);
        signature = next;
      }
      if ((changed || info.count > shownCount) && performance.now() - manualScroll >= 5000) {
        latest?.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
      shownCount = info.count;
    } catch (error) {
      if (strip.isConnected) report(error);
    } finally {
      loading = false;
    }
  };
}

function showControls() {
  const controls = document.querySelector(".reading-controls");
  if (!controls) return;
  controls.classList.add("visible");
  clearTimeout(controlsTimer);
  controlsTimer = setTimeout(() => controls.classList.remove("visible"), 3500);
}

document.addEventListener("pointermove", showControls);
document.addEventListener("keydown", showControls);

function setText(selector, value) {
  const element = document.querySelector(selector);
  const text = String(value ?? "");
  if (element && element.textContent !== text) element.textContent = text;
}

function noticeText(attention) {
  if (Array.isArray(attention)) {
    if (!attention.length) return [];
    if (attention.length === 2 && typeof attention[0] === "string" && !attentionCopy[attention[0]]) {
      return attention;
    }
    return noticeText(attention[0]);
  }
  if (typeof attention === "string") return attentionCopy[attention] || [attention];
  if (!attention) return [];
  const fallback = attentionCopy[attention.code || attention.kind] || [];
  return [attention.title || attention.message || fallback[0],
    attention.instruction || attention.action || attention.detail || fallback[1]];
}

function updateReading(info, gutterVersion = readingPanel.gutter.pollVersion()) {
  const warning = document.querySelector(".warning");
  const [title, instruction] = noticeText(info.attention);
  const notice = title ? JSON.stringify([title, instruction]) : "";
  if (notice !== lastNotice) {
    setText(".warning strong", title);
    setText(".warning span", instruction);
    warning.hidden = !title;
    if (title) playSound(true);
    lastNotice = notice;
  }
  setText(".today-count b", info.today_pages);
  setText("#reading-page", info.bookmark?.label == null ? "—" : `p.${info.bookmark.label}`);
  setText(".capture-note", typeof info.note === "string" ? info.note : info.note?.message);
  setText(".camera-note", info.error || (info.camera === "opening" ? "カメラを準備しています" : ""));
  if (count !== null && info.count > count) {
    const dot = document.querySelector(".capture-dot");
    dot.classList.remove("captured");
    void dot.offsetWidth;
    dot.classList.add("captured");
    clearTimeout(flashTimer);
    flashTimer = setTimeout(() => dot.classList.remove("captured"), 600);
    const frame = document.querySelector(".camera-preview");
    frame.classList.remove("captured");
    void frame.offsetWidth;
    frame.classList.add("captured");
    clearTimeout(frameTimer);
    frameTimer = setTimeout(() => frame.classList.remove("captured"), 600);
    if (captureSound) playSound(false);
  }
  count = info.count;
  setText("#camera-state", detectorStates[info.state] || info.state || "待機中");
  setText("#camera-count", info.count);
  const preview = document.querySelector(".camera-preview");
  if (info.camera === "ready" && info.state !== null) {
    preview.onload = () => {
      const feed = preview.closest(".camera-feed");
      feed.style.setProperty("--preview-ratio", preview.naturalWidth / preview.naturalHeight);
      feed.hidden = false;
    };
    preview.src = `/preview.jpg?t=${Date.now()}`;
  }
  readingPanel.gutter.identify(info.session, info.reading_id);
  readingPanel.gutter.update(info.gutter ?? null, gutterVersion);
  void readingPanel.strip(info);
}

// 表紙で本を登録する（8-62）。段はサーバーの状態（/api/register）から描き分ける。
let reg = null;
let registering = false;
let openNewBookAfterShelf = false; // 登録の画面から手入力に移るとき、本棚を描いたあとにダイアログを開く

const newReg = () => ({ info: null, signature: "", book: null, loading: null, edit: null, id: null, error: "", sawActive: false });

function steps(active) {
  return `<ol class="steps" aria-label="手順">${["表紙", "裏表紙", "登録"].map((name, number) =>
    `<li class="${number < active ? "done" : number === active ? "now" : ""}" ${number === active ? 'aria-current="step"' : ""}><b>${"①②③"[number]}</b> ${name}</li>`).join("")}</ol>`;
}

function registerThumb(label, url) {
  return url
    ? `<figure class="thumb"><span class="cv"><img src="${escape(url)}" alt="撮れた${label}"></span><figcaption>${label}</figcaption></figure>`
    : `<figure class="thumb empty"><span class="cv ghost-cv"></span><figcaption>${label}</figcaption></figure>`;
}

const CAMERA_STAGES = ["mat", "front", "back"];

function cameraTexts(info) {
  const front = info.stage === "front";
  const ready = info.camera === "ready";
  if (info.stage === "mat") {
    const tag = info.camera === "error" ? "カメラを使えません" : !ready ? "カメラを準備しています" : "マットを覚えています";
    return { seen: false, tag, text: !ready ? tag : "カメラの下から本をどけて、何も置かずに待ってください。覚えないときは「今の画面を覚える」を押してください" };
  }
  const seen = ready && Boolean(info.armed);
  const tag = info.camera === "error" ? "カメラを使えません" : !ready ? "カメラを準備しています"
    : seen ? "本を見つけました" : "本を探しています";
  const guide = front ? "本を閉じたまま、表紙を上にしてカメラの下に置いてください"
    : "裏返して、裏表紙を上にして置いてください（バーコードが見えるように）";
  return { seen, tag, text: !ready ? tag : seen ? "動かさないでください" : guide };
}

function registerCamera(r) {
  const info = r.info;
  const cover = info.mode === "cover";
  const mat = info.stage === "mat";
  const texts = cameraTexts(info);
  const title = cover ? "表紙を撮り直す" : "新しい本を登録する";
  const lead = mat ? "最初に、何も置いていないマットを覚えます。"
    : "置くだけで撮れます。撮れないときは「撮る」を押してください。";
  const buttons = mat
    ? `${button("register-shoot", "今の画面を覚える", "primary")}${button("register-cancel", "やめる", "plain")}`
    : `${button("register-shoot", "撮る", "primary")}${button("register-retake", "撮り直す", "", "", `data-side="${info.stage}"`)}${button("register-retake", "マットを覚え直す", "plain", "", 'data-side="mat"')}${button("register-cancel", "やめる", "plain")}`;
  return `<section class="new">
    <header class="heading"><div><h1>${title}</h1><p>${lead}</p></div>${cover ? "" : steps(info.stage === "back" ? 1 : 0)}</header>
    <div class="cam-layout">
      <div class="cam" data-state="${texts.seen ? "seen" : "wait"}">
        <img class="cam-feed" alt="カメラの映像" hidden>
        <div class="cam-guide"></div>
        <span class="cam-tag">${escape(texts.tag)}</span>
      </div>
      <aside class="shots" aria-label="撮れた画像">
        ${registerThumb("表紙", info.images?.front)}${cover ? "" : registerThumb("裏表紙", info.images?.back)}
      </aside>
    </div>
    <p class="cam-msg" role="status">${escape(texts.text)}</p>
    <p class="form-error cam-error" role="status">${escape(info.error ?? "")}</p>
    <div class="actions">${buttons}</div>
  </section>`;
}

function registerLookup(r) {
  const info = r.info;
  const rows = [{ text: "表紙と裏表紙を撮りました", done: true }];
  if (info.isbn) rows.push({ text: `ISBN ${info.isbn} を読みました`, done: true });
  rows.push({ text: info.message || "書誌を調べています", done: false });
  return `<section class="new">
    <header class="heading"><div><h1>書誌を調べています</h1><p>そのままお待ちください。</p></div>${steps(2)}</header>
    <div class="pair">${registerBigThumb("表紙", info.images?.front)}${registerBigThumb("裏表紙", info.images?.back)}</div>
    <ol class="lookup" role="status" aria-label="進み具合">${rows.map(row => `<li class="${row.done ? "done" : ""}"><i aria-hidden="true"></i>${escape(row.text)}</li>`).join("")}</ol>
    <div class="actions">${button("register-cancel", "やめる", "plain")}</div>
  </section>`;
}

function registerBigThumb(label, url, caption = label) {
  return `<figure class="thumb big-thumb"><span class="cv">${url ? `<img src="${escape(url)}" alt="撮れた${label}">` : ""}</span><figcaption>${escape(caption)}</figcaption></figure>`;
}

function registerNeedsInput(r) {
  const info = r.info;
  const meta = info.meta ?? {};
  const weak = key => info.uncertain?.includes(key) || !meta[key];
  const field = (key, label, value) => `<label class="nb-field ${weak(key) ? "weak" : ""}">${label}
    <input name="${key}" value="${escape(value ?? "")}" maxlength="200" ${weak(key) ? `aria-describedby="weak-${key}"` : ""}>
    ${weak(key) ? `<small id="weak-${key}">確認してください</small>` : ""}</label>`;
  const sub = info.no_process ? "画像を送らない設定のため、書名を入れてください。"
    : info.error ? info.error : meta.title ? "表紙の文字から書名を読みました。" : "書名を読み取れませんでした。入れてください。";
  return `<section class="new nobarcode">
    <header class="heading"><div><h1>${info.isbn ? "書誌が見つかりませんでした" : "バーコードを読めませんでした"}</h1><p>${escape(sub)}</p></div>${steps(2)}</header>
    <div class="pair">${registerBigThumb("表紙", info.images?.front)}${registerBigThumb("裏表紙", info.images?.back, info.isbn ? "裏表紙" : "裏表紙（バーコードが見つかりません）")}</div>
    <form class="nb-form" data-form="reg-confirm">
      <label class="nb-field ${weak("title") ? "weak" : ""}">書名
        <input name="title" value="${escape(meta.title ?? "")}" maxlength="200" required ${weak("title") ? 'aria-describedby="weak-title"' : ""}>
        ${weak("title") ? '<small id="weak-title">確認してください</small>' : ""}</label>
      ${field("author", "著者", meta.author)}
      <label class="nb-field">総ページ数<input name="total_pages" type="number" min="1" step="1" placeholder="わかれば入れてください（あとでも可）"></label>
      <div class="form-error" role="status"></div>
      <div class="actions"><button type="submit" class="primary" aria-label="このまま登録する" ${meta.title ? "" : "disabled"}>このまま登録する</button>${button("register-retake", "もう一度裏表紙を撮る", "", "", 'data-side="back"')}${button("register-cancel", "やめる", "plain")}</div>
    </form>
  </section>`;
}

function registerDone(r) {
  const book = r.book;
  if (!book) return `<section class="new done"><p role="status">登録しています…</p></section>`;
  const weak = key => book.uncertain?.includes(key);
  const rows = [
    ["title", "書名", book.title], ["author", "著者", book.author], ["publisher", "出版社", book.publisher],
    ["total_pages", "総ページ数", book.total_pages],
  ].map(([key, label, value]) => r.edit === key
    ? `<div class="f-row editing"><dt>${label}</dt><dd><form class="inline-edit" data-form="reg-field" data-key="${key}">
        <input name="value" value="${escape(value ?? "")}" aria-label="${label}" ${key === "total_pages" ? 'type="number" min="1" step="1"' : 'maxlength="200"'} autofocus>
        <button type="submit" class="primary" aria-label="${label}を保存">保存</button>${button("reg-edit-cancel", "やめる", "plain small")}</form></dd></div>`
    : `<div class="f-row"><dt>${label}</dt><dd><span class="f-val ${weak(key) ? "weak" : ""}">${escape(value || "—")}</span>${weak(key)
      ? '<small class="weak-note">確認してください</small>' : ""}${button("reg-edit", "直す", "plain small", "", `data-key="${key}" aria-label="${label}を直す"`)}</dd></div>`);
  rows.push(`<div class="f-row"><dt>ISBN</dt><dd><span class="f-val">${escape(book.isbn || "—")}</span></dd></div>`);
  const id = r.id;
  rows.push(r.edit === "id"
    ? `<div class="f-row editing"><dt>本の ID</dt><dd><form class="inline-edit" data-form="reg-field" data-key="id">
        <input name="value" value="${escape(id)}" aria-label="本の ID" pattern="[A-Za-z0-9_\\-]+" autofocus>
        <button type="submit" class="primary" aria-label="本の ID を保存">保存</button>${button("reg-edit-cancel", "やめる", "plain small")}</form></dd></div>`
    : `<div class="f-row"><dt>本の ID</dt><dd><span class="f-val">${escape(id)}</span>${book.renamable
      ? button("reg-edit", "直す", "plain small", "", 'data-key="id" aria-label="本の ID を直す"') : ""}</dd></div>`);
  return `<section class="new done">
    <header class="heading"><div><h1>本棚に登録しました</h1><p>内容はあとからでも直せます。</p></div>${steps(3)}</header>
    <div class="done-body">
      ${coverBox(book, book.covers?.front && `${book.covers.front}&size=480`, "big", `${book.title}の表紙`)}
      <div class="fields-wrap"><dl class="fields">${rows.join("")}</dl>
        <p class="form-error" role="status">${escape(r.error)}</p></div>
    </div>
    <div class="actions">${button("read", "読み始める", "primary big-button", id)}${link(hash("detail", id), "本の詳細", "button")}${link(hash("shelf"), "本棚に戻る", "button")}</div>
  </section>`;
}

function registerBody(r) {
  const stage = r.info?.stage;
  if (CAMERA_STAGES.includes(stage)) return registerCamera(r);
  if (stage === "lookup") return registerLookup(r);
  if (stage === "needs_input") return registerNeedsInput(r);
  if (stage === "done") return registerDone(r);
  return "";
}

function registerFallback(r) {
  // 登録が済んだ（本がある）あとは、手入力のリンクを出さない。
  if (r.info?.stage === "done") return "";
  return `<p class="shelf-foot">${button("new", "カメラを使わずに書名を入れて登録する", "plain small")}</p>`;
}

function renderRegister() {
  if (!reg?.info) return;
  const camera = CAMERA_STAGES.includes(reg.info.stage);
  app.innerHTML = frame(`${registerBody(reg)}${registerFallback(reg)}`);
  if (camera) updateCamera(reg.info);
}

function updateCamera(info) {
  if (!CAMERA_STAGES.includes(info.stage)) return;
  const texts = cameraTexts(info);
  document.querySelector(".cam")?.setAttribute("data-state", texts.seen ? "seen" : "wait");
  setText(".cam-tag", texts.tag);
  setText(".cam-msg", texts.text);
  setText(".cam-error", info.error ?? "");
  const feed = document.querySelector(".cam-feed");
  if (feed && info.camera === "ready") {
    feed.onload = () => { feed.hidden = false; };
    feed.src = `/preview.jpg?t=${Date.now()}`;
  }
}

async function loadRegisteredBook(r, id) {
  if (r.loading === id) return;
  r.loading = id;
  try {
    const book = await request(`/api/book/info?${query({ book: id })}`);
    if (reg !== r) return;
    r.book = book;
    r.id = id;
    renderRegister();
  } catch (error) {
    r.loading = null;
    if (reg === r) report(error);
  }
}

function updateRegister(info) {
  const r = reg;
  if (!r) return;
  r.info = info;
  registering = Boolean(info.active);
  if (info.active) r.sawActive = true;
  if (!info.stage) {
    go("shelf", null, null, true);
    return;
  }
  if (info.stage === "done" && info.mode === "cover") {
    if (r.sawActive) showToast("表紙を撮り直しました");
    go("detail", info.result?.id ?? info.book, null, true);
    return;
  }
  if (info.stage === "done") {
    const id = r.id ?? info.result?.id;
    if (id && !r.book) loadRegisteredBook(r, id);
  }
  const camera = CAMERA_STAGES.includes(info.stage);
  const signature = JSON.stringify(camera ? [info.stage, info.mode, info.images]
    : [info.stage, info.message, info.images, info.error, info.meta, info.uncertain, info.isbn, info.source,
      info.no_process, r.book?.id]);
  if (signature !== r.signature) {
    if (r.edit && info.stage === "done") return;
    r.signature = signature;
    renderRegister();
  } else if (camera) {
    updateCamera(info);
  }
}

// 取り消せたら true。登録がもう終わっていた（取り消すものがない）ときは false。
async function cancelRegistration() {
  let cancelled = true;
  try {
    await request("/api/register/cancel", {});
  } catch (error) {
    if (!(error instanceof RequestError) || !error.message.includes("途中ではありません")) throw error;
    cancelled = false;
  }
  registering = false;
  return cancelled;
}

// 登録の画面から手入力へ移る。カメラでの登録を止めてから、本棚の手入力のダイアログを開く。
async function openManualFromRegister() {
  const r = reg;
  if (!r?.info || r.info.stage === "done") return;
  if (!(await cancelRegistration())) {
    // 実は完了していた。状態を読み直し、完了していれば完了画面を出す。ダイアログは開かない。
    const info = await request("/api/register");
    if (reg !== r) return;
    if (info.stage === "done") {
      updateRegister(info);
      return;
    }
  }
  openNewBookAfterShelf = true;
  go("shelf");
}

window.addEventListener("pagehide", () => {
  if (!registering) return;
  fetch("/api/register/cancel", {
    method: "POST", keepalive: true, body: "{}",
    headers: { "Content-Type": "application/json", "X-Scan-Token": token },
  }).catch(() => {});
});

const SHOT_ID = /^[0-9]{4}$/;
const RETURN_SCENE = /^#scene=(shelf|close|book|review|detail)(&|$)/;
const safeReturn = value => typeof value === "string" && RETURN_SCENE.test(value) ? value : "#scene=shelf";

function parseScene(params) {
  const name = params.get("scene");
  const found = {
    name: ["reading", "close", "book", "review", "capture", "detail", "register"].includes(name) ? name : "shelf",
    book: params.get("book"), session: params.get("session"), page: params.get("page"),
  };
  if (found.name === "detail" && !found.book) return { ...found, name: "shelf" };
  if (found.name !== "capture") return found;
  const kind = params.get("kind");
  const shot = params.get("shot");
  const after = params.get("after");
  const before = params.get("before");
  if (!found.book || !((kind === "retake" && SHOT_ID.test(shot ?? ""))
      || (kind === "fill" && SHOT_ID.test(after ?? "") && (!before || SHOT_ID.test(before))))) {
    return { ...found, name: "shelf" };
  }
  found.extra = kind === "retake"
    ? { kind, shot, return: safeReturn(params.get("return")) }
    : { kind, after, ...(before ? { before } : {}), return: safeReturn(params.get("return")) };
  return found;
}

function locationScene() {
  return parseScene(new URLSearchParams(location.hash.slice(1)));
}

function sceneKey(next) {
  return hash(next.name, next.book, next.session, next.page, next.extra);
}

function go(name, book, session, replace = false, page = null, extra = null) {
  const destination = hash(name, book, session, page, extra);
  goHash(destination, replace);
}

function goHash(destination, replace = false) {
  if (destination !== location.hash) {
    if (replace) history.replaceState(null, "", destination);
    else history.pushState(null, "", destination);
  }
  pendingHash = true;
  if (!busy) syncHash();
}


// 撮り直し・撮り足しの場面（8-57、8-58）
const spreadLabel = labels => !labels.length ? null
  : labels.length === 1 ? `p.${labels[0]}` : `p.${labels[0]}–${labels[labels.length - 1]}`;

function captureLabels(c, cells, pages) {
  const labelsOf = shot => cells.filter(cell => cell.shots.includes(shot)).map(cell => String(cell.label));
  if (c.kind === "retake") {
    c.spread = spreadLabel(labelsOf(c.shot));
    const reasons = {};
    for (const page of pages.filter(row => row.shot === c.shot)) {
      for (const kind of Object.keys(page.reasons ?? {})) reasons[kind] = true;
      for (const item of page.items ?? []) reasons[item.kind] = true;
    }
    c.reasons = Object.keys(reasons).map(kind => reasonNames[kind] ?? kind);
    return;
  }
  const gap = cells.filter(cell => cell.state === "gap" && cell.after_shot === c.after
    && (cell.before_shot ?? null) === (c.before ?? null)).map(cell => String(cell.label));
  c.gap = spreadLabel(gap);
  const previous = labelsOf(c.after);
  c.previous = previous.length ? previous[previous.length - 1] : null;
  c.beforeSpread = c.before ? spreadLabel(labelsOf(c.before)) : null;
  c.afterSpread = spreadLabel(previous);
}

async function loadCaptureContext(c) {
  const [book, reviewed] = await Promise.allSettled([
    request(`/api/book?${query({ book: c.book })}`), request(`/api/review?${query({ book: c.book })}`),
  ]);
  if (capture !== c) return;
  captureLabels(c, book.status === "fulfilled" ? book.value.bands.flatMap(band => band.cells) : [],
    reviewed.status === "fulfilled" ? reviewed.value.pages : []);
  c.ready = true;
  renderCapture(true);
}

function captureState(c) {
  const info = c.info;
  const result = c.result ?? (info?.result?.kind === c.kind ? info.result : null);
  const count = c.kind === "fill" ? (result?.shots?.length ?? 0) : (info?.count ?? 0) + (c.result?.done ? 1 : 0);
  const [title, instruction] = noticeText(info?.attention);
  return {
    error: c.error || result?.error || (info?.error ?? null), done: Boolean(c.result?.done),
    ended: Boolean(c.result), count: c.kind === "retake" ? Math.min(1, count) : count,
    armed: Boolean(info?.armed) || Boolean(c.result), opening: !c.started || (!c.result && info?.camera !== "ready"),
    attention: title ? [title, instruction].filter(Boolean).join("　") : "",
  };
}

function captureView() {
  const c = capture;
  const state = captureState(c);
  const id = encodeURIComponent(c.book);
  const picture = (shot, caption, alt) => `<figure><img src="/book/${id}/raw/${encodeURIComponent(shot)}.jpg"
    alt="${escape(alt)}"><figcaption>${escape(caption)}</figcaption></figure>`;
  const attention = `<p class="capture-attention" role="status" ${state.attention ? "" : "hidden"}>${escape(state.attention)}</p>`;
  let text;
  let pictures;
  let status;
  let stop;
  if (c.kind === "retake") {
    const label = c.spread ? `（${c.spread}）` : "";
    const reasons = c.reasons?.length
      ? `<ul class="reason-tags" aria-label="撮り直す理由">${c.reasons.map(name => `<li>${escape(name)}</li>`).join("")}</ul>` : "";
    status = state.error ? `撮り直しを反映できませんでした: ${state.error}`
      : state.done ? "撮れました。補正・OCR・再現をしています…"
      : state.count ? "撮れました。反映しています…"
      : !c.started || state.opening ? "カメラを準備しています"
      : state.armed ? "めくりを確認しました。止まったら撮ります" : "";
    text = `<h1>撮り直し　見開き ${escape(c.shot)}${escape(label)}</h1>
      <p class="capture-guide">この見開きを開いてください（いま開いているページは撮りません）</p>
      <p class="capture-status" role="status">${escape(status)}</p>
      ${state.done ? '<p class="capture-return" role="status">5 秒後に戻ります</p>' : ""}
      ${attention}${reasons}`;
    pictures = `<div class="spread-pair">${picture(c.shot, `前回の撮影　${c.shot}${label}　置くページの目印`, `前回の撮影 ${c.shot}`)}</div>`;
    stop = state.ended ? button("capture-back", "戻る", "primary") : button("capture-back", "撮り直しをやめる");
  } else {
    status = state.error ? `撮り足しできませんでした: ${state.error}`
      : state.count ? `撮れた枚数 ${state.count} 枚　続けて撮れます。終わったら「戻る」を押してください`
      : !c.started || state.opening ? "カメラを準備しています"
      : state.armed ? "めくりを確認しました。止まったら撮ります" : "見開きをマットの中央へ";
    const previous = c.previous ? `p.${c.previous} の次を開く` : "抜けた見開きを開く";
    text = `<h1>撮り足し${c.gap ? `　${escape(c.gap)}` : ""}</h1>
      <h2 class="capture-next" role="status">${state.count ? "撮れました" : escape(previous)}</h2>
      <p class="capture-guide">${state.count ? "補正・OCR・再現へ" : "いま開いているページは撮りません"}</p>
      <p class="capture-status" role="status">${escape(status)}</p>${attention}`;
    pictures = `<div class="spread-pair">
      ${picture(c.after, `前の見開き${c.afterSpread ? `　${c.afterSpread}` : ""}`, `前の見開き ${c.after}`)}
      ${c.before ? picture(c.before, `次の見開き${c.beforeSpread ? `　${c.beforeSpread}` : ""}`, `次の見開き ${c.before}`) : ""}
    </div>`;
    stop = button("capture-back", "戻る", state.count ? "primary" : "");
  }
  return `<section class="capture-scene"><div class="fill-panel">
    <div class="capture-text">${text}</div>${pictures}<div class="actions">${stop}</div>
  </div></section>`;
}

function renderCapture(force = false) {
  const c = capture;
  if (!c || scene?.name !== "capture") return;
  const signature = JSON.stringify([captureState(c), c.ready, c.spread, c.reasons, c.gap, c.previous]);
  if (!force && signature === c.signature) return;
  c.signature = signature;
  app.innerHTML = frame(captureView(), true);
  const state = captureState(c);
  if (c.kind === "retake" && state.done && !state.error && !returnTimer) {
    returnTimer = setTimeout(() => leaveCapture(), 5000);
  }
}

function updateCapture(info) {
  const c = capture;
  if (!c) return;
  const mine = info.phase === "reading" && info.kind === c.kind && info.book === c.book;
  if (mine) {
    c.started = true;
    c.info = info;
  } else if (info.phase !== "reading" && c.started && !c.result) {
    const result = info.result;
    const same = result && result.kind === c.kind && result.book === c.book
      && (c.kind === "fill" || result.shot === c.shot);
    c.result = same ? result : { kind: c.kind, done: false, error: "撮影が止まりました" };
  }
  renderCapture();
}

function mountCapture(next, begin) {
  const extra = next.extra;
  clearTimeout(returnTimer);
  returnTimer = null;
  const c = capture = {
    kind: extra.kind, book: next.book, shot: extra.shot, after: extra.after, before: extra.before ?? null,
    ret: safeReturn(extra.return), started: !begin, info: null, result: null, error: null, ready: false,
    signature: "",
  };
  document.body.classList.remove("dark");
  renderCapture(true);
  loadCaptureContext(c);
  if (!begin) return;
  const body = c.kind === "retake" ? { book: c.book, kind: c.kind, shot: c.shot }
    : { book: c.book, kind: c.kind, after_shot: c.after, before_shot: c.before };
  request("/api/capture/start", body).then(() => {
    c.started = true;
    renderCapture();
  }, error => {
    c.error = error instanceof RequestError ? error.message : "カメラの場面を始められませんでした";
    c.started = true;
    c.result = { kind: c.kind, done: false, error: c.error };
    renderCapture();
  });
}

// 撮影を止める。止められなかった（保存が終わらないなど）ときは、サーバーの状態を見て、
// 撮影が終わっていれば抜けてよい。まだ続いていればエラーを投げ、撮影の場面に残す。
async function stopCapture() {
  try {
    await request("/api/capture/stop", {});
  } catch (error) {
    if (!(error instanceof RequestError)) throw error;
    let info;
    try {
      info = await request("/api/reading");
    } catch {
      throw error;
    }
    if (info.phase === "reading" && (info.kind === "retake" || info.kind === "fill")) throw error;
  }
}

function leaveCapture() {
  const c = capture;
  if (!c) return;
  clearTimeout(returnTimer);
  returnTimer = null;
  action(async () => {
    await stopCapture();
    capture = null;
    goHash(c.ret);
  });
}

function preserveView(render) {
  const scroller = document.querySelector(".ledger-map, .close-rows");
  const scroll = scroller?.scrollTop ?? 0;
  const pageY = window.scrollY;
  const focusable = 'button, a, .pdf-paper select';
  const focused = app.contains(document.activeElement) && document.activeElement.matches(focusable)
    ? document.activeElement : null;
  const signature = element => [element.dataset.action, element.dataset.book, element.dataset.index,
    element.getAttribute("href"), element.name].join("|");
  const focus = focused ? signature(focused) : null;
  const confirming = quitTimer && scene.name === "shelf";
  app.innerHTML = render(data);
  const updated = document.querySelector(".ledger-map, .close-rows");
  if (updated) updated.scrollTop = scroll;
  window.scrollTo(0, pageY);
  if (confirming) setQuitPrompt();
  if (focus) [...app.querySelectorAll(focusable)].find(element => signature(element) === focus)?.focus({ preventScroll: true });
}

function updatePage(result) {
  if (document.querySelector("dialog[open]")) return;
  const key = JSON.stringify(result);
  if (key === dataKey) return;
  data = result;
  dataKey = key;
  if (scene.name === "shelf") {
    preserveView(shelf);
    fitShelf();
    if (openNewBookAfterShelf) {
      openNewBookAfterShelf = false;
      document.querySelector("#new-book")?.showModal();
    }
  }
  if (scene.name === "detail" && !detailUi.editing) preserveView(detailView);
  if (scene.name === "close") preserveView(closeView);
  if (scene.name === "review") updateReview(result);
  if (scene.name === "book") {
    const cells = data.bands.flatMap(band => band.cells);
    if (selected === null || !cells[selected]) {
      selected = Math.max(0, cells.findIndex(cell => cell.current));
    }
    preserveView(mapView);
    selectPage(selected);
  }
  clearMessage();
}

function pagePath({ name, book, session }) {
  if (name === "shelf") return "/api/shelf";
  if (name === "detail") return `/api/book/info?${query({ book: book || "" })}`;
  return `/api/${name}?${query({ book: book || "", ...(session ? { session } : {}) })}`;
}

// 登録や編集のあとに、いまの場面の内容を取り直して描き直す。
async function reloadPage() {
  const view = scene;
  const fresh = await request(pagePath(view));
  if (view !== scene) return;
  dataKey = "";
  updatePage(fresh);
}

function schedule(delay = 0) {
  clearTimeout(timer);
  if (!quitting && scene) timer = setTimeout(poll, delay);
}

async function poll() {
  const view = scene;
  const { name } = view;
  try {
    if (name === "capture") {
      const info = await request("/api/reading");
      if (view === scene && !busy) updateCapture(info);
    } else if (name === "reading") {
      const gutterVersion = readingPanel.gutter.pollVersion();
      const info = await request("/api/reading");
      if (view !== scene || busy) return;
      if (info.phase !== "reading") {
        active = null;
        go("shelf", null, null, true);
      } else {
        updateReading(info, gutterVersion);
      }
    } else if (name === "register") {
      const info = await request("/api/register");
      if (view === scene && !busy) updateRegister(info);
    } else {
      const result = await request(pagePath(view));
      if (view === scene && !busy) updatePage(result);
    }
  } catch (error) {
    if (view === scene && !busy) {
      // 開こうとした本がない（消えた）ときは、本棚に戻って知らせる。
      if (name === "detail" && !data && error instanceof RequestError) {
        showToast(error.message);
        go("shelf", null, null, true);
      } else {
        report(error);
      }
    }
  } finally {
    if (view === scene && !busy) schedule(["reading", "capture", "register"].includes(name) ? 500 : 5000);
  }
}

function enter(next, begin = false) {
  scene = next;
  currentKey = sceneKey(next);
  selected = null;
  review = null;
  clearTimeout(noteTimer);
  clearTimeout(returnTimer);
  returnTimer = null;
  if (next.name !== "capture") capture = null;
  if (next.name !== "reading") readingPanel = undefined;
  data = null;
  dataKey = "";
  detailUi = { face: "front", editing: false };
  reg = next.name === "register" ? newReg() : null;
  if (next.name !== "shelf") openNewBookAfterShelf = false;
  clearMessage();
  if (next.name === "reading") {
    mountReading(active);
  } else if (next.name === "capture") {
    mountCapture(next, begin);
  } else {
    document.body.classList.remove("dark");
    app.innerHTML = frame("", next.name === "shelf");
  }
  schedule();
}

async function action(work, onError = report) {
  if (busy || quitting) return;
  busy = true;
  clearTimeout(timer);
  clearMessage();
  try {
    await work();
  } catch (error) {
    onError(error);
  } finally {
    busy = false;
    if (pendingHash) syncHash();
    else schedule();
  }
}

function syncHash() {
  if (busy || quitting) return;
  pendingHash = false;
  action(async () => {
    let next = locationScene();
    if (active && next.name !== "reading") {
      try {
        await readingPanel?.gutter?.flush();
        await request("/api/reading/stop", {});
        active = null;
      } catch (error) {
        history.replaceState(null, "", hash("reading", active.book, active.session));
        throw error;
      }
      next = locationScene();
    }
    if (registering && next.name !== "register") {
      try {
        await cancelRegistration();
      } catch (error) {
        history.replaceState(null, "", currentKey);
        throw error;
      }
    }
    if (capture && next.name !== "capture") {
      try {
        await stopCapture();
      } catch (error) {
        // 止められなかったら、撮影の場面に残す。
        captureIntent = false;
        history.replaceState(null, "", currentKey);
        throw error;
      }
      capture = null;
    }
    const begin = captureIntent;
    captureIntent = false;
    if (next.name === "capture" && !begin && !(capture && capture.book === next.book)) {
      // 撮り直し・撮り足しは、画面の入口からだけ始める（再読み込みで二重に始めない）。
      next = parseScene(new URLSearchParams(safeReturn(next.extra.return).slice(1)));
    }
    if (next.name === "reading") {
      if (active) next = { name: "reading", book: active.book, session: active.session };
      else next = { name: "shelf" };
    }
    const canonical = sceneKey(next);
    if (location.hash !== canonical) history.replaceState(null, "", canonical);
    if (canonical !== currentKey) enter(next, begin);
  });
}

window.addEventListener("hashchange", () => {
  pendingHash = true;
  if (scene && !busy) syncHash();
});

async function startReading(id, mode, title) {
  const before = scene;
  const beforeData = data;
  currentKey = "";
  mountReading({ book: id, mode, title }, true);
  try {
    const started = await request("/api/reading/start", { book: id, mode });
    active = { ...started, title };
    if (!pendingHash) go("reading", started.book, started.session);
  } catch (error) {
    enter(before);
    if (beforeData) updatePage(beforeData);
    throw error;
  }
}

// 登録の開始はカメラを開き終えるまで返らない。先に登録の場面に移り、「カメラを起動しています」を出す。
async function startRegistration(body) {
  const before = scene;
  const beforeData = data;
  const key = location.hash;
  // 応答を待つ間にページを閉じても pagehide が取り消せるよう、要求を送る前に印を立てる。
  registering = true;
  history.pushState(null, "", sceneKey({ name: "register" }));
  enter({ name: "register" });
  clearTimeout(timer);
  app.innerHTML = frame('<section class="new"><p class="cam-msg" role="status">カメラを起動しています</p></section>');
  try {
    await request("/api/register/start", body);
  } catch (error) {
    registering = false;
    history.replaceState(null, "", key || sceneKey(before));
    enter(before);
    if (beforeData) updatePage(beforeData);
    throw error;
  }
}

function setQuitPrompt() {
  const control = document.querySelector('[data-action="quit"]');
  if (!control) return;
  const text = quitTimer ? "もう一度押すと終了" : "終了";
  control.textContent = text;
  control.setAttribute("aria-label", text);
}

function quit() {
  if (!quitTimer) {
    quitTimer = setTimeout(() => { quitTimer = null; setQuitPrompt(); }, 3000);
    setQuitPrompt();
    return;
  }
  clearTimeout(quitTimer);
  quitTimer = null;
  setQuitPrompt();
  action(async () => {
    await request("/api/quit", {});
    quitting = true;
    connection.hidden = true;
    message.hidden = true;
    app.innerHTML = frame('<section class="shelf"><header class="heading"><h1 role="status">終了しました</h1></header></section>', true);
  });
}

app.addEventListener("click", event => {
  const control = event.target.closest("[data-action]");
  if (!control) return;
  const id = control.dataset.book;
  switch (control.dataset.action) {
    case "new":
      if (reg) action(openManualFromRegister);
      else document.querySelector("#new-book").showModal();
      break;
    case "register-new":
      action(() => startRegistration({}));
      break;
    case "cover-retake":
      action(() => startRegistration({ book: id }));
      break;
    case "register-retake":
      action(async () => updateRegister(await request("/api/register/retake", { side: control.dataset.side })));
      break;
    case "register-shoot":
      // 次の撮影が終わるまで連打できないようにする（段が変わって描き直されると戻る）。
      control.disabled = true;
      action(async () => updateRegister(await request("/api/register/shoot", {})), (error) => {
        control.disabled = false;
        report(error);
      });
      break;
    case "register-cancel":
      action(async () => {
        const back = reg?.info?.mode === "cover" ? reg.info.book : null;
        await cancelRegistration();
        if (back) go("detail", back);
        else go("shelf");
      });
      break;
    case "reg-edit":
      if (reg) {
        reg.edit = control.dataset.key;
        reg.error = "";
        renderRegister();
      }
      break;
    case "reg-edit-cancel":
      if (reg) {
        reg.edit = null;
        renderRegister();
      }
      break;
    case "face":
      detailUi.face = control.dataset.index === "back" ? "back" : "front";
      {
        // 書誌を直している最中は、入力欄の値を控えて、作り直したあとに戻す。
        const typed = [...document.querySelectorAll('[data-form="edit"] [name]')].map(input => [input.name, input.value]);
        preserveView(detailView);
        for (const [name, value] of typed) {
          const input = document.querySelector(`[data-form="edit"] [name="${name}"]`);
          if (input) input.value = value;
        }
      }
      break;
    case "edit":
      detailUi.editing = true;
      preserveView(detailView);
      document.querySelector('[data-form="edit"] input')?.focus();
      break;
    case "cancel-edit":
      detailUi.editing = false;
      preserveView(detailView);
      break;
    case "ask-delete": {
      const dialog = document.querySelector("#delete-book");
      dialog.querySelector("form").reset();
      updateDeleteDialog();
      dialog.showModal();
      break;
    }
    case "batch":
      document.querySelector("#batch-book").showModal();
      break;
    case "cancel":
      control.closest("dialog").close();
      break;
    case "read": {
      const item = data?.books?.find(row => row.id === id) || data || reg?.book;
      action(() => startReading(id, "reading", item?.title));
      break;
    }
    case "stop":
      if (active) action(async () => {
        await readingPanel?.gutter?.flush();
        const result = await request("/api/reading/stop", {});
        active = null;
        go("close", result.book, result.session);
      });
      break;
    case "close":
      action(async () => {
        await request("/api/close/done", { book: id, session: data.session });
        go("shelf");
      });
      break;
    case "quit":
      quit();
      break;
    case "sound": {
      const settings = document.querySelector("#sound-settings");
      settings.hidden = !settings.hidden;
      control.setAttribute("aria-expanded", String(!settings.hidden));
      control.closest(".reading-controls").classList.toggle("menu-open", !settings.hidden);
      break;
    }
    case "enable-sound":
      initializeAudio();
      break;
    case "page":
      selectPage(Number(control.dataset.index));
      break;
    case "fill":
      captureIntent = true;
      go("capture", id, null, false, null, {
        kind: "fill", after: control.dataset.after,
        ...(control.dataset.before ? { before: control.dataset.before } : {}), return: currentKey,
      });
      break;
    case "capture-back":
      leaveCapture();
      break;
    case "retake-go":
      reviewGoRetake();
      break;
    case "retake-cancel":
    case "exclude-cancel":
      control.closest("dialog").close();
      break;
    case "review-exclude":
      reviewExclude();
      break;
    case "exclude-go":
      reviewGoExclude();
      break;
    case "mark":
    case "issue":
      if (review) reviewSelect(Number(control.dataset.index));
      break;
    case "decide":
      reviewDecide(control.dataset.decision);
      break;
    case "review-prev":
      reviewMove(-1);
      break;
    case "review-next":
      reviewMove(1);
      break;
  }
});

app.addEventListener("keydown", event => {
  const page = event.target.closest(".map-cell");
  if (!page) return;
  const across = matchMedia("(max-width: 640px)").matches ? 15 : 30;
  const delta = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -across, ArrowDown: across }[event.key];
  if (delta === undefined) return;
  event.preventDefault();
  selectPage(Number(page.dataset.index) + delta, true);
});

document.addEventListener("keydown", event => {
  if (scene?.name !== "review" || !review || review.finished || !review.queue.length) return;
  if (event.altKey || event.ctrlKey || event.metaKey || event.repeat || event.defaultPrevented) return;
  if (event.target.closest("input, textarea, select, dialog")) return;
  const key = event.key.toLowerCase();
  if (key === "enter" && event.target.closest("a, button, summary")) return;
  const name = { arrowleft: "previous", arrowright: "next", enter: "ok", r: "retake", s: "later", x: "exclude" }[key];
  if (!name) return;
  event.preventDefault();
  if (name === "previous") reviewMove(-1);
  else if (name === "next") reviewMove(1);
  else if (name === "exclude") reviewExclude();
  else reviewDecide(name);
});

app.addEventListener("change", event => {
  if (event.target.id === "capture-sound") captureSound = event.target.checked;
  if (event.target.closest("#delete-book")) updateDeleteDialog();
  if (event.target.matches(".pdf-paper select")) {
    const select = event.target;
    const item = data;
    const paper = select.value;
    if (busy || quitting) {
      select.value = item.paper;
      return;
    }
    action(async () => {
      const focused = document.activeElement === select;
      select.disabled = true;
      let result;
      try {
        result = await request("/api/book/update", { book: item.id, paper });
      } catch (error) {
        select.value = item.paper;
        throw error;
      } finally {
        select.disabled = false;
        if (focused && document.activeElement === document.body) select.focus({ preventScroll: true });
      }
      const changed = result.paper !== item.paper;
      item.paper = result.paper;
      if (result.finalize_requested) showToast(`PDF を ${result.paper} で作り直しています`);
      else if (changed && item.shot_count > 0) showToast("PDF は process.py で作り直してください");
      await reloadPage();
    });
  }
  if (event.target.matches("[data-sort]")) {
    shelfSort = event.target.value;
    try {
      localStorage.setItem("shelf-sort", shelfSort);
    } catch {
      // 保存できなくても、この画面の間は選んだ順で並べる。
    }
    shelfCols = 0;
    preserveView(shelf);
    fitShelf();
    document.querySelector("[data-sort]")?.focus();
  }
});

app.addEventListener("submit", event => {
  event.preventDefault();
  const form = event.target;
  const values = new FormData(form);
  const errorBox = form.querySelector(".form-error");
  const fail = error => { if (error instanceof RequestError && errorBox) errorBox.textContent = error.message; };
  if (errorBox) errorBox.textContent = "";
  switch (form.dataset.form) {
    case "batch": {
      const id = values.get("book");
      const item = data.books.find(row => row.id === id);
      form.closest("dialog").close();
      action(() => startReading(id, "batch", item.title));
      break;
    }
    case "new":
      action(async () => {
        const title = values.get("title");
        const total = values.get("total_pages");
        const id = values.get("id");
        const created = await request("/api/books", { title, ...(total ? { total_pages: Number(total) } : {}), ...(id ? { id } : {}) });
        form.closest("dialog").close();
        go("detail", created.id);
      }, fail);
      break;
    case "edit":
      action(async () => {
        const total = values.get("total_pages");
        await request("/api/book/update", {
          book: data.id, title: values.get("title"), author: values.get("author"),
          publisher: values.get("publisher"), total_pages: total ? Number(total) : null,
        });
        detailUi.editing = false;
        await reloadPage();
      }, fail);
      break;
    case "delete":
      action(async () => {
        const mode = values.get("how") === "permanent" ? "permanent" : "trash";
        const { id, title } = data;
        const result = await request("/api/book/delete", {
          book: id, mode, ...(mode === "permanent" ? { confirm_title: values.get("confirm_title") ?? "" } : {}),
        });
        form.closest("dialog").close();
        showToast(mode === "permanent" ? `『${title}』を完全に削除しました` : `『${title}』をごみ箱に移しました`,
          mode === "trash" ? result.undo : null, title);
        go("shelf");
      }, fail);
      break;
    case "reg-confirm": {
      const meta = reg?.info?.meta ?? {};
      action(async () => {
        const total = values.get("total_pages");
        updateRegister(await request("/api/register/confirm", {
          title: values.get("title"), author: values.get("author") ?? "", publisher: meta.publisher ?? "",
          isbn: meta.isbn ?? "", ...(total ? { total_pages: Number(total) } : {}),
        }));
      }, fail);
      break;
    }
    case "reg-field": {
      const r = reg;
      const key = form.dataset.key;
      const value = String(values.get("value") ?? "").trim();
      action(async () => {
        if (key === "id") {
          const renamed = await request("/api/book/rename", { book: r.id, new_id: value });
          r.id = renamed.id;
        } else {
          await request("/api/book/update", { book: r.id, [key]: key === "total_pages" ? (value ? Number(value) : null) : value });
        }
        r.book = await request(`/api/book/info?${query({ book: r.id })}`);
        r.edit = null;
        r.error = "";
        if (reg === r) renderRegister();
      }, error => {
        if (error instanceof RequestError) {
          r.error = error.message;
          renderRegister();
        }
      });
      break;
    }
  }
});

toastArea.addEventListener("click", event => {
  const control = event.target.closest('[data-action="undo"]');
  if (!control) return;
  const { undo, title } = control.dataset;
  action(async () => {
    await request("/api/book/restore", { undo });
    showToast(`『${title}』を元に戻しました`);
  });
});

app.addEventListener("input", event => {
  if (event.target.closest("#delete-book")) updateDeleteDialog();
  const confirm = event.target.closest('[data-form="reg-confirm"]');
  if (confirm && event.target.name === "title") {
    confirm.querySelector('[type="submit"]').disabled = !event.target.value.trim();
  }
});

// --book で起動したときは、その本の詳細を最初に開く。
async function openPreferred() {
  if (location.hash) return;
  try {
    const { books, preferred } = await request("/api/shelf");
    if (preferred && books.some(book => book.id === preferred)) {
      history.replaceState(null, "", hash("detail", preferred));
    }
  } catch {
    // 取れなければ本棚から始める。
  }
}

async function boot() {
  try {
    const status = await request("/api/status");
    if (status.phase === "reading" && (status.kind === "retake" || status.kind === "fill")) {
      const here = locationScene();
      const target = status.target ?? {};
      // 種別・本に加えて、撮る対象も一致するときだけ URL の情報を使う。合わなければサーバーの状態で復元する。
      const same = here.name === "capture" && here.book === status.book && here.extra?.kind === status.kind
        && (status.kind === "retake" ? here.extra.shot === target.shot
          : here.extra.after === target.after_shot && (here.extra.before ?? null) === (target.before_shot ?? null));
      const next = same ? here : {
        name: "capture", book: status.book,
        extra: status.kind === "retake" ? { kind: "retake", shot: target.shot, return: "#scene=shelf" }
          : { kind: "fill", after: target.after_shot, ...(target.before_shot ? { before: target.before_shot } : {}),
            return: "#scene=shelf" },
      };
      history.replaceState(null, "", sceneKey(next));
      enter(next, false);
      updateCapture(status);
    } else if (status.phase === "reading") {
      active = status;
      history.replaceState(null, "", hash("reading", status.book, status.session));
      enter({ name: "reading", book: status.book, session: status.session });
      updateReading(status);
    } else {
      const registration = await request("/api/register");
      if (registration.active) {
        // 登録の途中（別の画面を閉じたあとなど）なら、その続きの画面を開く。
        const next = { name: "register" };
        history.replaceState(null, "", sceneKey(next));
        enter(next);
        updateRegister(registration);
      } else {
        await openPreferred();
        syncHash();
      }
    }
  } catch (error) {
    report(error);
    setTimeout(boot, 5000);
  }
}

boot();
