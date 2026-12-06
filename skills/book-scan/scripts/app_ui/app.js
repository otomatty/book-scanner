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
  no_book: ["カメラが本を見失いました", "本をマットの中央に戻してください"],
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
const hash = (scene, book, session, page) => "#" + query({
  scene, ...(book ? { book } : {}), ...(session ? { session } : {}), ...(page ? { page } : {}),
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
let flashTimer;
let count = null;
let lastNotice = "";
let captureSound = false;
let audio;
let busy = false;
let pendingHash = false;
let quitting = false;
let review = null;
let noteTimer;

class RequestError extends Error {}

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
    connection.hidden = false;
    throw error;
  }
  connection.hidden = true;
  const result = await response.json();
  if (!response.ok) throw new RequestError(result.error);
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
  if (processing.last_error) return `<p class="processing-note">処理が止まりました: ${escape(processing.last_error)}</p>`;
  if (processing.running) {
    return `<p class="processing-note">いま: ${escape(stepNames[processing.step] ?? processing.step ?? "準備")}</p>`;
  }
  return "";
}

function readButton(item) {
  return button("read", item.has_shots ? "続きを読む" : "読み始める", "primary", item.id);
}

function shelfCard(item) {
  const bookmark = item.bookmark;
  const progress = item.total_pages === null
    ? `<div><strong>${item.pages} ページ撮影</strong></div>`
    : `<div><strong>${item.percent}%</strong><span>${item.pages} / ${item.total_pages} ページ</span></div>
       <progress value="${item.pages}" max="${item.total_pages}" aria-label="読書の進み具合"></progress>`;
  const counts = [["未読", item.unread], ["抜けの疑い", item.missing],
    ["処理の残り", item.processing_left], ["確認が必要", item.review]];
  const unclosed = item.unclosed;
  return `<article class="shelf-item">
    <div class="book-title"><span class="book-spine" aria-hidden="true">${escape(item.title.slice(0, 1))}</span>
      <div><h2>${escape(item.title)}</h2><p>栞 ${pageLabel(bookmark?.label)}
        ${bookmark?.next_label == null ? "" : `（次 ${pageLabel(bookmark.next_label)}）`}
        ／ 最終読書 ${dateLabel(item.last_read, true)}</p></div></div>
    <div class="book-progress">${progress}</div>
    <dl class="book-counts">${counts.map(([label, value]) => `<div><dt>${label}</dt><dd>${label === "確認が必要" && value >= 1
      ? `<a href="${escape(hash("review", item.id))}" class="button plain count-button" aria-label="確認が必要 ${value} ページを確認する">${value}</a>`
      : value}${label === "処理の残り" && item.processing?.running
      ? ' <small class="running">処理中</small>' : ""}</dd></div>`).join("")}</dl>
    ${unclosed ? link(hash("close", item.id, unclosed.session),
      `前回（${dateLabel(unclosed.ended_at || unclosed.started_at)}）の読み終えをまだ見ていません`, "button plain unclosed") : ""}
    <div class="actions">${readButton(item)}${link(hash("book", item.id), "1 冊の全体", "button plain")}</div>
  </article>`;
}

function shelf({ books, default_id }) {
  const setup = `<div class="actions">${button("new", "＋ 新しい本")}${button("quit", "終了", "plain")}</div>`;
  return frame(`<section class="shelf">
    ${heading("本棚", `読みかけの本 <b>${books.length}</b> 冊`, setup)}
    <div class="shelf-list">${books.map(shelfCard).join("")}</div>
    ${books.length ? button("batch", "まとめて撮る", "plain batch-entry") : ""}
    <dialog id="new-book" aria-labelledby="new-title"><h2 id="new-title">新しい本</h2>
      <form data-form="new">
        <label>書名<input name="title" required autofocus></label>
        <label>総ページ数（任意）<input name="total_pages" type="number" min="1" step="1"></label>
        <label>ID（任意）<input name="id" pattern="[A-Za-z0-9_\\-]+" placeholder="${escape(default_id)}"></label>
        <div class="form-error" role="status"></div>
        <div class="actions"><button type="submit" class="primary" aria-label="追加する">追加する</button>${button("cancel", "戻る")}</div>
      </form>
    </dialog>
    <dialog id="batch-book" aria-labelledby="batch-title"><h2 id="batch-title">まとめて撮る</h2>
      <form data-form="batch">
        <label>本を選ぶ<select name="book" autofocus>${books.map(item => `<option value="${escape(item.id)}">${escape(item.title)}</option>`).join("")}</select></label>
        <div class="form-error" role="status"></div>
        <div class="actions"><button type="submit" class="primary" aria-label="撮影を始める">撮影を始める</button>${button("cancel", "戻る")}</div>
      </form>
    </dialog>
  </section>`, true);
}

