(() => {
  "use strict";

  const { book, chapters, scenes, states, bookmark, pages } = window.BookMock;
  const app = document.querySelector("#app");
  const toastArea = document.querySelector("#toast-area");
  const narrow = matchMedia("(max-width: 840px)");
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const progressLink = "p-progress.html#state=running";
  const escape = value => String(value).replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
  const mark = name => `<span class="state-mark ${name}" aria-hidden="true">${escape(states[name].mark)}</span>`;
  const button = (action, label, kind = "", attrs = "") => `<button type="button" class="${kind}" data-action="${action}" ${attrs}>${escape(label)}</button>`;

  const messages = {
    read: "モックでは読書の画面に移りません",
    fill: "モックでは撮影の画面に移りません",
    review: "モックでは確認の画面に移りません",
    pdf: "モックでは PDF を開きません",
    markdown: "モックでは Markdown を開きません",
    edit: "モックでは書誌を変更しません",
    retake: "モックでは表紙を撮り直しません",
    delete: "モックでは本を削除しません",
  };

  let scene, entries, counts, reader, observer, drawer, picker;
  let view, layout, paperSize, toastTimer;
  let closeFocus = null;
  let scrollFrame = 0;
  let visible = new Set();
  const pageViews = new Map();

  function cover(back = false) {
    return `<svg class="book-cover" viewBox="0 0 240 320" role="img" aria-label="${escape(back ? "裏表紙" : `${book.title}の表紙`)}">
      <rect class="cover-base" width="240" height="320"/><path class="cover-spine" d="M12 0v320"/>
      ${back ? `<text class="cover-small" x="31" y="72">表と図でたどる、小さな行列の計算。</text>
        <path class="cover-rule" d="M31 92h178m-178 12h142m-142 12h167"/>
        <rect class="cover-label" x="117" y="257" width="92" height="36"/>
        <path class="cover-barcode" d="M123 263v13m5-13v13m7-13v13m4-13v13m6-13v13m4-13v13m8-13v13m4-13v13m8-13v13m4-13v13m7-13v13m5-13v13m9-13v13m6-13v13"/>
        <text class="cover-isbn" x="124" y="288">${escape(book.isbn)}</text>` : `
        <text class="cover-title" x="31" y="64"><tspan>やさしい</tspan><tspan x="31" dy="38">行列計算</tspan></text>
        <g class="cover-grid" transform="translate(35 193) skewX(-20)">
          <path d="M0 0h153m-153 22h153m-153 22h153m-153 22h153m-153 0V0m30 66V0m30 66V0m30 66V0m30 66V0m33 66V0"/>
          <path class="cover-vector" d="M0 66 120 0m-16 3 16-3-6 13M0 66h90m-11-6 11 6-11 6"/>
        </g>
        <text class="cover-small" x="31" y="294">${escape(book.author)}</text>`}
    </svg>`;
  }

  function scenePicker() {
    const links = Object.entries(scenes).map(([id, label]) => `
      <a href="#scene=${id}" ${id === scene ? 'aria-current="page"' : ""}>${escape(label)}</a>`).join("");
    return `<details class="scene-picker"><summary>モック · 場面</summary><nav aria-label="モックの場面">${links}</nav></details>`;
  }

  function toggleGroup(label, options, key, current) {
    return `<div class="book-toggle" role="group" aria-label="${label}">${options.map(([value, text]) =>
      button(key, text, "", `data-value="${value}" aria-pressed="${value === current}"`)).join("")}</div>`;
  }

  function header() {
    const firstTargets = { unread: 41, gap: 63, review: 23, processing: 85 };
    const badges = scene === "done" ? '<span class="finished-label">✓ 読了</span>' : scene === "empty" ? "" :
      Object.entries(firstTargets).map(([name, target]) => `<button type="button" class="book-badge ${name}" data-jump="${target}">
        ${mark(name)} ${escape(states[name].label)} <b>${name === "unread" ? entries.filter(page => page.band?.from === 41).length : counts[name]}</b>
      </button>`).join("");
    const readLabel = scene === "empty" ? "読み始める" : scene === "done" ? "読み返す" : `続きを読む（p.${bookmark + 1} から）`;
    return `<header class="book-header"><div class="book-header-inner">
      <div class="book-heading">
        <a class="shelf-back" href="s-shelf.html#scene=shelf">← 本棚</a>
        <div class="book-identity"><h1>${escape(book.title)}</h1><p>${escape(book.author)}</p></div>
        <div class="actions book-actions">${button("read", readLabel, "book-primary")}${button("info", "本の情報", "", 'aria-haspopup="dialog"')}</div>
      </div>
      ${scene === "empty" ? "" : `<div class="book-tools">
        <div class="book-badges">${badges}</div>
        <div class="book-toggles">
          ${toggleGroup("ページの表示", [["reproduction", "再現"], ["original", "元ページ"]], "view", view)}
          ${toggleGroup("ページの並べ方", [["spread", "見開き"], ["single", "1 ページ"]], "layout", narrow.matches ? "single" : layout)}
        </div>
      </div>`}
    </div></header>`;
  }

  function contents() {
    const chapterList = chapters.map(({ start, title }, index) => {
      const chapterPages = entries.filter(page => page.chapter === index);
      const read = chapterPages.filter(page => page.read).length;
      return `<li><button type="button" class="chapter-jump" data-jump="${start}" ${index === 0 ? 'aria-current="location"' : ""}>
        <span class="chapter-index">${index + 1}</span><span class="chapter-name">${escape(title)}</span><span class="chapter-page">p.${start}</span>
        <progress value="${read}" max="${chapterPages.length}" aria-label="${read} / ${chapterPages.length} ページ読んだ"></progress>
      </button></li>`;
    }).join("");
    const map = entries.map(page => {
      const label = `p.${page.number} ${states[page.state].label}${page.estimated ? "・推定" : ""}${page.bookmark ? "・栞" : ""}`;
      return `<button type="button" class="map-cell ${page.state}${page.estimated ? " is-estimated" : ""}" data-jump="${page.number}"
        ${page.number === 1 ? "" : 'tabindex="-1"'} aria-label="${escape(label)}" title="${escape(label)}">${mark(page.bookmark ? "bookmark" : page.state)}</button>`;
    }).join("");
    const legend = (scene === "done" ? ["read"] : Object.keys(states)).map(name => `<span>${mark(name)} ${escape(states[name].label)}</span>`).join("");
    return `<aside class="book-sidebar"><details class="contents" ${narrow.matches ? "" : "open"}>
      <summary>目次とページの地図</summary>
      <div class="contents-body">
        <nav aria-label="目次"><h2>目次</h2><ol>${chapterList}</ol></nav>
        <section class="page-map" aria-labelledby="map-heading">
          <h2 id="map-heading">ページの地図 <small>全 ${book.total} ページ</small></h2>
          <div class="map-cells" role="group" aria-label="矢印キーでページを選ぶ">${map}</div>
          <div class="map-ends"><span>p.1</span><span>p.${book.total}</span></div>
          <div class="book-legend">${legend}</div>
        </section>
      </div>
    </details></aside>`;
  }

  function pageShell(page) {
    const { number, state, estimated, review } = page;
    return `<article class="book-page ${state}" id="page-${number}" data-page="${number}" tabindex="-1" aria-label="p.${number}${estimated ? "（推定）" : ""}">
      <div class="paper">
        ${review ? `<div class="review-note"><span class="book-badge review" title="${escape(review)}">${mark("review")} 確認が必要</span>
          ${button("review", "確認する", "page-button", `aria-label="p.${number} を確認する（${escape(review)}）"`)}</div>` : ""}
        <div class="paper-content"></div>
        ${state === "processing" ? "" : button("page-view", view === "original" ? "再現" : "元ページ", "page-view page-button", `data-page="${number}" aria-label="p.${number} の${view === "original" ? "再現" : "元ページ"}に切り替える"`)}
      </div>
      <footer class="page-number${estimated ? " estimated-number" : ""}">p.${number}${estimated ? ' <span class="estimate-label">推定</span>' : ""}</footer>
    </article>`;
  }

  function pageBand({ from, state, text }) {
    return `<div class="page-band ${state}" id="page-${from}" tabindex="-1">
      ${mark(state)}<p>${escape(text)}</p>${state === "gap" ? button("fill", "撮り足す") : ""}
    </div>`;
  }

  function pageFlow() {
    return entries.map(page => {
      if (page.band) return page.number === page.band.from ? pageBand(page.band) : "";
      return pageShell(page) + (page.bookmark ? `<div class="bookmark-line">
        <span>${mark("bookmark")} ここまで読みました（12 月 8 日）</span>${button("read", "続きを読む")}</div>` : "");
    }).join("");
  }

  function diagram(page) {
    const end = 130 + page.number % 6 * 10;
    return `<svg class="page-diagram" viewBox="0 0 240 110" role="img" aria-label="格子の上の矢印">
      <path class="diagram-grid" d="M30 15h180m-180 20h180m-180 20h180m-180 20h180m-180 20h180M30 15v80m30-80v80m30-80v80m30-80v80m30-80v80m30-80v80m30-80v80"/>
      <path class="diagram-vector" d="M60 75 ${end} 24m-12 1 12-1-6 11M60 75h75m-8-6 8 6-8 6"/>
    </svg>`;
  }

  function reproduction(page) {
    const chapter = chapters[page.chapter];
    const offset = page.number - chapter.start;
    const heading = offset ? chapter.topics[(offset - 1) % chapter.topics.length] : chapter.title;
    const first = chapter.text[offset % chapter.text.length];
    const second = chapter.text[(offset + 1) % chapter.text.length];
    return `<div class="page-reproduction">
      <p class="running-head">第 ${page.chapter + 1} 章　${escape(chapter.title)}</p>
      <h2>${escape(heading)}</h2>
      <p>${escape(first)}</p>
      ${offset % 4 !== 3 ? `<div class="page-formula">${escape(chapter.formula)}</div>` : ""}
      <p>${escape(second)}</p>
      ${offset % 4 === 0 || offset % 4 === 2 ? `<figure>${diagram(page)}<figcaption>図 ${page.chapter + 1}.${offset + 1}　格子に沿って矢印を描く</figcaption></figure>` : ""}
      ${offset % 4 === 1 ? `<pre><code>row = [${2 + offset % 3}, 1]
col = [1, ${1 + offset % 5}]
result = sum(a * b for a, b in zip(row, col))</code></pre>` : ""}
    </div>`;
  }

  function original(page) {
    const lines = Array.from({ length: 12 }, (_, index) => `<i style="width:${58 + (page.number * 7 + index * 13) % 41}%"></i>`);
    return `<div class="original-photo ${page.number % 2 ? "tilt-left" : "tilt-right"}" role="img" aria-label="p.${page.number} の元ページ（撮影イメージ）">
      <div class="photo-heading"></div>${lines.slice(0, 6).join("")}
      ${page.number % 3 === 0 ? diagram(page) : '<div class="photo-formula"></div>'}
      ${lines.slice(6).join("")}
    </div>`;
  }

  function mountPage(shell) {
    const page = entries[Number(shell.dataset.page) - 1];
    const content = shell.querySelector(".paper-content");
    if (page.state === "processing") {
      content.innerHTML = `<div class="processing-page"><div class="photo-preview" aria-hidden="true">${original(page)}</div>
        <div class="processing-note"><p>${mark("processing")} 再現を作っています（見た目の補正）</p><a href="${progressLink}">処理の進み具合 ↗</a></div></div>`;
      return;
    }
    content.innerHTML = (pageViews.get(page.number) ?? view) === "original" ? original(page) : reproduction(page);
  }

  function unmountPage(shell) {
    if (!visible.has(shell) && !shell.contains(document.activeElement)) shell.querySelector(".paper-content").replaceChildren();
  }

  function watchPages() {
    observer = new IntersectionObserver(items => {
      for (const { target, isIntersecting } of items) {
        const content = target.querySelector(".paper-content");
        if (isIntersecting) {
          visible.add(target);
          if (!content.hasChildNodes()) mountPage(target);
        } else {
          visible.delete(target);
          unmountPage(target);
        }
      }
    }, { root: reader, rootMargin: "480px 0px" });
    reader.querySelectorAll(".book-page").forEach(shell => observer.observe(shell));
  }

  function updateChapter() {
    scrollFrame = 0;
    if (!entries.length) return;
    const threshold = reader.getBoundingClientRect().top + 42;
    const active = chapters.findLast(({ start }) => document.getElementById(`page-${start}`).getBoundingClientRect().top <= threshold) ?? chapters[0];
    app.querySelectorAll(".chapter-jump").forEach(item => {
      if (Number(item.dataset.jump) === active.start) item.setAttribute("aria-current", "location");
      else item.removeAttribute("aria-current");
    });
  }

  function jump(number) {
    const entry = entries[number - 1];
    if (!entry) return;
    const target = document.getElementById(`page-${entry.target}`);
    if (target.matches(".book-page") && !target.querySelector(".paper-content").hasChildNodes()) mountPage(target);
    if (narrow.matches) app.querySelector(".contents").open = false;
    target.focus({ preventScroll: true });
    reader.scrollTo({ top: reader.scrollTop + target.getBoundingClientRect().top - reader.getBoundingClientRect().top - 20,
      behavior: reducedMotion.matches ? "instant" : "smooth" });
  }

  function setLayout() {
    const effective = narrow.matches ? "single" : layout;
    reader.dataset.layout = effective;
    app.querySelectorAll('[data-action="layout"]').forEach(item => {
      item.disabled = narrow.matches && item.dataset.value === "spread";
      item.setAttribute("aria-pressed", String(item.dataset.value === effective));
    });
    updateChapter();
  }

  function updatePageView(control) {
    const shell = control.closest(".book-page");
    const number = Number(control.dataset.page);
    const current = pageViews.get(number) ?? view;
    const label = current === "original" ? "再現" : "元ページ";
    control.textContent = label;
    control.setAttribute("aria-label", `p.${number} の${label}に切り替える`);
    if (visible.has(shell) || shell.querySelector(".paper-content").hasChildNodes()) mountPage(shell);
  }

  function fileLink(format, available) {
    return available ? `<a class="button" href="#" data-action="${format.toLowerCase()}">${format}</a>` :
      `<span class="file-unavailable">${format}（まだありません）</span>`;
  }

  function infoPanel() {
    const started = scene !== "empty";
    const done = scene === "done";
    const read = entries.filter(page => page.read).length;
    const registered = started ? book.registered : "2026 年 12 月 9 日";
    const rows = (data, uncertain = []) => data.map(([label, value]) => `<div><dt>${escape(label)}</dt><dd>${uncertain.includes(label)
      ? `<span class="uncertain">${escape(value)}</span> <small>確認してください</small>` : escape(value)}</dd></div>`).join("");
    return `<dialog class="info-drawer" aria-labelledby="info-title"><section class="info-panel">
      <header class="info-heading"><h2 id="info-title">本の情報</h2>${button("close", "閉じる", "", "autofocus")}</header>
      <div class="info-body">
        <div class="info-cover"><div class="info-face">${cover()}</div>
          ${toggleGroup("表紙と裏表紙", [["front", "表紙"], ["back", "裏表紙"]], "face", "front")}
          <small>表紙の撮影　${escape(started ? book.shot : registered)}</small>
        </div>
        <dl class="info-table">${rows([["書名", book.title], ["著者", book.author], ["出版社", book.publisher],
          ["ISBN", book.isbn], ["総ページ数", book.total], ["登録日", registered]], book.uncertain)}</dl>
        <section class="info-section"><h3>読書の状態</h3>
          <div class="info-progress"><strong>${read} / ${book.total} ページ</strong><span>${Math.round(read / book.total * 100)}%</span></div>
          <progress value="${read}" max="${book.total}" aria-label="読んだページ"></progress>
          <dl class="info-table">${rows([["栞", started && !done ? `p.${bookmark}` : "なし"],
            ["最後に読んだ日", started ? "2026 年 12 月 8 日" : "まだ読んでいません"],
            ["未読", started ? counts.unread : book.total], ["抜けの疑い", counts.gap],
            ["確認が必要", counts.review], ["処理の残り", counts.processing]])}</dl>
          <div class="actions">
            ${button("read", started ? (done ? "読み返す" : "続きを読む") : "読み始める")}
            <button type="button" data-action="overview">1 冊の全体</button>
            ${button("review-jump", `確認が必要なページ（${counts.review}）`, "", counts.review ? "" : "disabled")}
          </div>
        </section>
        <section class="info-section"><h3>書き出したファイル</h3>
          <div class="actions">${fileLink("PDF", done)}${fileLink("Markdown", done)}</div>
          <label class="paper-size">PDF の用紙 <select data-paper-size>${["A4", "A5", "B5（JIS）", "Letter"].map(size => `<option>${size}</option>`).join("")}</select></label>
        </section>
        <section class="info-section info-management">
          <a class="button" href="${progressLink}">処理の進み具合 ↗</a>
          <div class="actions">${button("edit", "書誌を直す")}${button("retake", "表紙を撮り直す")}</div>
          ${button("delete", "この本を削除する", "delete-book")}
        </section>
      </div>
    </section></dialog>`;
  }

  function notify(message) {
    clearTimeout(toastTimer);
    const toast = document.createElement("div");
    toast.className = "book-toast";
    toast.textContent = message;
    toastArea.replaceChildren(toast);
    toastTimer = setTimeout(() => toastArea.replaceChildren(), 4500);
  }

  function openInfo() {
    closeFocus = app.querySelector('[data-action="info"]');
    drawer.append(picker, toastArea);
    drawer.showModal();
    drawer.querySelector(".info-body").scrollTop = 0;
    drawer.querySelector('[data-action="close"]').focus();
  }

  function closeInfo(restoreFocus = true) {
    drawer.close();
    app.append(picker);
    app.after(toastArea);
    if (scene === "info") {
      scene = "reading";
      history.replaceState(null, "", "#scene=reading");
      picker.querySelector("[aria-current]").removeAttribute("aria-current");
      picker.querySelector('[href="#scene=reading"]').setAttribute("aria-current", "page");
    }
    if (restoreFocus) closeFocus.focus();
  }

  function render() {
    observer?.disconnect();
    cancelAnimationFrame(scrollFrame);
    scrollFrame = 0;
    visible = new Set();
    pageViews.clear();
    app.after(toastArea);
    toastArea.replaceChildren();
    clearTimeout(toastTimer);
    const name = new URLSearchParams(location.hash.slice(1)).get("scene");
    scene = Object.hasOwn(scenes, name) ? name : "reading";
    entries = scene === "empty" ? [] : pages(scene);
    counts = Object.fromEntries(Object.keys(states).map(name => [name, entries.filter(page => page.state === name).length]));
    view = scene === "original" ? "original" : "reproduction";
    layout = "spread";
    app.innerHTML = `${header()}<div class="book-workspace${entries.length ? "" : " empty-workspace"}">${entries.length ? contents() : ""}
      <main class="book-reader" aria-label="本の中身">
        ${entries.length ? `<div class="page-flow">${pageFlow()}</div>` : `<section class="empty-book">
          ${cover()}<div><h2>まだページを撮っていません</h2><p>本を S5 の下に置き、最初に読むページを開きます。</p>${button("read", "読み始める", "book-primary")}</div>
        </section>`}
      </main></div>${infoPanel()}${scenePicker()}`;
    reader = app.querySelector(".book-reader");
    picker = app.querySelector(".scene-picker");
    drawer = app.querySelector(".info-drawer");
    const sizeSelect = drawer.querySelector("[data-paper-size]");
    sizeSelect.value = paperSize ?? "A4";
    sizeSelect.addEventListener("change", () => {
      paperSize = sizeSelect.value;
      notify(`PDF の用紙を ${paperSize} にしました`);
    });
    drawer.addEventListener("cancel", event => {
      event.preventDefault();
      closeInfo();
    });
    if (entries.length) {
      setLayout();
      watchPages();
      reader.addEventListener("scroll", () => {
        if (!scrollFrame) scrollFrame = requestAnimationFrame(updateChapter);
      }, { passive: true });
      reader.addEventListener("focusout", event => {
        const shell = event.target.closest(".book-page");
        if (shell) queueMicrotask(() => unmountPage(shell));
      });
    }
    if (scene === "info") openInfo();
  }

  app.addEventListener("click", event => {
    const sceneLink = event.target.closest(".scene-picker a");
    if (sceneLink) picker.open = false;
    const link = event.target.closest("[data-jump]");
    if (link) {
      if (link.matches(".map-cell")) {
        link.parentElement.querySelector('.map-cell:not([tabindex="-1"])').tabIndex = -1;
        link.tabIndex = 0;
      }
      jump(Number(link.dataset.jump));
    }
    const control = event.target.closest("[data-action]");
    if (!control) return;
    const { action, value } = control.dataset;
    if (Object.hasOwn(messages, action)) {
      event.preventDefault();
      notify(messages[action]);
      return;
    }
    if (control.hasAttribute("aria-pressed") && action !== "layout") {
      control.parentElement.querySelectorAll("button").forEach(item => item.setAttribute("aria-pressed", String(item === control)));
    }
    switch (action) {
      case "info": openInfo(); break;
      case "close": closeInfo(); break;
      case "face": drawer.querySelector(".info-face").innerHTML = cover(value === "back"); break;
      case "view":
        view = value;
        pageViews.clear();
        reader.querySelectorAll(".page-view").forEach(updatePageView);
        break;
      case "layout": {
        const top = reader.getBoundingClientRect().top;
        const anchor = [...reader.querySelectorAll(".page-flow > *")].find(item => item.getBoundingClientRect().bottom > top);
        const offset = anchor?.getBoundingClientRect().top - top;
        layout = value;
        setLayout();
        if (anchor) reader.scrollTop += anchor.getBoundingClientRect().top - top - offset;
        break;
      }
      case "page-view": {
        const number = Number(control.dataset.page);
        pageViews.set(number, (pageViews.get(number) ?? view) === "original" ? "reproduction" : "original");
        updatePageView(control);
        break;
      }
      case "overview":
        closeInfo(!entries.length);
        if (entries.length) {
          const toc = app.querySelector(".contents");
          toc.open = true;
          toc.querySelector(".chapter-jump").focus();
        }
        break;
      case "review-jump": closeInfo(false); jump(23); break;
    }
  });

  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && picker.open) {
      event.preventDefault();
      picker.open = false;
      picker.querySelector("summary").focus();
    }
    const cell = event.target.closest(".map-cell");
    if (!cell) return;
    const offsets = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -12, ArrowDown: 12 };
    if (!Object.hasOwn(offsets, event.key)) return;
    event.preventDefault();
    const destination = cell.parentElement.children[Number(cell.dataset.jump) - 1 + offsets[event.key]];
    if (destination) {
      cell.tabIndex = -1;
      destination.tabIndex = 0;
      destination.focus();
    }
  });
  narrow.addEventListener("change", () => {
    if (!entries.length) return;
    app.querySelector(".contents").open = !narrow.matches;
    setLayout();
  });
  window.addEventListener("hashchange", render);
  render();
})();
