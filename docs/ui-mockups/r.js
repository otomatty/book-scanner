(() => {
  "use strict";

  const { books, pageImage, spreadImage } = window.readingMock;
  const app = document.querySelector("#app");
  const design = document.body.dataset.design;
  const designs = { quiet: "静かな画面", ribbon: "本の帯をそっと出す", journal: "栞と読書日誌" };
  const scenes = { shelf: "本棚", reading: "読書中", alert: "知らせ", close: "読み終え", review: "確認", book: "1 冊の全体" };
  const states = {
    read: "読んだ", today: "今日読んだ", unread: "未読", gap: "抜けの疑い",
    processing: "処理中", review: "確認が必要"
  };
  const alerts = [
    ["カメラが本を見失いました", "本をマットの中央に戻してください"],
    ["本が画面の端にかかっています", "本をマットの中央に寄せてください"],
    ["照明が暗い", "本に照明を当ててください"]
  ];

  const numbers = (first, last) => Array.from({ length: Math.max(0, last - first + 1) }, (_, index) => first + index);
  const range = (first, last) => first === last ? `p.${first}` : `p.${first}–${last}`;
  const link = (scene, label, kind = "") => `<a class="button ${kind}" href="#scene=${scene}">${label}</a>`;
  const action = (name, label, kind = "", attrs = "") => `<button type="button" class="${kind}" data-action="${name}" ${attrs}>${label}</button>`;

  function addBook(data) {
    const captured = new Set(numbers(1, data.readThrough || 0));
    for (const { first, last } of data.history) {
      numbers(first, last).forEach(page => captured.add(page));
    }
    const gaps = new Set(data.gaps);
    gaps.forEach(page => captured.delete(page));
    const todayEntry = data.history.find(entry => entry.date === "12/06");
    const today = new Set(todayEntry
      ? numbers(todayEntry.first, todayEntry.last).filter(page => captured.has(page))
      : []);
    return {
      ...data, captured, today, gaps, processing: { ...data.processing }, issues: { ...data.issues },
      todayFirst: todayEntry?.first ?? data.bookmark + 1,
      skipped: data.skipped || [], captureStep: 0, nextPage: data.bookmark + 1
    };
  }

  const shelfBooks = books.map(addBook);
  let book = shelfBooks[0];
  let scene = "";
  let currentPage = book.bookmark;
  let selectedPage = 121;
  let reviewPage = 0;
  let activeIssue = 0;
  let captureNotice = "";
  let alertIndex = 0;
  let shownAlert = null;
  let job = null;
  let audio;
  let outputEnabled = false;
  let captureSound = false;
  let controlsTimer;
  const timers = new Set();

  function later(callback, ms) {
    const timer = setTimeout(() => {
      timers.delete(timer);
      callback();
    }, ms);
    timers.add(timer);
  }

  function sceneFromHash() {
    const value = new URLSearchParams(location.hash.slice(1)).get("scene");
    return Object.hasOwn(scenes, value) ? value : "shelf";
  }

  function go(destination) {
    const hash = `#scene=${destination}`;
    if (location.hash === hash) openScene(destination);
    else location.hash = hash;
  }

  function openScene(destination) {
    timers.forEach(clearTimeout);
    timers.clear();
    clearTimeout(controlsTimer);
    if (scene === "reading" || scene === "alert") captureNotice = "";
    scene = destination;
    job = null;
    shownAlert = scene === "alert" ? alerts[alertIndex++ % alerts.length] : null;
    if (scene === "review") {
      const pending = queue();
      if (!pending.includes(reviewPage)) reviewPage = pending[0];
      activeIssue = 0;
    }
    render();
    if (scene === "reading") later(tick, 6000);
    if (shownAlert) {
      playSound(true);
      later(() => go("reading"), 5000);
    }
  }

  function stateOf(item, page, detail = false) {
    if (item.gaps.has(page)) return "gap";
    if (!item.captured.has(page)) return "unread";
    if (detail && item.issues[page]) return "review";
    if (detail && item.processing[page]) return "processing";
    return item.today.has(page) ? "today" : "read";
  }

  function isEstimated(item, page) {
    return item.id === "A" && (page - 1) % 30 === 0;
  }

  function ribbon(item, first = 1, last = item.total, interactive = false, detail = false) {
    const tabPage = selectedPage >= first && selectedPage <= last ? selectedPage : first;
    const cells = numbers(first, last).map(page => {
      const state = stateOf(item, page, detail);
      const current = item === book && currentPage === page;
      const flags = `${state}${current ? " current" : ""}${isEstimated(item, page) ? " estimated" : ""}`;
      if (!interactive) return `<i class="${flags}"></i>`;
      const label = `${range(page, page)}${isEstimated(item, page) ? "（推定）" : ""} ${states[state]}`;
      return action(`page:${page}`, design === "quiet" ? page : "", flags,
        `title="${label}" aria-label="${label}" aria-pressed="${selectedPage === page}" tabindex="${tabPage === page ? 0 : -1}"`);
    });
    const attrs = interactive ? 'role="group"' : 'role="img"';
    return `<div class="ribbon" ${attrs} aria-label="${range(first, last)} のページの帯" style="--pages:${last - first + 1}">${cells.join("")}</div>`;
  }

  const queue = () => Object.keys(book.issues).map(Number);
  const pending = item => Object.keys(item.processing).length;
  const unread = item => item.total - item.captured.size - item.gaps.size;

  function heading(title, detail, extra = "") {
    return `<header class="heading"><div><h1>${title}</h1><p>${detail}</p></div>${extra}</header>`;
  }

  function frame(content) {
    const inShelf = scene === "shelf";
    return `<main class="frame">
      <nav class="topline" aria-label="画面の移動">
        ${inShelf ? '<a href="index.html">← 画面デザイン比較</a>' : '<a href="#scene=shelf">← 本棚</a>'}
        <span>${designs[design]}</span>
        ${inShelf ? '<a href="v2-tabs.html#scene=scan">まとめて撮る ↗</a>' : '<a href="index.html">画面デザイン比較 ↗</a>'}
      </nav>
      ${content}
    </main>`;
  }

  function historyFor(item) {
    if (!item.today.size) return item.history;
    const last = Math.max(...item.today, item.nextPage - 1);
    const today = { date: "12/06", first: item.todayFirst, last };
    return [today, ...item.history.filter(entry => entry.date !== today.date)];
  }

  function shelfItem(item) {
    const percent = Math.round(item.captured.size / item.total * 100);
    const counts = `<dl class="book-counts">
      <div><dt>未読</dt><dd>${unread(item)}</dd></div>
      <div><dt>抜けの疑い</dt><dd>${item.gaps.size}</dd></div>
      <div><dt>処理の残り</dt><dd>${pending(item)}</dd></div>
      <div><dt>確認が必要</dt><dd>${Object.keys(item.issues).length}</dd></div>
    </dl>`;
    const history = historyFor(item).map(entry => `<li><time>2026/${entry.date}</time><span>${range(entry.first, entry.last)}</span></li>`).join("");
    const latest = historyFor(item)[0];
    return `<article class="shelf-item">
      <div class="book-title"><span class="book-spine" aria-hidden="true">${item.id}</span><div>
        <h2>${item.title}</h2><p>栞 ${item.bookmark ? range(item.bookmark, item.bookmark) : "—"} <span>／</span> 最終読書 ${latest ? `12 月 ${Number(latest.date.slice(3))} 日` : "—"}</p>
      </div></div>
      <div class="book-progress"><div><strong>${percent}%</strong><span>${item.captured.size} / ${item.total} ページ</span></div>
        ${design === "ribbon" ? ribbon(item) : `<progress value="${item.captured.size}" max="${item.total}" aria-label="読書の進み具合"></progress>`}
      </div>
      ${design === "journal" ? `<ol class="history" aria-label="読書の日誌">${history || "<li>読書の記録なし</li>"}</ol>` : ""}
      ${counts}
      <div class="actions">${action(`read:${item.id}`, item.bookmark ? "続きを読む" : "読み始める", "primary")}${action(`book:${item.id}`, "1 冊の全体", "plain")}</div>
    </article>`;
  }

  function shelf() {
    return frame(`<section class="shelf">
      ${heading("本棚", `読みかけの本 <b>${shelfBooks.length}</b> 冊`, action("new", "＋ 新しい本"))}
      <div class="shelf-list">${shelfBooks.map(shelfItem).join("")}</div>
      <dialog id="new-book"><h2>新しい本</h2><p>「サンプルの技術書 D」を本棚に追加</p><div class="actions">${action("add", "追加する", "primary")}${action("cancel-new", "戻る")}</div></dialog>
    </section>`);
  }

  function warning() {
    if (!shownAlert) return "";
    const [title, instruction] = shownAlert;
    return `<div class="warning" role="alert"><strong>${title}</strong><span>${instruction}</span></div>`;
  }

  function readingStatus() {
    const count = `<span class="today-count">今日 <b>${book.today.size}</b> ページ</span>`;
    const feedback = `<span class="capture-dot" aria-hidden="true"></span><span class="capture-note" role="status">${captureNotice}</span>`;
    if (design === "journal") {
      return `<aside class="bookmark">
        <span class="bookmark-page">p.${Math.max(1, currentPage)}</span>
        <span class="today-count"><span>今日</span> <b>${book.today.size}</b> <span class="bookmark-unit">ページ</span></span>
        ${feedback}
        ${warning()}
      </aside>`;
    }
    return `${warning()}<div class="reading-count">${feedback}${count}</div>
      ${design === "ribbon" ? `<div class="reading-ribbon">${ribbon(book)}</div>` : ""}`;
  }

  function reading() {
    return `<main class="reading" aria-label="読書中">
      <div class="reading-controls">
        <a href="#scene=shelf">← 本棚</a>
        <div><b>${book.title}</b><span id="reading-page">p.${Math.max(1, currentPage)}</span></div>
        ${link("close", "今日はここまで")}
        ${action("sound", "音", "sound-toggle", 'aria-expanded="false" aria-controls="sound-settings"')}
        <div id="sound-settings" class="sound-settings" hidden>
          ${action("enable-sound", outputEnabled ? "音は有効" : "音を有効にする", "", outputEnabled ? "disabled" : "")}
          <label><input type="checkbox" id="capture-sound" ${captureSound ? "checked" : ""}> 撮れた音</label>
          <small>人の操作が必要なときに通知音</small>
        </div>
      </div>
      <div id="reading-status">${readingStatus()}</div>
    </main>`;
  }

  function closeRibbon(last) {
    const first = book.skipped[0]?.[0] ?? book.todayFirst;
    const marker = (from, to, label, kind) => {
      const left = (from - first) / (last - first + 1) * 100;
      const width = (to - from + 1) / (last - first + 1) * 100;
      return `<span class="range-marker ${kind}" style="--left:${left}%; --width:${width}%">${label}</span>`;
    };
    return `<div class="close-ribbon">
      <div class="range-markers">
        ${book.skipped.map(([from, to]) => marker(from, to, "未読", "unread")).join("")}
        ${book.gaps.size ? marker(122, 123, "抜けの疑い", "gap") : ""}
      </div>
      ${ribbon(book, first, last)}
      <div class="ribbon-ends"><span>p.${first}</span><span>p.${last}</span></div>
    </div>`;
  }

  function fillPanel() {
    const captured = job === "filled";
    return `<section class="fill-panel">
      <div><p class="kicker">撮り足し　p.122–123</p><h2 role="status">${captured ? "撮れました" : "p.121 の次を開く"}</h2>
        <p>${captured ? "補正・OCR・再現へ" : "見開きをマットの中央へ"}</p></div>
      <div class="spread-pair">
        <figure><img src="${spreadImage(120, 121)}" alt="前の見開き p.120–121"><figcaption>前の見開き　p.120–121</figcaption></figure>
        <figure><img src="${spreadImage(124, 125)}" alt="次の見開き p.124–125"><figcaption>次の見開き　p.124–125</figcaption></figure>
      </div>
      ${action("cancel-fill", captured ? "一覧に戻る" : "戻る")}
    </section>`;
  }

  function closeDay() {
    const last = Math.max(book.todayFirst, book.nextPage - 1);
    const readRange = book.today.size ? range(book.todayFirst, last) : "読書の記録なし";
    const duration = book.id === "A" ? "45 分" : book.today.size ? "1 分" : "—";
    const gaps = book.gaps.size ? "p.122–123" : "なし";
    const skipped = book.skipped.map(([first, end]) => range(first, end)).join("、") || "なし";
    const reviewCount = queue().length;
    return frame(`<section class="close-page">
      ${heading(design === "journal" ? "今日の日誌" : "今日はここまで", `2026 年 12 月 6 日 <span class="divider">／</span> ${book.title}`, link("book", "1 冊の全体", "plain"))}
      <div class="day-stats">
        <div><span>今日読んだ範囲</span><strong>${readRange}</strong></div>
        <div><span>読書時間</span><strong>${duration}</strong></div>
        <div><span>撮ったページ</span><strong>${book.today.size} <small>ページ</small></strong></div>
      </div>
      ${design === "ribbon" && book.today.size ? closeRibbon(last) : ""}
      ${job ? fillPanel() : `<div class="close-rows">
        <div class="close-row ${book.gaps.size ? "gap-row" : ""}"><h2>抜けの疑い</h2><div><strong>${gaps}</strong>${book.gaps.size ? "<p>前後は読んでいる見開き</p>" : ""}</div>
          ${book.gaps.size ? action("fill", "今開いて撮り足す", "warn") : ""}</div>
        <div class="close-row"><h2>未読</h2><div><strong>${skipped}</strong>${book.skipped.length ? "<p>拾い読みで飛ばした範囲。読んだときに撮れる</p>" : ""}</div></div>
        <div class="close-row"><h2>確認が必要</h2><div><strong>${reviewCount} ページ</strong>${reviewCount ? "<p>後で確認できる</p>" : ""}</div>
          ${reviewCount ? link("review", "今確認する") : ""}</div>
        <div class="close-row"><h2>処理の残り</h2><div><strong>${pending(book)} ページ</strong><p>補正 → OCR → 再現</p></div></div>
      </div>`}
      <footer class="close-footer"><div><b>エージェントへの要約</b><p>今日 ${book.today.size} ページ · 抜けの疑い ${gaps} · 未読 ${skipped} · 確認 ${reviewCount} ページ · 処理の残り ${pending(book)} ページ</p></div>${link("shelf", "本を閉じる", "primary")}</footer>
    </section>`);
  }

  function bookLedger() {
    const chapterCount = Math.ceil(book.total / 30);
    const chapterTitle = index => `第 ${index + 1} 章${book.chapters ? `　${book.chapters[index]}` : ""}`;
    const legend = Object.entries(states).map(([key, label]) => `<span><i class="${key}"></i>${label}</span>`).join("");
    let map;
    if (design === "ribbon") {
      map = `<div class="ledger-overview">${ribbon(book, 1, book.total, false, true)}</div>
        ${numbers(0, Math.ceil(book.total / 60) - 1).map(index => {
          const first = index * 60 + 1;
          const last = Math.min(book.total, first + 59);
          return `<div class="ledger-band"><span>${range(first, last)}</span>${ribbon(book, first, last, true, true)}</div>`;
        }).join("")}`;
    } else {
      map = numbers(0, chapterCount - 1).map(index => {
        const first = index * 30 + 1;
        const last = Math.min(book.total, first + 29);
        const chapterStates = numbers(first, last).map(page => stateOf(book, page, true));
        const count = key => chapterStates.filter(state => state === key).length;
        return `<div class="chapter"><div><h2>${chapterTitle(index)}</h2><span>${range(first, last)}${book.id === "A" ? ` · p.${first} 推定` : ""}</span></div>
          ${ribbon(book, first, last, true, true)}
          ${design === "journal" ? `<p>読んだ ${last - first + 1 - count("unread") - count("gap")}　未読 ${count("unread")}　抜けの疑い ${count("gap")}　処理中 ${count("processing")}　確認 ${count("review")}</p>` : ""}
        </div>`;
      }).join("");
    }
    const state = stateOf(book, selectedPage, true);
    const estimated = isEstimated(book, selectedPage);
    return frame(`<section class="ledger">
      ${heading("1 冊の全体", `${book.title} <span class="divider">／</span> 全 ${book.total} ページ`, link("reading", "続きを読む", "primary"))}
      <div class="legend">${legend}<span><i class="estimated"></i>推定（番号なし）</span></div>
      <div class="ledger-map">${map}</div>
      <div class="page-detail" aria-live="polite">
        <strong>${range(selectedPage, selectedPage)}${estimated ? ' <span class="estimate-label">推定</span>' : ""}</strong>
        <span>${states[state]}${book.processing[selectedPage] ? ` · ${book.processing[selectedPage]}` : ""}${book.issues[selectedPage] ? ` · ${book.issues[selectedPage].join("、")}` : ""}</span>
        ${state === "review" ? action(`issue:${selectedPage}`, "確認する") : ""}
        ${state === "gap" ? link("close", "読み終えの一覧へ") : ""}
      </div>
    </section>`);
  }

  function reviewPaper(source, reasons) {
    const title = source ? "元ページ" : "再現";
    const imageOnly = reviewPage === 54;
    return `<section class="paper-panel"><h2>${title}${!source && imageOnly ? " · 画像" : ""}</h2>
      <div class="paper"><img src="${pageImage(reviewPage, !source && !imageOnly, isEstimated(book, reviewPage))}" alt="${title} p.${reviewPage}">
        ${reasons.map((reason, index) => action(`mark:${index}`, index + 1, `mark mark-${index}`,
          `aria-label="${index + 1} ${reason}" aria-pressed="${activeIssue === index}"`)).join("")}
      </div></section>`;
  }

  function review() {
    const pages = queue();
    const reasons = book.issues[reviewPage];
    if (!reasons) return frame(`<section>${heading("確認済み", book.title, link("close", "読み終えの一覧へ"))}</section>`);
    const index = pages.indexOf(reviewPage);
    return frame(`<section class="review">
      ${heading(`確認 <span>p.${reviewPage}</span>`, `${book.title} <span class="divider">／</span> 後で確認できる`,
        `<div class="review-progress"><span>${index + 1} / ${pages.length} ページ</span><progress value="${index + 1}" max="${pages.length}" aria-label="確認の進み具合"></progress></div>`)}
      <div class="paper-comparison">${reviewPaper(true, reasons)}${reviewPaper(false, reasons)}</div>
      <div class="issue-list">${reasons.map((reason, mark) => action(`mark:${mark}`, `<b>${mark + 1}</b> ${reason}`, "", `aria-pressed="${activeIssue === mark}"`)).join("")}
        <span role="status">${job === "retaking" ? "撮り直し中" : job === "retaken" ? "撮り直し済み・再確認" : ""}</span></div>
      <div class="review-actions">
        ${action("previous", "← 前", "", index === 0 || job === "retaking" ? "disabled" : "")}
        <div class="actions">${action("ok", "OK <kbd>Enter</kbd>", "primary", job === "retaking" ? "disabled" : "")}
          ${action("retake", "撮り直す <kbd>R</kbd>", "", job === "retaking" ? "disabled" : "")}
          ${action("defer", "あとで <kbd>S</kbd>")}</div>
        ${action("next", "次 →", "", index === pages.length - 1 || job === "retaking" ? "disabled" : "")}
      </div>
    </section>`);
  }

  function render() {
    const dark = scene === "reading" || scene === "alert";
    document.body.classList.toggle("dark", dark);
    document.body.dataset.scene = scene;
    const views = { shelf, reading, alert: reading, close: closeDay, review, book: bookLedger };
    app.innerHTML = `${views[scene]()}
      <details class="scene-picker"><summary>モック · 場面</summary><nav aria-label="モックの場面">
        ${Object.entries(scenes).map(([key, label]) => `<a href="#scene=${key}" ${scene === key ? 'aria-current="page"' : ""}>${label}</a>`).join("")}
      </nav></details>`;
  }

  function tick() {
    const repeat = book.id === "A" && book.captureStep === 1;
    const first = book.nextPage;
    if (repeat) {
      currentPage = 115;
      captureNotice = "既に撮影済み";
    } else if (first <= book.total) {
      const last = Math.min(first + 1, book.total);
      for (const page of numbers(first, last)) {
        book.captured.add(page);
        book.today.add(page);
      }
      book.nextPage = last + 1;
      book.bookmark = currentPage = last;
      if (captureSound) playSound(false);
    }
    book.captureStep++;
    document.querySelector("#reading-page").textContent = `p.${Math.max(1, currentPage)}`;
    const status = document.querySelector("#reading-status");
    status.innerHTML = readingStatus();
    if (repeat) {
      later(() => {
        captureNotice = "";
        status.querySelector(".capture-note").textContent = "";
      }, 2700);
    } else if (first <= book.total) {
      const dot = status.querySelector(".capture-dot");
      dot.classList.add("captured");
      later(() => dot.classList.remove("captured"), 600);
    }
    if (book.nextPage <= book.total || (book.id === "A" && book.captureStep === 1)) later(tick, 6000);
  }

  function showControls() {
    const controls = document.querySelector(".reading-controls");
    if (!controls) return;
    controls.classList.add("visible");
    clearTimeout(controlsTimer);
    controlsTimer = setTimeout(() => controls.classList.remove("visible"), 3500);
  }

  function playSound(notification) {
    if (!outputEnabled || audio?.state !== "running") return;
    const start = audio.currentTime;
    for (const offset of notification ? [0, 0.23] : [0]) {
      const oscillator = audio.createOscillator();
      const gain = audio.createGain();
      const time = start + offset;
      oscillator.frequency.value = 440;
      gain.gain.setValueAtTime(0, time);
      gain.gain.linearRampToValueAtTime(0.045, time + 0.012);
      gain.gain.setValueAtTime(0.045, time + 0.13);
      gain.gain.linearRampToValueAtTime(0, time + 0.15);
      oscillator.connect(gain).connect(audio.destination);
      oscillator.start(time);
      oscillator.stop(time + 0.15);
    }
  }

  async function enableSound() {
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) return;
    audio ??= new Audio();
    await audio.resume();
    if (outputEnabled || audio.state !== "running") return;
    outputEnabled = true;
    const control = document.querySelector('[data-action="enable-sound"]');
    if (control) {
      control.textContent = "音は有効";
      control.disabled = true;
    }
    if (shownAlert) playSound(true);
  }

  function selectBook(id, destination) {
    book = shelfBooks.find(item => item.id === id);
    currentPage = book.bookmark;
    selectedPage = book.id === "A" ? 121 : Math.max(1, book.bookmark);
    reviewPage = 0;
    go(destination);
  }

  function selectPage(page) {
    selectedPage = page;
    render();
    app.querySelector(`[data-action="page:${page}"]`)?.focus({ preventScroll: true });
  }

  function startFill() {
    job = "filling";
    render();
    later(() => {
      for (const page of book.gaps) {
        book.captured.add(page);
        book.today.add(page);
        book.processing[page] = "補正";
      }
      book.gaps.clear();
      job = "filled";
      render();
      later(() => { job = null; render(); }, 1700);
    }, 2800);
  }

  function reviewAction(name, number) {
    const pages = queue();
    const index = pages.indexOf(reviewPage);
    if (name === "defer") { go("shelf"); return; }
    if (job === "retaking" || !pages.length) return;
    switch (name) {
      case "mark":
        activeIssue = number;
        render();
        app.querySelector(`.issue-list [data-action="mark:${number}"]`)?.focus();
        return;
      case "previous": reviewPage = pages[Math.max(0, index - 1)]; break;
      case "next": reviewPage = pages[Math.min(index + 1, pages.length - 1)]; break;
      case "ok":
        delete book.issues[reviewPage];
        reviewPage = pages[index + 1] ?? pages[index - 1];
        break;
      case "retake":
        job = "retaking";
        render();
        later(() => { job = "retaken"; render(); }, 1800);
        return;
    }
    activeIssue = 0;
    job = null;
    render();
  }

  app.addEventListener("click", event => {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const [name, value] = button.dataset.action.split(":");
    const number = Number(value);
    switch (name) {
      case "read": selectBook(value, "reading"); break;
      case "book": selectBook(value, "book"); break;
      case "page": selectPage(number); break;
      case "issue": reviewPage = number; go("review"); break;
      case "new": app.querySelector("#new-book").showModal(); break;
      case "cancel-new": app.querySelector("#new-book").close(); break;
      case "add":
        if (!shelfBooks.some(item => item.id === "D")) shelfBooks.push(addBook({
          id: "D", title: "サンプルの技術書 D", total: 120, bookmark: 0, history: []
        }));
        render();
        break;
      case "fill": startFill(); break;
      case "cancel-fill":
        timers.forEach(clearTimeout);
        timers.clear();
        job = null;
        render();
        break;
      case "sound": {
        const panel = app.querySelector("#sound-settings");
        panel.hidden = !panel.hidden;
        button.setAttribute("aria-expanded", String(!panel.hidden));
        break;
      }
      case "enable-sound": void enableSound(); break;
      default:
        if (scene === "review") reviewAction(name, number);
    }
  });

  app.addEventListener("change", event => {
    if (event.target.id === "capture-sound") captureSound = event.target.checked;
  });

  const firstInteraction = new AbortController();
  function enableSoundOnFirstInteraction() {
    firstInteraction.abort();
    void enableSound();
  }
  for (const type of ["pointerdown", "keydown"]) {
    document.addEventListener(type, enableSoundOnFirstInteraction, { signal: firstInteraction.signal });
  }

  document.addEventListener("pointermove", showControls);
  app.addEventListener("focusin", event => {
    if (event.target.closest(".reading-controls")) showControls();
  });
  document.addEventListener("keydown", event => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.repeat) return;
    const key = event.key.toLowerCase();
    if (scene === "book" && event.target.matches('[data-action^="page:"]')) {
      const offset = { arrowleft: -1, arrowright: 1, arrowup: -30, arrowdown: 30 }[key];
      if (offset) {
        event.preventDefault();
        const page = Number(event.target.dataset.action.split(":")[1]);
        const step = design === "ribbon" && Math.abs(offset) === 30 ? offset * 2 : offset;
        selectPage(Math.max(1, Math.min(book.total, page + step)));
      }
    }
    if (scene !== "review" || (key === "enter" && event.target.closest("a, button, summary"))) return;
    const name = { arrowleft: "previous", arrowright: "next", enter: "ok", r: "retake", s: "defer" }[key];
    if (name) {
      event.preventDefault();
      reviewAction(name);
    }
  });

  window.addEventListener("hashchange", () => openScene(sceneFromHash()));
  openScene(sceneFromHash());
})();