function closeView(item) {
  const missing = item.missing.length
    ? `<ul class="missing-list">${item.missing.map(gap =>
      `<li><strong>${escape(gap.label)}</strong><p>${escape(gap.message)}</p>
      ${gap.cause === "double_turn" && !gap.message?.includes("2 枚同時") ? "<p>2 枚同時にめくった可能性</p>" : ""}</li>`).join("")}</ul>`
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
  document.querySelector(".page-detail").innerHTML =
    `<strong>${pageLabel(cell.label)}${cell.inferred ? ' <span class="estimate-label">推定</span>' : ""}</strong><span>${escape(notes.join(" · "))}</span>${check}`;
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
  if (source) {
    return `<section class="paper-panel"><h2>元ページ</h2><div class="paper paper-source">${page.has_image
      ? `<img src="/book/${id}/pages/${name}.png" alt="元ページ ${escape(page.label ?? page.page)}">` : '<p class="paper-empty">元ページの画像がありません</p>'}${marks}</div></section>`;
  }
  return `<section class="paper-panel"><h2>再現</h2><div class="paper paper-render">${page.has_html
    ? `<iframe sandbox="allow-scripts" src="/book/${id}/html/${name}.html" title="再現 ${escape(page.label ?? page.page)}"></iframe>`
    : '<p class="paper-empty">まだ再現していません（処理中）</p>'}${marks}</div></section>`;
}

function reviewSummary() {
  const outcomes = Object.values(review.outcomes);
  const count = key => outcomes.filter(value => value === key).length;
  const text = review.queue.length
    ? `確認 ${outcomes.length} ページ: OK ${count("ok")}、あとで ${count("later")}、撮り直し ${count("retake")}`
    : "確認が必要なページはありません";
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
        <button type="button" data-action="decide" data-decision="ok" class="primary" aria-label="OK">OK <kbd>Enter</kbd></button>
        <button type="button" data-action="decide" data-decision="retake" aria-label="撮り直す">撮り直す <kbd>R</kbd></button>
        <button type="button" data-action="decide" data-decision="later" aria-label="あとで">あとで <kbd>S</kbd></button>
      </div>
      <span class="review-note" role="status">${escape(review.note)}</span>
      <button type="button" data-action="review-next" aria-label="次のページ" ${index === queue.length - 1 ? "disabled" : ""}>次 →</button>
    </div>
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
  review = { queue, index: Math.max(0, found), active: 0, sizes: {}, outcomes: {}, finished: false, note: "" };
}

