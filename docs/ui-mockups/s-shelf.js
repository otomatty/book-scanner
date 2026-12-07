(() => {
  "use strict";

  const D = window.shelfData;
  const app = document.querySelector("#app");
  const toastArea = document.querySelector("#toast-area");

  const scenes = {
    shelf: "本棚", "shelf-empty": "本棚（0 冊）", detail: "本の詳細", "detail-busy": "詳細（削除できない本）",
    "new-front": "登録 ① 表紙", "new-back": "登録 ② 裏表紙", "new-lookup": "登録 ③ 調べる",
    "new-done": "登録 完了", "new-nobarcode": "登録 バーコード不可"
  };
  const sorts = { recent: "最近読んだ順", registered: "登録順", title: "書名" };
  const BUSY_ID = "bridge";

  const state = {
    books: D.makeBooks(), sort: "recent", draft: null, toast: null, cols: 0
  };
  let scene = "shelf";
  let params = new URLSearchParams();
  let face = "front";
  let editing = false;
  let toastTimer;
  const timers = new Set();

  const esc = text => String(text ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  const later = (callback, ms) => {
    const timer = setTimeout(() => { timers.delete(timer); callback(); }, ms);
    timers.add(timer);
  };
  const find = id => state.books.find(book => book.id === id);
  const action = (name, label, kind = "", attrs = "") => `<button type="button" class="${kind}" data-action="${name}" ${attrs}>${label}</button>`;

  function parseHash() {
    const query = new URLSearchParams(location.hash.slice(1));
    const name = query.get("scene");
    return { name: Object.hasOwn(scenes, name) ? name : "shelf", query };
  }

  function go(hash) {
    if (location.hash === `#${hash}`) openScene();
    else location.hash = hash;
  }

  function openScene() {
    timers.forEach(clearTimeout);
    timers.clear();
    const parsed = parseHash();
    scene = parsed.name;
    params = parsed.query;
    face = "front";
    editing = false;
    if (scene === "new-front" && !params.get("book")) state.draft = D.makeDraft("found");
    if (scene === "new-nobarcode" && state.draft?.kind !== "nobarcode") {
      state.draft = D.makeDraft("nobarcode");
      state.draft.kind = "nobarcode";
    }
    if (scene === "new-lookup" && state.draft?.kind === "nobarcode") state.draft = D.makeDraft("found");
    if (!state.draft && /^new-/.test(scene)) state.draft = D.makeDraft("found");
    if (scene === "new-done") register();
    render();
    startTimeline();
  }

  function register() {
    const draft = state.draft;
    if (!draft.registered) {
      draft.registered = true;
      draft.shotAt = draft.registeredAt;
      while (state.books.some(book => book.id === draft.id)) draft.id += "-2";
      state.books.unshift(draft);
    }
  }

  // ---------- 共通の枠 ----------
  function frame(content, center = "本棚と本の登録") {
    const onShelf = scene === "shelf" || scene === "shelf-empty";
    return `<main class="frame">
      <nav class="topline" aria-label="画面の移動">
        ${onShelf ? '<a href="index.html">← 画面デザイン比較</a>' : '<a href="#scene=shelf">← 本棚</a>'}
        <span>${center}</span>
        ${onShelf ? '<a href="v2-tabs.html#scene=scan">まとめて撮る ↗</a>' : '<a href="index.html">画面デザイン比較 ↗</a>'}
      </nav>${content}</main>`;
  }

  function picker() {
    const first = state.books[0]?.id || "sample-a";
    const targets = {
      shelf: "shelf", "shelf-empty": "shelf-empty", detail: `detail&book=${first}`, "detail-busy": `detail&book=${BUSY_ID}`
    };
    const current = scene === "detail" && params.get("book") === BUSY_ID ? "detail-busy" : scene;
    const items = Object.entries(scenes).map(([key, label]) =>
      `<a href="#scene=${targets[key] || key}" ${current === key ? 'aria-current="page"' : ""}>${label}</a>`).join("");
    return `<details class="scene-picker"><summary>モック · 場面</summary><nav aria-label="モックの場面">${items}</nav></details>`;
  }

  function cover(book, extra = "") {
    return `<span class="cv ${extra}" style="--s:${D.FORMATS[book.format] || 1}">${D.cover(book)}</span>`;
  }

  // ---------- 本棚 ----------
  function sorted(list) {
    const copy = [...list];
    if (state.sort === "title") return copy.sort((a, b) => a.title.localeCompare(b.title, "ja"));
    if (state.sort === "registered") return copy.sort((a, b) => b.registeredAt.localeCompare(a.registeredAt));
    return copy.sort((a, b) => (b.lastRead || b.registeredAt).localeCompare(a.lastRead || a.registeredAt));
  }

  function columns() {
    const list = app.querySelector(".shelf-grid");
    if (!list) return 4;
    return Math.max(1, getComputedStyle(list).gridTemplateColumns.split(" ").length);
  }

  function shelfCells(list, cols) {
    const cells = list.map(book => {
      const reading = book.bookmark > 0 && book.bookmark < book.total;
      const mark = book.review > 0 || book.gaps > 0;
      const label = `${book.title}（${book.author}）`;
      return `<li class="slot"><a class="spine-link" href="#scene=detail&book=${esc(book.id)}" title="${esc(book.title)}" aria-label="${esc(label)}">
        ${cover(book)}${reading ? '<span class="ribbon-mark" aria-hidden="true"></span>' : ""}${mark ? '<span class="dot-mark" aria-hidden="true"></span>' : ""}</a></li>`;
    });
    cells.push(`<li class="slot"><a class="add-link" href="#scene=new-front" title="新しい本" aria-label="新しい本を登録する"><span class="cv add" style="--s:1"><b>＋</b><span>新しい本</span></span></a></li>`);
    while (cells.length % cols) cells.push('<li class="slot" aria-hidden="true"></li>');
    return cells.join("");
  }

  function shelf(empty) {
    const list = empty ? [] : sorted(state.books);
    const options = Object.entries(sorts).map(([key, label]) => `<option value="${key}" ${state.sort === key ? "selected" : ""}>${label}</option>`).join("");
    const body = empty
      ? `<div class="shelf-case empty-case"><div class="empty-body"><p>まだ本がありません。</p>${`<a class="button primary" href="#scene=new-front">表紙を撮って最初の本を登録する</a>`}</div><div class="plank" aria-hidden="true"></div></div>`
      : `<div class="shelf-case"><ul class="shelf-grid" aria-label="本棚">${shelfCells(list, state.cols || 4)}</ul></div>`;
    return frame(`<section class="shelf">
      <header class="heading"><div><h1>本棚</h1><p><b>${list.length}</b> 冊</p></div>
        <label class="sort">並び順 <select data-sort ${empty ? "disabled" : ""}>${options}</select></label></header>
      ${body}
      <ul class="legend" aria-label="印の意味">
        <li><span class="ribbon-mark sample" aria-hidden="true"></span>読みかけ（栞）</li>
        <li><span class="dot-mark sample" aria-hidden="true"></span>確認が必要、または抜けの疑い</li>
      </ul></section>`, "表紙の本棚");
  }

  // ---------- 詳細 ----------
  function detail() {
    const book = find(params.get("book")) || state.books[0];
    if (!book) return shelf(true);
    const busy = book.id === BUSY_ID;
    const known = book.total > 0;
    const percent = known ? Math.round(book.read / book.total * 100) : 0;
    const started = book.bookmark > 0;
    const edit = editing;
    const titleBlock = edit
      ? `<div class="edit-grid"><label>書名<input data-edit="title" value="${esc(book.title)}"></label>
          <label>著者<input data-edit="author" value="${esc(book.author)}"></label>
          <label>総ページ数<input data-edit="total" inputmode="numeric" value="${book.total ?? ""}"></label>
          <div class="actions">${action("save-edit", "保存する", "primary")}${action("cancel-edit", "やめる")}</div></div>`
      : `<h1 class="d-title">${esc(book.title)}</h1><p class="d-author">${esc(book.author)}</p>`;
    const reason = busy
      ? '<p class="reason" id="del-reason">この本は裏の処理中なので削除できません。処理が終わってから削除してください。読書中の本も同じです。</p>' : "";
    return frame(`<section class="detail">
      <div class="d-cover">
        <div class="d-face">${face === "front" ? cover(book, "big") : `<span class="cv big" style="--s:${D.FORMATS[book.format] || 1}">${D.back(book)}</span>`}</div>
        <div class="seg" role="group" aria-label="表紙と裏表紙">
          ${action("face:front", "表紙", "", `aria-pressed="${face === "front"}"`)}${action("face:back", "裏表紙", "", `aria-pressed="${face === "back"}"`)}
        </div>
        <p class="shot-date">撮影 ${D.fmtDate(book.shotAt)}</p>
      </div>
      <div class="d-main">
        ${titleBlock}
        <dl class="meta">
          <div><dt>出版社</dt><dd>${esc(book.publisher) || "—"}</dd></div>
          <div><dt>ISBN</dt><dd>${D.isbn(book) || "—"}</dd></div>
          <div><dt>総ページ数</dt><dd>${book.total ?? "—"}</dd></div>
          <div><dt>登録日</dt><dd>${D.fmtDate(book.registeredAt)}</dd></div>
        </dl>
        <section class="status" aria-label="読書の状態">
          <h2>読書の状態</h2>
          ${known ? `<div class="progress-line"><strong>${book.read} / ${book.total} ページ</strong><span>${percent}%</span></div>
          <progress value="${book.read}" max="${book.total}" aria-label="読んだページ"></progress>`
    : `<div class="progress-line"><strong>${book.read} ページ撮影</strong></div>`}
          <dl class="counts">
            <div><dt>栞</dt><dd>${started ? `p.${book.bookmark}` : "なし"}</dd></div>
            <div><dt>最後に読んだ日</dt><dd>${D.fmtDate(book.lastRead)}</dd></div>
            <div><dt>未読</dt><dd>${book.unreadPages}</dd></div>
            <div><dt>抜けの疑い</dt><dd>${book.gaps}</dd></div>
            <div><dt>確認が必要</dt><dd>${book.review}</dd></div>
            <div><dt>処理の残り</dt><dd>${book.pending}</dd></div>
          </dl>
        </section>
        <div class="actions main-actions">
          <a class="button primary big-button" href="r-quiet.html#scene=reading">${started ? "続きを読む" : "読み始める"}</a>
          <a class="button" href="r-quiet.html#scene=book">1 冊の全体</a>
          <a class="button ${book.review ? "" : "plain"}" href="r-quiet.html#scene=review">確認が必要なページ（${book.review}）</a>
        </div>
        <section class="files" aria-label="書き出したファイル">
          <h2>書き出したファイル</h2>
          <div class="actions">
            ${action("open-folder", `PDF${book.pdf ? "" : "（まだありません）"}`, "", book.pdf ? "" : "disabled")}
            ${action("open-folder", `Markdown${book.md ? "" : "（まだありません）"}`, "", book.md ? "" : "disabled")}
          </div>
        </section>
        <div class="actions edit-actions">
          ${action("edit", "書誌を直す", "", `aria-pressed="${edit}"`)}
          <a class="button" href="#scene=new-front&book=${esc(book.id)}">表紙を撮り直す</a>
        </div>
        <div class="danger-zone">
          ${action("ask-delete", "この本を削除する…", "danger", busy ? 'disabled aria-describedby="del-reason"' : "")}
          ${reason}
        </div>
      </div>
      ${deleteDialog(book)}
    </section>`, "本の詳細");
  }

  function deleteDialog(book) {
    return `<dialog id="del" aria-labelledby="del-title"><form method="dialog" data-del-form>
      <h2 id="del-title">『${esc(book.title)}』を削除します</h2>
      <p>次のものが消えます。</p>
      <ul class="del-list"><li>撮影した画像 ${book.shots} 枚</li><li>補正・OCR・再現の結果</li><li>PDF と Markdown</li><li>台帳</li></ul>
      <p class="del-size">ディスクの使用量 <b>${esc(book.disk)}</b></p>
      <fieldset class="del-choice"><legend class="sr">削除の方法</legend>
        <label><input type="radio" name="how" value="trash" checked> <span><b>ごみ箱に移す</b>（おすすめ）<small>元に戻せます。OS のごみ箱に入ります。</small></span></label>
        <label><input type="radio" name="how" value="perm"> <span><b>完全に削除する</b><small>元に戻せません。</small></span></label>
      </fieldset>
      <label class="perm-box" hidden>確認のため、書名を入力してください<input data-confirm-title autocomplete="off" placeholder="${esc(book.title)}"></label>
      <div class="actions end">${action("cancel-delete", "やめる")}${action("do-delete", "ごみ箱に移す", "primary", "data-do")}</div>
    </form></dialog>`;
  }

  // ---------- 登録 ----------
  function steps(active) {
    const names = ["表紙", "裏表紙", "登録"];
    return `<ol class="steps" aria-label="手順">${names.map((name, n) =>
      `<li class="${n < active ? "done" : n === active ? "now" : ""}" ${n === active ? 'aria-current="step"' : ""}><b>${"①②③"[n]}</b> ${name}</li>`).join("")}</ol>`;
  }

  function newCamera(kind) {
    const retake = find(params.get("book"));
    const draft = retake || state.draft;
    const isFront = kind === "front";
    const face = isFront ? D.cover(draft) : D.back(draft);
    const intro = isFront
      ? "本を閉じたまま、表紙を上にしてカメラの下に置いてください"
      : "裏返して、裏表紙を上にして置いてください（バーコードが見えるように）";
    const thumb = (art, label, ghost) => `<figure class="thumb ${ghost ? "ghost" : ""}"><span class="cv" style="--s:1">${art}</span><figcaption>${label}</figcaption></figure>`;
    const empty = '<figure class="thumb empty"><span class="cv ghost-cv"></span><figcaption>裏表紙</figcaption></figure>';
    const shots = isFront ? thumb(D.cover(draft), "表紙", true) + empty : thumb(D.cover(draft), "表紙", false) + thumb(D.back(draft), "裏表紙", true);
    return frame(`<section class="new">
      <header class="heading"><div><h1>${retake ? "表紙を撮り直す" : "新しい本を登録する"}</h1><p>${retake ? esc(retake.title) : "置くだけで撮れます。ボタンは要りません。"}</p></div>${steps(isFront ? 0 : 1)}</header>
      <div class="cam-layout">
        <div class="cam" id="cam" data-state="wait" aria-label="カメラの映像（モック）">
          <div class="mat"></div>
          <div class="cam-book ${isFront ? "" : "backface"}"><span class="cv" style="--s:1">${face}</span></div>
          <div class="cam-guide"></div><div class="flash"></div>
          <span class="cam-tag" id="cam-tag">本を探しています</span>
        </div>
        <aside class="shots" aria-label="撮れた画像">${shots}</aside>
      </div>
      <p class="cam-msg" id="cam-msg" role="status">${intro}</p>
      <div class="actions">${action("again", "撮り直す")}<a class="button plain" href="#scene=${retake ? `detail&book=${esc(retake.id)}` : "shelf"}">やめる</a></div>
    </section>`, "新しい本");
  }

  function newLookup() {
    const draft = state.draft;
    const rows = [
      "バーコードを読んでいます",
      `ISBN ${D.isbn(draft)} を読みました`,
      "書誌を調べています",
      "見つかりました"
    ];
    return frame(`<section class="new">
      <header class="heading"><div><h1>書誌を調べています</h1><p>そのままお待ちください。</p></div>${steps(2)}</header>
      <div class="pair"><figure class="thumb big-thumb"><span class="cv" style="--s:1">${D.cover(draft)}</span><figcaption>表紙</figcaption></figure>
        <figure class="thumb big-thumb"><span class="cv" style="--s:1">${D.back(draft)}</span><figcaption>裏表紙</figcaption></figure></div>
      <ol class="lookup" role="status" aria-label="進み具合">${rows.map((text, n) => `<li data-row="${n}" hidden><i aria-hidden="true"></i>${esc(text)}</li>`).join("")}</ol>
      <div class="actions"><a class="button plain" href="#scene=shelf">やめる</a></div>
    </section>`, "新しい本");
  }

  const field = (key, label, value, extra = "") => `<div class="f-row" data-key="${key}"><dt>${label}</dt><dd><span class="f-val">${value || "—"}</span>${extra}</dd></div>`;

  function newDone() {
    const draft = state.draft;
    const edit = params.get("edit");
    const row = (key, label, value) => edit === key
      ? `<div class="f-row editing" data-key="${key}"><dt>${label}</dt><dd><input data-field="${key}" value="${esc(value)}" aria-label="${label}">
          ${action("save-field:" + key, "保存", "primary")}</dd></div>`
      : field(key, label, esc(value), action("edit-field:" + key, "直す", "plain small", `aria-label="${label}を直す"`));
    return frame(`<section class="new done">
      <header class="heading"><div><h1>本棚に登録しました</h1><p>内容はあとからでも直せます。</p></div>${steps(3)}</header>
      <div class="done-body">
        ${cover(draft, "big")}
        <dl class="fields">
          ${row("title", "書名", draft.title)}${row("author", "著者", draft.author)}${row("publisher", "出版社", draft.publisher)}
          ${row("total", "総ページ数", draft.total ?? "")}
          <div class="f-row"><dt>ISBN</dt><dd><span class="f-val">${D.isbn(draft) || "—"}</span></dd></div>
          ${row("id", "本の ID", draft.id)}
        </dl>
      </div>
      <div class="actions"><a class="button primary big-button" href="r-quiet.html#scene=reading">読み始める</a><a class="button" href="#scene=shelf">本棚に戻る</a></div>
    </section>`, "新しい本");
  }

  function newNoBarcode() {
    const draft = state.draft;
    const weak = key => draft.weak?.includes(key);
    const input = (key, label, value) => `<label class="nb-field ${weak(key) ? "weak" : ""}">${label}
      <input data-nb="${key}" value="${esc(value)}" ${weak(key) ? 'aria-describedby="weak-' + key + '"' : ""}>
      ${weak(key) ? `<small id="weak-${key}">確認してください</small>` : ""}</label>`;
    return frame(`<section class="new nobarcode">
      <header class="heading"><div><h1>バーコードを読めませんでした</h1><p>表紙の文字から書名を読みました。</p></div>${steps(2)}</header>
      <div class="pair"><figure class="thumb big-thumb"><span class="cv" style="--s:1">${D.cover(draft)}</span><figcaption>表紙</figcaption></figure>
        <figure class="thumb big-thumb"><span class="cv" style="--s:1">${D.back(draft)}</span><figcaption>裏表紙（バーコードが見つかりません）</figcaption></figure></div>
      <div class="nb-form">
        ${input("title", "書名", draft.title)}${input("author", "著者", draft.author)}
        <label class="nb-field">総ページ数<input data-nb="total" inputmode="numeric" placeholder="わかれば入れてください（あとでも可）"></label>
      </div>
      <div class="actions">${action("register-nb", "このまま登録する", "primary")}<a class="button" href="#scene=new-back">もう一度裏表紙を撮る</a><a class="button plain" href="#scene=shelf">やめる</a></div>
    </section>`, "新しい本");
  }

  // ---------- 時間で進む場面 ----------
  function startTimeline() {
    const cam = document.querySelector("#cam");
    const tag = document.querySelector("#cam-tag");
    const msg = document.querySelector("#cam-msg");
    if (cam && (scene === "new-front" || scene === "new-back")) {
      const front = scene === "new-front";
      const retake = params.get("book");
      later(() => { cam.dataset.state = "seen"; tag.textContent = "本を見つけました"; msg.textContent = "動かさないでください"; }, 1500);
      later(() => {
        cam.dataset.state = "shot"; tag.textContent = "撮れました"; msg.textContent = "撮れました";
        document.querySelectorAll(".thumb.ghost").forEach(el => el.classList.remove("ghost"));
      }, 3200);
      later(() => {
        if (retake) {
          showToast(`『${find(retake)?.title || ""}』の表紙を撮り直しました`);
          go(`scene=detail&book=${retake}`);
        } else go(front ? "scene=new-back" : "scene=new-lookup");
      }, 4600);
    }
    if (scene === "new-lookup") {
      const rows = [...document.querySelectorAll(".lookup li")];
      const reveal = n => {
        rows.forEach((row, i) => {
          if (i <= n) row.hidden = false;
          row.classList.toggle("done", i < n || n === 3);
        });
      };
      reveal(0);
      [1400, 2800, 4200].forEach((ms, i) => later(() => reveal(i + 1), ms));
      later(() => go("scene=new-done"), 5800);
    }
  }

  // ---------- 知らせ ----------
  function showToast(message, undoId) {
    clearTimeout(toastTimer);
    state.toast = { message, undoId };
    drawToast();
    toastTimer = setTimeout(() => { state.toast = null; drawToast(); if (state.trash) state.trash = null; }, 9000);
  }

  function drawToast() {
    const t = state.toast;
    toastArea.innerHTML = t ? `<div class="toast" role="status"><span>${esc(t.message)}</span>${t.undoId ? '<button type="button" data-action="undo">元に戻す</button>' : ""}</div>` : "";
  }

  // ---------- 描画 ----------
  function render() {
    const views = {
      shelf: () => shelf(false), "shelf-empty": () => shelf(true), detail, "detail-busy": detail,
      "new-front": () => newCamera("front"), "new-back": () => newCamera("back"), "new-lookup": newLookup,
      "new-done": newDone, "new-nobarcode": newNoBarcode
    };
    document.body.dataset.scene = scene;
    if (scene === "detail-busy") { scene = "detail"; params.set("book", BUSY_ID); }
    app.innerHTML = `${views[scene]()}${picker()}`;
    if (scene === "shelf") fitShelf();
    document.title = `${scenes[scene] || "本棚"} | 書籍スキャン`;
  }

  function fitShelf() {
    const list = app.querySelector(".shelf-grid");
    if (!list) return;
    const cols = columns();
    if (cols !== state.cols) {
      state.cols = cols;
      list.innerHTML = shelfCells(sorted(state.books), cols);
    }
  }

  // ---------- 操作 ----------
  function readInputs(selector) {
    return Object.fromEntries([...app.querySelectorAll(selector)].map(el => [el.dataset.edit || el.dataset.field || el.dataset.nb, el.value.trim()]));
  }

  function deleteNow(book, permanent) {
    const index = state.books.indexOf(book);
    state.books.splice(index, 1);
    state.trash = permanent ? null : { book, index };
    go("scene=shelf");
    showToast(permanent ? `『${book.title}』を完全に削除しました` : `『${book.title}』をごみ箱に移しました`, !permanent);
  }

  function onAction(event) {
    const el = event.target.closest("[data-action]");
    if (!el || el.disabled) return;
    const [name, arg] = el.dataset.action.split(":");
    const book = find(params.get("book")) || state.books[0];
    switch (name) {
      case "face": {
        // 編集中は、入力欄の値を控えて、作り直したあとに戻す。
        const typed = [...app.querySelectorAll("[data-edit]")].map(input => [input.dataset.edit, input.value]);
        face = arg; render();
        for (const [key, value] of typed) {
          const input = app.querySelector(`[data-edit="${key}"]`);
          if (input) input.value = value;
        }
        app.querySelector(`[data-action="face:${arg}"]`)?.focus(); break;
      }
      case "edit": editing = !editing; render(); break;
      case "cancel-edit": editing = false; render(); break;
      case "save-edit": {
        const v = readInputs("[data-edit]");
        if (v.title) book.title = v.title;
        if (v.author) book.author = v.author;
        const total = parseInt(v.total, 10);
        if (total > 0) { book.total = total; book.read = Math.min(book.read, total); book.unreadPages = Math.max(0, total - book.read - book.gaps); }
        editing = false; render(); break;
      }
      case "open-folder": showToast("モックではフォルダを開きません"); break;
      case "ask-delete": app.querySelector("#del").showModal(); break;
      case "cancel-delete": app.querySelector("#del").close(); break;
      case "do-delete": {
        event.preventDefault();
        const dialog = app.querySelector("#del");
        const permanent = dialog.querySelector('[name="how"]:checked').value === "perm";
        if (permanent && dialog.querySelector("[data-confirm-title]").value.trim() !== book.title) return;
        dialog.close();
        deleteNow(book, permanent);
        break;
      }
      case "undo": {
        const trash = state.trash;
        if (trash) state.books.splice(Math.min(trash.index, state.books.length), 0, trash.book);
        state.trash = null; state.toast = null; drawToast(); clearTimeout(toastTimer);
        if (scene === "shelf") { state.cols = 0; render(); }
        break;
      }
      case "again": openScene(); break;
      case "edit-field": go(`scene=new-done&edit=${arg}`); break;
      case "save-field": {
        const v = readInputs("[data-field]")[arg];
        if (arg === "total") { const n = parseInt(v, 10); state.draft.total = n > 0 ? n : state.draft.total; }
        else if (v) state.draft[arg] = v;
        go("scene=new-done");
        break;
      }
      case "register-nb": {
        const v = readInputs("[data-nb]");
        const draft = state.draft;
        if (v.title) draft.title = v.title;
        if (v.author) draft.author = v.author;
        const total = parseInt(v.total, 10);
        if (total > 0) { draft.total = total; draft.unreadPages = total; }
        go("scene=new-done");
        break;
      }
    }
  }
  app.addEventListener("click", onAction);
  toastArea.addEventListener("click", onAction);

  app.addEventListener("submit", event => event.preventDefault());
  app.addEventListener("input", event => {
    const dialog = event.target.closest("#del");
    if (!dialog) return;
    updateDialog(dialog);
  });
  app.addEventListener("change", event => {
    if (event.target.matches("[data-sort]")) {
      state.sort = event.target.value; state.cols = 0; render();
      app.querySelector("[data-sort]").focus();
    } else if (event.target.closest("#del")) updateDialog(event.target.closest("#del"));
  });
  app.addEventListener("close", event => {
    if (event.target.id !== "del") return;
    event.target.querySelector('[value="trash"]').checked = true;
    event.target.querySelector("[data-confirm-title]").value = "";
    updateDialog(event.target);
  }, true);

  function updateDialog(dialog) {
    const permanent = dialog.querySelector('[name="how"]:checked').value === "perm";
    const book = find(params.get("book")) || state.books[0];
    const box = dialog.querySelector(".perm-box");
    const ok = dialog.querySelector("[data-do]");
    box.hidden = !permanent;
    ok.textContent = permanent ? "完全に削除する" : "ごみ箱に移す";
    ok.classList.toggle("danger-solid", permanent);
    ok.disabled = permanent && dialog.querySelector("[data-confirm-title]").value.trim() !== book.title;
  }

  window.addEventListener("hashchange", openScene);
  window.addEventListener("resize", () => { if (scene === "shelf") fitShelf(); });
  if ("fonts" in document) document.fonts.ready.then(() => { if (scene === "shelf") fitShelf(); });
  openScene();
})();