function updateReview(result) {
  if (!review) {
    initReview(result, scene.page);
    renderReview();
    return;
  }
  const shown = review.queue[review.index];
  const before = JSON.stringify([shown, review.queue.length]);
  for (const fresh of result.pages) {
    const known = review.queue.findIndex(page => page.page === fresh.page);
    if (known >= 0) review.queue[known] = { ...fresh, decision: review.outcomes[fresh.page] ?? fresh.decision };
    else if (!review.finished) review.queue.push({ ...fresh });
  }
  if (JSON.stringify([review.queue[review.index], review.queue.length]) !== before) renderReview();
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

function reviewDecide(decision) {
  if (!review || review.finished || !DECISIONS.includes(decision)) return;
  const page = review.queue[review.index];
  if (!page) return;
  action(async () => {
    await request("/api/review/decide", { book: data.book, page: page.page, decision });
    page.decision = decision;
    review.outcomes[page.page] = decision;
    review.note = decision === "retake" ? "撮り直しは次の版で入ります" : "";
    if (review.index + 1 >= review.queue.length) review.finished = true;
    else review.index += 1;
    review.active = 0;
    renderReview();
    if (review.note) {
      clearTimeout(noteTimer);
      noteTimer = setTimeout(() => {
        review.note = "";
        const note = document.querySelector(".review-note");
        if (note) note.textContent = "";
      }, 3000);
    }
  });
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
    ${batch ? `<div class="batch-view">
      <img class="batch-preview" alt="カメラのプレビュー" hidden>
      <aside><span id="batch-state" role="status"></span><b>撮影 <span id="batch-count">0</span> 枚</b>
        <img id="batch-thumb" alt="最後に撮影した見開き" hidden></aside>
    </div>` : ""}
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
  updateSoundButton();
  showControls();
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

function updateReading(info) {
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
    if (captureSound) playSound(false);
  }
  count = info.count;
  if (info.mode === "batch") {
    setText("#batch-state", detectorStates[info.state] || info.state || "待機中");
    setText("#batch-count", info.count);
    const preview = document.querySelector(".batch-preview");
    if (info.camera === "ready" && info.state !== null) {
      preview.onload = () => { preview.hidden = false; };
      preview.src = `/preview.jpg?t=${Date.now()}`;
    }
    const thumbnail = document.querySelector("#batch-thumb");
    if (info.latest && thumbnail.dataset.shot !== info.latest) {
      thumbnail.onload = () => { thumbnail.hidden = false; };
      thumbnail.dataset.shot = info.latest;
      thumbnail.src = `/thumb/${encodeURIComponent(info.latest)}`;
    }
  }
}

function locationScene() {
  const params = new URLSearchParams(location.hash.slice(1));
  const name = params.get("scene");
  return {
    name: ["reading", "close", "book", "review"].includes(name) ? name : "shelf",
    book: params.get("book"), session: params.get("session"), page: params.get("page"),
  };
}

function go(name, book, session, replace = false, page = null) {
  const destination = hash(name, book, session, page);
  if (destination !== location.hash) {
    if (replace) history.replaceState(null, "", destination);
    else history.pushState(null, "", destination);
  }
  pendingHash = true;
  if (!busy) syncHash();
}

function preserveView(render) {
  const scroller = document.querySelector(".shelf-list, .ledger-map, .close-rows");
  const scroll = scroller?.scrollTop ?? 0;
  const focused = app.contains(document.activeElement) && document.activeElement.matches("button, a")
    ? document.activeElement : null;
  const signature = element => [element.dataset.action, element.dataset.book, element.dataset.index,
    element.getAttribute("href")].join("|");
  const focus = focused ? signature(focused) : null;
  const confirming = quitTimer && scene.name === "shelf";
  app.innerHTML = render(data);
  const updated = document.querySelector(".shelf-list, .ledger-map, .close-rows");
  if (updated) updated.scrollTop = scroll;
  if (confirming) setQuitPrompt();
  if (focus) [...app.querySelectorAll("button, a")].find(element => signature(element) === focus)?.focus({ preventScroll: true });
}

function updatePage(result) {
  if (document.querySelector("dialog[open]")) return;
  const key = JSON.stringify(result);
  if (key === dataKey) return;
  data = result;
  dataKey = key;
  if (scene.name === "shelf") preserveView(shelf);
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

function schedule(delay = 0) {
  clearTimeout(timer);
  if (!quitting && scene) timer = setTimeout(poll, delay);
}

async function poll() {
  const view = scene;
  const { name, book, session } = view;
  try {
    if (name === "reading") {
      const info = await request("/api/reading");
      if (view !== scene || busy) return;
      if (info.phase !== "reading") {
        active = null;
        go("shelf", null, null, true);
      } else {
        updateReading(info);
      }
    } else {
      const path = name === "shelf" ? "/api/shelf"
        : `/api/${name}?${query({ book: book || "", ...(session ? { session } : {}) })}`;
      const result = await request(path);
      if (view === scene && !busy) updatePage(result);
    }
  } catch (error) {
    if (view === scene && !busy) report(error);
  } finally {
    if (view === scene && !busy) schedule(name === "reading" ? 500 : 5000);
  }
}

function enter(next) {
  scene = next;
  currentKey = hash(next.name, next.book, next.session, next.page);
  selected = null;
  review = null;
  clearTimeout(noteTimer);
  data = null;
  dataKey = "";
  clearMessage();
  if (next.name === "reading") {
    mountReading(active);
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
        await request("/api/reading/stop", {});
        active = null;
      } catch (error) {
        history.replaceState(null, "", hash("reading", active.book, active.session));
        throw error;
      }
      next = locationScene();
    }
    if (next.name === "reading") {
      if (active) next = { name: "reading", book: active.book, session: active.session };
      else next = { name: "shelf" };
    }
    const canonical = hash(next.name, next.book, next.session, next.page);
    if (location.hash !== canonical) history.replaceState(null, "", canonical);
    if (canonical !== currentKey) enter(next);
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
      document.querySelector("#new-book").showModal();
      break;
    case "batch":
      document.querySelector("#batch-book").showModal();
      break;
    case "cancel":
      control.closest("dialog").close();
      break;
    case "read": {
      const item = data?.books?.find(row => row.id === id) || data;
      action(() => startReading(id, "reading", item?.title));
      break;
    }
    case "stop":
      if (active) action(async () => {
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
  const name = { arrowleft: "previous", arrowright: "next", enter: "ok", r: "retake", s: "later" }[key];
  if (!name) return;
  event.preventDefault();
  if (name === "previous") reviewMove(-1);
  else if (name === "next") reviewMove(1);
  else reviewDecide(name);
});

app.addEventListener("change", event => {
  if (event.target.id === "capture-sound") captureSound = event.target.checked;
});

app.addEventListener("submit", event => {
  event.preventDefault();
  const form = event.target;
  const values = new FormData(form);
  if (form.dataset.form === "batch") {
    const id = values.get("book");
    const item = data.books.find(row => row.id === id);
    form.closest("dialog").close();
    action(() => startReading(id, "batch", item.title));
  } else {
    const errorBox = form.querySelector(".form-error");
    errorBox.textContent = "";
    action(async () => {
      const title = values.get("title");
      const total = values.get("total_pages");
      const id = values.get("id");
      await request("/api/books", { title, ...(total ? { total_pages: Number(total) } : {}), ...(id ? { id } : {}) });
      form.closest("dialog").close();
    }, error => { if (error instanceof RequestError) errorBox.textContent = error.message; });
  }
});

async function boot() {
  try {
    const status = await request("/api/status");
    if (status.phase === "reading") {
      active = status;
      history.replaceState(null, "", hash("reading", status.book, status.session));
      enter({ name: "reading", book: status.book, session: status.session });
      updateReading(status);
    } else {
      syncHash();
    }
  } catch (error) {
    report(error);
    setTimeout(boot, 5000);
  }
}

boot();
