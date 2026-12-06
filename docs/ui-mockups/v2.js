(() => {
  "use strict";

  const {
    designs, cameraStates, edgeWarning, blurWarning, stages, issues, gapSpecs,
    makeShot, initialShots, spreadArtwork, dummyPage, shotNumber, pageRange
  } = window.bookMock;
  const app = document.querySelector("#app");
  const design = document.body.dataset.design;
  const scenes = { scan: "撮影中", list: "一覧", review: "確認", fill: "撮り足し", end: "終わり" };
  const filters = { all: "すべて", missing: "抜け", review: "要確認", processing: "処理中" };
  const ribbonKeys = {
    captured: "撮影済み", processing: "処理中", done: "済", review: "要確認",
    missing: "抜け", duplicate: "重複", future: "まだ"
  };
  const ribbonSymbols = { review: "!", missing: "×", duplicate: "≡" };
  const marks = ["①", "②"];
  const get = selector => app.querySelector(selector);
  const button = (action, label, className = "", attrs = "") =>
    `<button type="button" class="${className}" data-action="${action}" ${attrs}>${label}</button>`;
  const icon = name => {
    const paths = {
      scan: '<rect x="3" y="6" width="18" height="13" rx="2"/><circle cx="12" cy="12.5" r="3"/><path d="m8 6 1-2h6l1 2"/>',
      list: '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8m-8 4h8m-8 4h5"/>',
      review: '<path d="M12 6a9 9 0 0 0-8-1v13a9 9 0 0 1 8 1 9 9 0 0 1 8-1V5a9 9 0 0 0-8 1Zm0 0v13"/>',
      book: '<path d="M3 5c4-2 7-1 9 1 2-2 5-3 9-1v14c-4-2-7-1-9 1-2-2-5-3-9-1Zm9 1v14"/>'
    };
    return `<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name]}</svg>`;
  };

  let scene, shots, naturalCount, camera, warning, phase, filter, reviewPage, activeIssue, format;
  let gaps, selectedGap, job, paused, finished, stopUntil, toast, notice;
  let elapsed = 0;
  let flashUntil = 0;
  let ribbonPage = null;
  let ribbonPopover = null;
  let ledgerHighlight = null;
  let ledgerOrigin = "scan";
  let audio;
  const cleared = new Set();
  const deferred = new Set();

  const latest = () => shots.at(-1);
  const allPages = () => shots.flatMap(shot => shot.pages);
  const pending = () => allPages().filter(page => page.stage < 4).length;
  const completed = () => allPages().filter(page => page.stage === 4).length;
  const reviews = () => Object.keys(issues).map(Number).filter(page => !cleared.has(page));
  const pageShot = number => shots.find(shot => shot.pages.some(page => page.number === number));
  const missingGap = number => gaps.find(gap => number >= gap.first && number <= gap.last);
  const shotLabel = shot => {
    const pages = shot.pages.map(page => page.number).filter(Boolean);
    return pages.length ? pageRange(pages[0], pages.at(-1)) : "番号なし";
  };

  function readScene() {
    const name = new URLSearchParams(location.hash.slice(1)).get("scene");
    return Object.hasOwn(scenes, name) ? name : "scan";
  }

  function freshScene(next) {
    naturalCount = next === "end" ? 46 : 38;
    shots = initialShots(naturalCount);
    camera = "still";
    warning = blurWarning;
    phase = 0;
    elapsed = 0;
    flashUntil = 0;
    filter = "all";
    reviewPage = 17;
    activeIssue = 0;
    format = "HTML";
    paused = next === "end";
    finished = false;
    stopUntil = 0;
    toast = null;
    notice = null;
    job = null;
    ribbonPage = null;
    ribbonPopover = null;
    ledgerHighlight = null;
    ledgerOrigin = "scan";
    cleared.clear();
    deferred.clear();
    gaps = next === "scan" ? [] : gapSpecs.filter(gap => gap === gapSpecs[0] || next === "end");
    selectedGap = gaps[0]?.first;
    scene = next;
    if (next === "fill") beginJob("fill", selectedGap, "list");
    render();
  }

  function go(next) {
    if (design === "side" && next === "list" && scene !== "list" && scene !== "fill") ledgerOrigin = scene;
    scene = next;
    stopUntil = 0;
    ribbonPopover = null;
    if (next === "list") selectedGap ??= gaps[0]?.first;
    render();
  }

  function cameraImage(state = camera) {
    const imageState = ["empty", "turn", "hands"].includes(state) ? state : "";
    const upcoming = state === "captured" ? latest() : makeShot(naturalCount + 1);
    const seed = job?.target ?? upcoming.pages.find(page => page.number)?.number ?? upcoming.id;
    return spreadArtwork(seed, imageState);
  }

  function header() {
    const tabs = { scan: "撮影", list: "ページ一覧", review: "確認" };
    const order = design === "side" ? ["scan", "review"] : Object.keys(tabs);
    const active = scene === "fill" ? "scan" : scene;
    return `
      <header class="topbar">
        <a class="brand" href="index.html" aria-label="画面デザイン比較に戻る">
          <span class="brand-icon">${icon("book")}</span><span><strong>書籍スキャン</strong>
          <small>案 ${designs[design].number} · ${designs[design].name}</small></span>
        </a>
        ${design === "ribbon" ? "" : `<nav class="navigation" aria-label="主画面">
          ${order.map(key => button(key, `${icon(key)}${tabs[key]}`, active === key ? "current" : "",
            `aria-pressed="${active === key}"`)).join("")}
        </nav>`}
        <div id="status" class="statusbar" aria-label="カメラと処理の状態">${status()}</div>
      </header>`;
  }

  function status() {
    const [state, color] = cameraStates[camera];
    return `
      <span class="camera-status" style="--state:${color}"><i></i>${paused ? "撮影停止" : state}</span>
      <span class="counter"><b>${shots.length}</b> 枚</span>
      <span class="counter missing-count">抜け <b>${gaps.length}</b></span>
      <span class="counter">要確認 <b>${reviews().length}</b></span>
      ${design === "ribbon" && scene === "scan" ? "" : `<span class="counter processing-count">残り <b>${pending()}</b></span>`}
      ${scene !== "scan" && scene !== "fill" && !paused ?
        `<span class="mini-camera ${Date.now() < flashUntil ? "flashed" : ""}" title="カメラプレビュー">
          <img src="${cameraImage()}" alt="カメラプレビュー">
        </span>` : ""}`;
  }

  function messages() {
    if (notice) return `<div class="message success" role="status"><span>✓</span><strong>${notice}</strong>${button("dismiss-notice", "閉じる")}</div>`;
    if (design !== "tabs" || !toast || scene === "fill" || finished) return "";
    return `<div class="message alert" role="status"><span class="alert-icon">!</span>
      <strong>${pageRange(toast.first, toast.last)} が撮れていません（2 枚めくり？）</strong>
      ${button(`fill:${toast.first}`, "撮り足す", "accent")}${button("dismiss-toast", "あとで")}
    </div>`;
  }

  function footer() {
    return `<footer class="demo-footer">
      <span class="demo-label">静的モック</span>
      <div class="demo-controls" role="group" aria-label="モックの場面">
        <span>モックの場面</span>
        ${Object.entries(scenes).map(([key, label], index) =>
          button(`demo:${key}`, `<span>${index + 1}</span> ${label}`, scene === key ? "current" : "",
            `aria-pressed="${scene === key}"`)).join("")}
      </div>
    </footer>`;
  }

  function imageForShot(shot) {
    return `<img src="${spreadArtwork(shot.pages.find(page => page.number)?.number ?? shot.id)}" alt="${shotLabel(shot)} の見開き">`;
  }

  function stageBadge(stage) {
    return `<span class="stage stage-${stage}">${stage === 4 ? "✓ " : ""}${stages[stage]}</span>`;
  }

  function stageTrack(stage) {
    const filled = stage === 5 ? 2 : stage;
    return `<span class="stage-track stage-${stage}" aria-label="処理の段階：${stages[stage]}">
      <span class="stage-steps" aria-hidden="true">${stages.slice(0, 5).map((label, index) =>
        `<i class="${index <= filled ? "filled" : ""}" title="${label}"></i>`).join("")}</span>
      <span>${stages[stage]}</span></span>`;
  }

  function processing() {
    const queued = shots.filter(shot => shot.pages.some(page => page.stage < 4)).slice(-4);
    return `<section class="processing panel" aria-label="ページごとの処理">
      <div class="section-title">
        <h2>バックグラウンド処理</h2>
        <p>処理中 <b>${allPages().filter(page => page.stage > 0 && page.stage < 4).length}</b> <span>済 <b>${completed()}</b></span> <span>待ち <b>${allPages().filter(page => page.stage === 0).length}</b></span></p>
      </div>
      <div class="queue">${queued.map(shot => `<div class="queue-shot">${shot.pages.map(page =>
        `<div><span class="mono">${shotNumber(shot.id)}${page.side ? "R" : "L"}</span>${stageBadge(page.stage)}</div>`).join("")}</div>`).join("") || '<p>処理待ちのページなし</p>'}</div>
    </section>`;
  }

  function viewfinder() {
    return `<section class="viewfinder panel" aria-label="カメラプレビュー">
      <div class="view-title"><span>${icon("scan")} カメラプレビュー</span><span class="live"><i></i>${paused ? "案内" : "ライブ"}</span></div>
      <div class="camera-view ${camera === "dark" ? "dim" : ""} ${Date.now() < flashUntil ? "flashed" : ""}">
        <img src="${cameraImage()}" alt="ライブプレビューの見開き">
        <div class="guides" aria-hidden="true"></div>
      </div>
      <p class="view-caption">${scene === "fill" ? "目印の見開きを開いて、手を離す" : "ページをめくり、手を離すと自動で撮影"}</p>
    </section>`;
  }

  function scan() {
    const [state, color, stateWarning] = cameraStates[camera];
    const armed = stopUntil > Date.now();
    const recent = shots.slice(-4, -1).reverse();
    return `<div class="scan-layout">
      ${viewfinder()}
      <div class="scan-info">
        <section class="capture-state panel" style="--state:${color}">
          <div class="state-label"><h1>撮影</h1>${button("sound", audio?.state === "running" ? "♪ 音声オン" : "🔇 音が出ません — クリックで有効化", "sound")}</div>
          <div class="capture-number"><strong><i></i>${state}</strong><span><b>${shots.length}</b> 枚</span></div>
          <div class="state-warning ${stateWarning || warning ? "has-warning" : ""}">${stateWarning || warning ? `<span>!</span> ${stateWarning || warning}` : "自動撮影中"}</div>
        </section>
        <section class="recent panel">
          <div class="section-title"><h2>最新の見開き</h2><span class="mono">${shotNumber(latest().id)} <span class="soft">${shotLabel(latest())}</span></span></div>
          <div class="recent-images">
            <figure class="latest-shot">${imageForShot(latest())}</figure>
            <div class="previous-shots">${recent.map(shot => `<figure>${imageForShot(shot)}<figcaption class="mono">${shotNumber(shot.id)}</figcaption></figure>`).join("")}</div>
          </div>
        </section>
        <div class="scan-actions">
          ${button("retake-latest", "直前を撮り直す")}
          ${button("stop", armed ? "本当に停止しますか？ もう一度押すと停止" : "停止", armed ? "destructive armed" : "destructive")}
        </div>
      </div>
      ${processing()}
    </div>`;
  }

  function captureOverlay() {
    const [state, color, stateWarning] = cameraStates[camera];
    const warningText = stateWarning || warning;
    const armed = stopUntil > Date.now();
    const stateDisplay = `<div class="capture-number"><strong><i></i>${state}</strong><span><b>${shots.length}</b> 枚</span></div>`;
    const alert = `<div class="state-warning ${warningText ? "has-warning" : ""}">${warningText ? `<span>!</span> ${warningText}` : "自動撮影中"}</div>`;
    const actions = `<div class="scan-actions">
      ${button("retake-latest", "直前を撮り直す")}
      ${button("stop", armed ? "もう一度押すと停止" : "停止", armed ? "destructive armed" : "destructive")}
    </div>`;
    if (design === "side") return `<div class="side-capture">
      ${viewfinder()}
      <section class="side-state panel" aria-label="撮影の状態" style="--state:${color}">${stateDisplay}${alert}${actions}</section>
    </div>`;
    return `<div class="ribbon-capture" style="--state:${color}">
      ${viewfinder()}
      <section class="hud-state" aria-label="撮影の状態">${stateDisplay}</section>
      <figure class="hud-latest"><figcaption>最新 <span class="mono">${shotNumber(latest().id)} · ${shotLabel(latest())}</span></figcaption>${imageForShot(latest())}</figure>
      <div class="hud-warning">${alert}${actions}</div>
    </div>`;
  }

  function bookRows() {
    const rows = shots.map(shot => ({ position: shot.pages.find(page => page.number)?.number ?? (shot.id === 1 ? 1 : 49.5), shot }));
    gaps.forEach(gap => rows.push({ position: gap.first, gap }));
    return rows.sort((a, b) => a.position - b.position || (a.shot?.id ?? 0) - (b.shot?.id ?? 0));
  }

  function pageName(page) {
    if (!page.number) return page.estimated ? "表紙側" : "番号なし";
    return page.estimated ? `(p.${page.number})` : `p.${page.number}`;
  }

  function ledger() {
    const rows = bookRows();
    const recent = shots.slice(-4);
    return `<aside class="ledger panel" aria-label="ページ台帳">
      <div class="ledger-heading"><span>${icon("list")}</span><div><h2>ページ台帳</h2><p>本の順 · 全 240 ページ</p></div></div>
      ${gaps.length ? `<div class="ledger-alert">${gaps.map(gap => button(`jump-gap:${gap.first}`,
        `抜け ${gaps.length}: ${pageRange(gap.first, gap.last)} ↑`)).join("")}</div>` : ""}
      <div class="ledger-columns"><span>撮影</span><span>ページ</span><span>処理</span><span>見開き</span></div>
      <div id="ledger-scroll" class="ledger-scroll">${rows.map(({ gap, shot }) => {
        if (gap) return button(`fill:${gap.first}`, `<span>—</span><span>${pageRange(gap.first, gap.last)}</span><strong>抜け</strong><span>撮り足す</span>`,
          `ledger-row ledger-gap ${gap.first === ledgerHighlight ? "highlighted" : ""}`);
        const issue = shot.pages.find(page => issues[page.number] && !cleared.has(page.number));
        const stage = shot.pages.some(page => page.stage === 5) ? 5 : Math.min(...shot.pages.map(page => page.stage));
        const label = shot.pages.some(page => page.estimated)
          ? `<em>${shot.pages.map(pageName).join(" / ")}</em>` : shotLabel(shot);
        const classes = ["ledger-row", shot.duplicate ? "duplicate" : "", shot.id === latest().id ? "latest-row" : ""].join(" ");
        const body = `<span class="mono">${shotNumber(shot.id)}</span><span>${label}${issue ? ' <span class="issue-dot" title="要確認">!</span>' : ""}
          ${shot.duplicate ? "<strong class=\"ledger-duplicate\">重複</strong>" : ""}</span>
          ${stageTrack(stage)}${recent.includes(shot) ? `<span class="ledger-thumb">${imageForShot(shot)}</span>` : ""}`;
        return issue ? button(`review:${issue.number}`, body, classes) : `<div class="${classes}">${body}</div>`;
      }).join("")}</div>
      ${button("list", "台帳を広げる ↗", "ledger-expand")}
    </aside>`;
  }

  function pageCard(shot, page) {
    const question = !cleared.has(page.number) ? issues[page.number] : null;
    const label = pageName(page);
    const photo = `<div class="page-thumb"><img src="${dummyPage({ seed: page.number ?? shot.id, side: page.side ? "right" : "left" })}" alt="${label} の縮小画像"></div>`;
    return `<article class="page-card ${shot.duplicate ? "duplicate" : ""} ${page.estimated ? "estimated" : ""}">
      ${question ? button(`review:${page.number}`, photo, "thumb-button", `aria-label="${label} を確認"`) : photo}
      <div class="card-body"><div class="card-heading"><strong>${label}</strong>${page.estimated ? '<span class="estimate-badge">推定</span>' : ""}</div>
      <div class="card-meta"><span class="mono">${shotNumber(shot.id)}${page.side ? "R" : "L"}</span>${stageBadge(page.stage)}</div>
      ${question ? button(`review:${page.number}`, `! ${question.map(([reason]) => reason).join(" / ")}`, "reason reason-button") : ""}
      ${shot.duplicate ? `<div class="duplicate-tools"><strong>重複</strong>${button(`discard:${shot.id}`, "捨てる")}</div>` : ""}</div>
    </article>`;
  }

  function gapCard(gap, page = gap.first) {
    return `<article class="page-card gap-card ${selectedGap === gap.first ? "chosen" : ""}">
      ${button(`gap:${gap.first}`, `<span class="gap-symbol">＋</span><strong>p.${page} · 抜け</strong><span>2 枚めくりの疑い</span>`, "gap-pick")}
      ${selectedGap === gap.first ? button(`fill:${gap.first}`, "撮り足す", "accent") : ""}
    </article>`;
  }

  function pageMatches(page) {
    if (filter === "review") return issues[page.number] && !cleared.has(page.number);
    if (filter === "processing") return page.stage < 4;
    return filter === "all";
  }

  function filterButtons() {
    return `<div class="filters" aria-label="絞り込み">${Object.entries(filters).map(([key, label]) =>
      button(`filter:${key}`, label, key === filter ? "current" : "", `aria-pressed="${key === filter}"`)).join("")}</div>`;
  }

  function pageImage(shot, page, label = pageName(page)) {
    return `<img src="${dummyPage({ seed: page.number ?? shot.id, side: page.side ? "right" : "left" })}" alt="${label} の縮小画像">`;
  }

  function ledgerTable() {
    const rows = bookRows().map(({ gap, shot }) => {
      if (gap) return ["all", "missing"].includes(filter) ? `<tr class="table-gap"><th scope="row">—</th>
        <td colspan="3"><strong>${pageRange(gap.first, gap.last)} 抜け</strong></td>
        <td>${button(`fill:${gap.first}`, "撮り足す", "accent")}</td></tr>` : "";
      if (!shot.pages.some(pageMatches)) return "";
      const problems = shot.pages.filter(page => issues[page.number] && !cleared.has(page.number));
      const pageCells = [0, 1].map(side => {
        const page = shot.pages.find(item => item.side === side);
        if (!page) return "<td>—</td>";
        const label = pageName(page);
        return `<td><div class="table-page">${pageImage(shot, page)}
          ${page.estimated ? `<em>${label}</em><span class="estimate-badge">推定</span>` : `<strong>${label}</strong>`}</div></td>`;
      }).join("");
      return `<tr class="${shot.duplicate ? "table-duplicate" : ""}"><th scope="row" class="mono">${shotNumber(shot.id)}</th>
        ${pageCells}<td><div class="table-stages">${shot.pages.map(page =>
          `<div><span>${page.side ? "右" : "左"}</span>${stageTrack(page.stage)}</div>`).join("")}</div></td>
        <td><div class="table-reasons">${problems.map(page => button(`review:${page.number}`,
          `! ${issues[page.number].map(([reason]) => reason).join(" / ")}`, "reason reason-button")).join("")}
          ${shot.duplicate ? `<strong>重複</strong> ${button(`discard:${shot.id}`, "捨てる")}` : problems.length ? "" : "—"}</div></td></tr>`;
    }).join("");
    return `<section class="list-layout panel ledger-table">
      <div class="workspace-heading"><div><h1>ページ台帳</h1><p>本の順 · 全 240 ページ</p></div>
        <div class="table-controls">${filterButtons()}${button("close-ledger", "閉じる")}</div>
      </div>
      <div id="page-scroll" class="table-scroll">
        <table aria-label="撮影した見開き"><thead><tr>
          <th scope="col">撮影番号</th><th scope="col">左ページ</th><th scope="col">右ページ</th>
          <th scope="col">処理の段階</th><th scope="col">確認の理由</th>
        </tr></thead><tbody>${rows || '<tr><td colspan="5">該当する見開きなし</td></tr>'}</tbody></table>
      </div>
    </section>`;
  }

  function ribbonLegend() {
    return `<div class="ribbon-legend" aria-label="凡例">${Object.entries(ribbonKeys).map(([key, label]) =>
      `<span><i class="tick-${key}">${ribbonSymbols[key] ?? ""}</i>${label}</span>`).join("")}
      <span><i class="legend-estimated"></i>推定</span></div>`;
  }

  function ribbonDetail(number) {
    const gap = missingGap(number);
    const shot = pageShot(number);
    const page = shot?.pages.find(item => item.number === number);
    const reasons = cleared.has(number) ? [] : issues[number] ?? [];
    const duplicate = shots.find(item => item.duplicate && item.pages.some(entry => entry.number === number));
    return `<aside class="map-detail" aria-label="ページの詳細">
      <h2 class="${page?.estimated ? "estimated-label" : ""}">p.${number}
        ${page ? `<span class="estimate-badge">${page.estimated ? "推定" : "読めた"}</span>` : ""}</h2>
      ${page ? `<figure>${pageImage(shot, page)}</figure><dl>
        <div><dt>撮影番号</dt><dd class="mono">${shotNumber(shot.id)}${page.side ? "R" : "L"}${duplicate ? ` / ${shotNumber(duplicate.id)}${page.side ? "R" : "L"}` : ""}</dd></div>
        <div><dt>処理の段階</dt><dd>${stageBadge(page.stage)}</dd></div>
        <div><dt>確認の理由</dt><dd>${reasons.map(([reason]) => reason).join(" / ") || (duplicate ? "重複" : "—")}</dd></div>
        </dl><div class="map-actions">${reasons.length ? button(`review:${number}`, "確認する", "accent") : ""}
        ${button(`retake-page:${number}`, "撮り直す")}</div>` : gap ?
        `<p>${pageRange(gap.first, gap.last)} 抜け</p><p>確認の理由 · 2 枚めくりの疑い</p>
        ${button(`fill:${gap.first}`, "撮り足す", "accent")}` : "<p>まだ撮影していません</p>"}
    </aside>`;
  }

  function ribbonMap() {
    const states = ribbonStates();
    const position = currentRibbonPage();
    const estimated = new Set(allPages().filter(page => page.estimated).map(page => page.number));
    return `<section class="list-layout panel ribbon-map">
      <div class="workspace-heading"><div><h1>全ページの地図</h1><p>本の順 · 全 240 ページ</p></div>${ribbonLegend()}</div>
      <div class="map-content">
        <div class="map-grid" aria-label="全 240 ページ">${states.slice(1).map((state, index) => {
          const number = index + 1;
          const selected = number === position;
          return button(`map:${number}`, `<span>${number}</span>${ribbonSymbols[state] ?
            `<strong aria-hidden="true">${ribbonSymbols[state]}</strong>` : ""}`,
          `map-page tick-${state} ${estimated.has(number) ? "map-estimated" : ""}`,
          `aria-label="p.${number} · ${ribbonKeys[state]}${estimated.has(number) ? " · 推定" : ""}" aria-pressed="${selected}" tabindex="${selected ? 0 : -1}"`);
        }).join("")}</div>
        ${ribbonDetail(position)}
      </div>
    </section>`;
  }

  function list() {
    const cards = bookRows().flatMap(({ gap, shot }) => {
      if (gap) return ["all", "missing"].includes(filter) ? [gapCard(gap), gapCard(gap, gap.last)] : [];
      return shot.pages.filter(pageMatches).map(page => pageCard(shot, page));
    });
    return `<section class="list-layout panel">
      <div class="workspace-heading"><div><h1>ページ一覧</h1><p>本の順 · 全 240 ページ</p></div>
        ${filterButtons()}
      </div>
      <div id="page-scroll" class="page-scroll"><div class="page-grid">${cards.join("") || "<p>該当するページなし</p>"}</div></div>
      <div class="list-footer"><span>抜け ${gaps.length} か所 · 重複 ${shots.filter(shot => shot.duplicate).length} 見開き · 要確認 ${reviews().length} ページ</span>
        ${selectedGap ? `<div><span>${pageRange(selectedGap, selectedGap + 1)}</span> ${button(`fill:${selectedGap}`, "撮り足す", "accent")}</div>` : ""}
      </div>
    </section>`;
  }

  function reviewPaper(kind, reasons) {
    const source = kind === "source";
    const isImageOnly = reviewPage === 7;
    const shot = pageShot(reviewPage);
    const page = shot?.pages.find(item => item.number === reviewPage);
    const heading = source ? "元ページ" : "再現";
    return `<section class="paper-panel" aria-label="${heading}">
      <div class="paper-title"><h2>${heading}</h2>
        ${source ? `<span class="mono">${shot ? shotNumber(shot.id) + (page.side ? "R" : "L") : ""}</span>` :
          `<div class="format">${["HTML", "PDF"].map(value =>
            button(`format:${value}`, value, value === format ? "current" : "", `aria-pressed="${value === format}"`)).join("")}</div>`}
      </div>
      <div class="paper-stage ${!source && format === "PDF" ? "pdf-paper" : ""}">
        <div class="paper">
          <img src="${dummyPage({ seed: reviewPage + (source || isImageOnly ? 0 : 18), variant: source || isImageOnly ? "photo" : "rebuild", side: page?.side ? "right" : "left" })}" alt="${heading} p.${reviewPage}">
          ${reasons.map(([reason], index) =>
            button(`mark:${index}`, marks[index], `problem-zone zone-${index} ${index === activeIssue ? "selected" : ""}`,
              `aria-label="${marks[index]} ${reason}" aria-pressed="${index === activeIssue}"`)).join("")}
        </div>
      </div>
    </section>`;
  }

  function review() {
    const queue = reviews();
    if (!queue.length) return `<section class="panel complete-review"><h1>確認済み</h1>${button("list", "ページ一覧")}${
      design === "ribbon" ? button("resume", "← 撮影に戻る", "accent") : button("scan", "撮影に戻る", "accent")}</section>`;
    const reasons = issues[reviewPage];
    const page = pageShot(reviewPage)?.pages.find(item => item.number === reviewPage);
    const position = queue.indexOf(reviewPage);
    return `<section class="review-layout panel">
      <div class="workspace-heading"><div>${design === "ribbon" ? button("resume", "← 撮影に戻る", "back-to-scan") : ""}<h1>確認 <span class="${page?.estimated ? "estimated-label" : ""}">${page ? pageName(page) : `p.${reviewPage}`}</span></h1>
        <p>${reasons.map(([reason]) => reason).join(" · ")}${deferred.has(reviewPage) ? " · あとで確認" : ""}</p></div>
        <div class="review-progress"><strong>確認 ${position + 1} / ${queue.length}</strong><progress value="${position + 1}" max="${queue.length}"></progress></div>
      </div>
      <div class="paper-comparison">${reviewPaper("source", reasons)}${reviewPaper("rebuild", reasons)}</div>
      <div class="problem-list" aria-label="問題箇所">${reasons.map(([reason, detail], index) =>
        button(`mark:${index}`, `<span>${marks[index]}</span><span><strong>${reason}</strong><small>${detail}</small></span>`,
          `problem-item ${index === activeIssue ? "selected" : ""}`, `aria-pressed="${index === activeIssue}"`)).join("")}</div>
      <div class="review-actions">
        ${button("previous", "← 前", "", position === 0 ? "disabled" : "")}
        <div>
          ${button("ok", "OK <kbd>Enter</kbd>", "accent")}
          ${button("retake-review", "撮り直す <kbd>R</kbd>")}
          ${button("defer", "あとで <kbd>S</kbd>")}
        </div>
        ${button("next", "次 →", "", position === queue.length - 1 ? "disabled" : "")}
      </div>
    </section>`;
  }

  function fill() {
    if (!job) {
      scene = "scan";
      return design === "tabs" ? scan() : captureOverlay();
    }
    const gap = job.kind === "fill" ? missingGap(job.target) : null;
    const before = gap && pageShot(gap.first - 1);
    const after = gap && pageShot(gap.last + 1);
    const range = gap ? pageRange(gap.first, gap.last) : shotLabel(job.shot);
    const context = before && after ? `（${shotNumber(before.id)} と ${shotNumber(after.id)} のあいだ）` : job.reason;
    const reference = (shot, label) => `<figure class="reference">
      ${shot ? imageForShot(shot) : ""}<figcaption><strong>${label}</strong>
      <span class="mono">${shot ? `${shotNumber(shot.id)} · ${shotLabel(shot)}` : "まだ撮っていない"}</span></figcaption>
    </figure>`;
    return `<section class="fill-layout">
      <div class="fill-heading panel"><div>${design === "ribbon" ? button("resume", "← 撮影に戻る", "back-to-scan") : ""}<h1>${gap ? "撮り足し" : "撮り直し"} <span>${range}</span></h1>
        ${context ? `<p>${context}</p>` : ""}</div>
        ${button("cancel-job", "やめる")}</div>
      ${viewfinder()}
      <section class="fill-guide panel">
        <h2>${gap ? "見開きの目印" : "前回の見開き"}</h2>
        ${gap ? `<p>前の見開きの次のページを開く</p>
          ${reference(before, "前の見開き")}
          ${reference(after, "後の見開き")}` :
          `${reference(job.shot, "撮り直す見開き")}<span class="reason">${job.reason}</span>`}
        <div class="fill-wait" style="--state:${cameraStates[camera][1]}"><i></i>${cameraStates[camera][0]}</div>
      </section>
    </section>`;
  }

  function end() {
    const ranges = gaps.map(gap => pageRange(gap.first, gap.last));
    const summary = {
      撮影枚数: shots.length,
      ページ: "p.1–240",
      抜け: ranges,
      重複: shots.filter(shot => shot.duplicate).map(shot => shotNumber(shot.id)),
      要確認: reviews().map(page => `p.${page}`),
      処理中の残り: pending()
    };
    if (!finished) {
      return `<section class="end-layout panel">
        <div class="end-card"><span class="end-icon">${gaps.length ? "!" : "✓"}</span><h1>撮影の終わり</h1>
          <p>${gaps.length ? `抜けが ${gaps.length} か所あります（${ranges.join("、")}）` : "見つかった抜けはありません"}</p>
          <div class="end-gaps">${gaps.map(gap => button(`fill:${gap.first}`, `<strong>${pageRange(gap.first, gap.last)}</strong><span>撮り足す →</span>`, "end-gap")).join("")}</div>
          <div class="end-actions">${button("resume", "撮影に戻る")}${button("finish", "このまま終える", "accent")}</div>
        </div>
      </section>`;
    }
    const preview = [
      "{",
      ...Object.entries(summary).map(([key, value], index, items) =>
        `  "${key}": ${JSON.stringify(value).replaceAll('","', '", "')}${index < items.length - 1 ? "," : ""}`),
      "}"
    ].join("\n");
    return `<section class="end-layout panel">
      <div class="summary"><div><span class="end-icon done">✓</span><h1>撮影終了</h1><p>エージェントに返る要約</p>
        <dl><div><dt>撮影</dt><dd>${summary.撮影枚数} 枚</dd></div><div><dt>ページ</dt><dd>${summary.ページ}</dd></div>
        <div><dt>抜け</dt><dd>${ranges.length ? ranges.join("、") : "なし"}</dd></div>
        <div><dt>重複</dt><dd>${summary.重複.length} 見開き</dd></div>
        <div><dt>要確認</dt><dd>${summary.要確認.length} ページ</dd></div>
        <div><dt>処理中の残り</dt><dd>${summary.処理中の残り} ページ</dd></div></dl></div>
        <div class="json"><h2>JSON プレビュー</h2><pre>${preview}</pre></div></div>
    </section>`;
  }

  function ribbonStates() {
    const states = Array(241).fill("future");
    shots.forEach(shot => shot.pages.forEach(page => {
      if (!page.number) return;
      if (shot.duplicate) states[page.number] = "duplicate";
      else if (issues[page.number] && !cleared.has(page.number)) states[page.number] = "review";
      else states[page.number] = page.stage === 4 || page.stage === 5 ? "done" : page.stage === 0 ? "captured" : "processing";
    }));
    gaps.forEach(gap => {
      for (let page = gap.first; page <= gap.last; page += 1) states[page] = "missing";
    });
    return states;
  }

  function currentRibbonPage() {
    if (scene === "review" && reviewPage) return reviewPage;
    return job?.target ?? ribbonPage ?? latest().pages.find(page => page.number)?.number ?? 1;
  }

  function ribbonPopup() {
    if (!ribbonPopover && toast && scene !== "fill" && !finished) {
      return `<div class="ribbon-popup gap-popup" role="status" style="--position:${(toast.first - .5) / 2.4}%">
        <strong>${pageRange(toast.first, toast.last)} が撮れていません（2 枚めくり？）</strong>
        <div>${button(`fill:${toast.first}`, "撮り足す", "accent")}${button("dismiss-toast", "あとで")}</div>
      </div>`;
    }
    if (!ribbonPopover) return "";
    const shot = pageShot(ribbonPopover);
    const page = shot?.pages.find(item => item.number === ribbonPopover);
    return `<div class="ribbon-popup page-popup" style="--position:${(ribbonPopover - .5) / 2.4}%">
      ${page ? pageImage(shot, page) : ""}<div><strong>p.${ribbonPopover}</strong>
        ${page ? stageBadge(page.stage) : "<span>まだ</span>"}</div>
      ${button("dismiss-page", "閉じる")}
    </div>`;
  }

  function ribbon() {
    const states = ribbonStates();
    const position = currentRibbonPage();
    const labels = [1, 40, 80, 120, 160, 200, 240];
    const pages = allPages();
    const processingCount = pages.filter(page => page.stage > 0 && page.stage < 4).length;
    const waiting = pages.filter(page => page.stage === 0).length;
    return `<nav class="ribbon-bar" aria-label="本の帯">
      ${button("ribbon-return", scene === "scan" ? "● 撮影中" : "● 撮影に戻る", scene === "scan" ? "current" : "")}
      <div class="ribbon-content"><div class="ribbon-heading"><h2>本の帯</h2>
        <span>処理中 ${processingCount} / 待ち ${waiting}</span></div>
      <div class="ribbon-track">
        <div class="ribbon-position" style="--position:${(position - .5) / 2.4}%"><span>p.${position}</span></div>
        <div class="ticks" aria-label="ページを選択">
          ${states.slice(1).map((state, offset) => {
            const page = offset + 1;
            const flashing = toast && page >= toast.first && page <= toast.last;
            return button(`ribbon:${page}`, "", `tick-${state}${flashing ? " tick-flashing" : ""}`, `aria-label="p.${page} · ${ribbonKeys[state]}" tabindex="${page === position ? 0 : -1}"`);
          }).join("")}
        </div>
        <div class="ribbon-tooltip" hidden></div>
        ${ribbonPopup()}
      </div>
      <div class="ruler" aria-hidden="true">${labels.map(label =>
        `<span style="--at:${(label - 1) / 2.39}%">${label}</span>`).join("")}</div></div>
      ${button("list", "拡大 ↗", "ribbon-expand", `aria-pressed="${scene === "list"}"`)}
    </nav>`;
  }

  function render({ followLedger = false } = {}) {
    const oldLedger = get("#ledger-scroll");
    const ledgerScroll = oldLedger?.scrollTop ?? 0;
    const listScroll = get("#page-scroll")?.scrollTop ?? 0;
    const focused = document.activeElement;
    const focusAction = focused?.dataset.action;
    const focusIndex = focusAction ? Array.from(app.querySelectorAll(`[data-action="${focusAction}"]`)).indexOf(focused) : -1;
    const windows = {
      scan: design === "tabs" ? scan : captureOverlay,
      list: design === "side" ? ledgerTable : design === "ribbon" ? ribbonMap : list,
      review, fill, end
    };
    const content = windows[scene]();
    document.body.dataset.scene = scene;
    app.innerHTML = `
      ${header()}<div id="messages">${messages()}</div>
      <main class="workspace ${design === "side" && scene !== "list" ? "has-ledger" : ""}">
        ${content}
        ${design === "side" && scene !== "list" ? ledger() : ""}
      </main>
      ${footer()}
      <div id="ribbon">${design === "ribbon" ? ribbon() : ""}</div>`;
    const ledgerElement = get("#ledger-scroll");
    if (ledgerElement) {
      const newest = ledgerElement.querySelector(".latest-row");
      const highlighted = ledgerElement.querySelector(".highlighted");
      if (highlighted && !oldLedger) {
        jumpToLedgerGap(highlighted);
      } else if (newest && (!oldLedger || (followLedger && !highlighted))) {
        const top = newest.getBoundingClientRect().top - ledgerElement.getBoundingClientRect().top;
        ledgerElement.scrollTop = top - ledgerElement.clientHeight + newest.offsetHeight + 14;
      } else ledgerElement.scrollTop = ledgerScroll;
    }
    if (get("#page-scroll")) get("#page-scroll").scrollTop = listScroll;
    if (focusIndex >= 0) app.querySelectorAll(`[data-action="${focusAction}"]`)[focusIndex]?.focus({ preventScroll: true });
  }

  function jumpToLedgerGap(row) {
    const scroller = get("#ledger-scroll");
    const top = row.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    scroller.scrollTop += top - (scroller.clientHeight - row.offsetHeight) / 2;
  }

  function updateCamera({ changedShots = false } = {}) {
    if (scene === "scan" || scene === "fill" || (scene === "list" && changedShots)) {
      render({ followLedger: changedShots });
      return;
    }
    if (changedShots && design !== "tabs") {
      render({ followLedger: true });
      return;
    }
    get("#messages").innerHTML = messages();
    get("#status").innerHTML = status();
  }

  async function enableSound() {
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) return;
    audio ??= new Audio();
    if (audio.state === "suspended") await audio.resume();
    if (scene === "scan") {
      const control = get('[data-action="sound"]');
      if (control && audio.state === "running") control.textContent = "♪ 音声オン";
    }
  }

  function sound(kind) {
    if (audio?.state !== "running") return;
    const success = kind === "capture";
    const duration = success ? .12 : .15;
    const start = audio.currentTime;
    [0, ...(success ? [] : [.23])].forEach(offset => {
      const oscillator = audio.createOscillator();
      const gain = audio.createGain();
      oscillator.frequency.value = success ? 1200 : 440;
      gain.gain.value = .12;
      oscillator.connect(gain);
      gain.connect(audio.destination);
      oscillator.start(start + offset);
      oscillator.stop(start + offset + duration);
    });
  }

  function flash() {
    flashUntil = Date.now() + 430;
    sound("capture");
  }

  function advanceProcessing() {
    allPages().forEach(page => {
      if (page.stage < 4) page.stage += 1;
    });
  }

  function advanceCapture() {
    if (naturalCount >= 121) return;
    naturalCount += 1;
    advanceProcessing();
    const natural = makeShot(naturalCount);
    shots.push(makeShot(latest().id + 1, natural.pages.map(page => page.number)));
    warning = "";
    camera = "captured";
    flash();
    const gap = gapSpecs.find(item => item.threshold === naturalCount);
    if (!gap || gaps.some(item => item.first === gap.first)) return;
    const pages = Array.from({ length: gap.last - gap.first + 1 }, (_, offset) => gap.first + offset);
    if (pages.every(page => pageShot(page))) return;

    gaps.push(gap);
    selectedGap = gap.first;
    toast = gap;
    ribbonPopover = null;
    if (audio?.state === "running") window.setTimeout(() => sound("warning"), 170);
  }

  function beginJob(kind, target, origin, shot = null, reason = "") {
    if (kind === "fill" && !missingGap(target)) return;
    if (kind === "retake" && !shot) return;
    const returnScene = job?.origin ?? (origin === "fill" ? "scan" : origin);
    job = { kind, target, origin: returnScene, shot, reason, started: Date.now() };
    camera = "still";
    toast = null;
    notice = null;
    go("fill");
  }

  function finishJob() {
    const { kind, origin, target, shot } = job;
    if (kind === "fill") {
      const gap = missingGap(target);
      const previous = latest();
      shots.push(makeShot(previous.id + 1, [gap.first, gap.last]));
      gaps = gaps.filter(item => item !== gap);
      selectedGap = gaps[0]?.first;
      if (ledgerHighlight === gap.first) ledgerHighlight = null;
      notice = `撮れました。台帳の ${pageRange(gap.first, gap.last)} に入れました`;
    } else {
      shot.pages.forEach(page => { page.stage = 0; });
      warning = "";
      notice = `撮れました。撮影 ${shotNumber(shot.id)} を更新しました`;
    }
    job = null;
    elapsed = 0;
    phase = 0;
    camera = "captured";
    flash();
    if (origin === "list") filter = "all";
    go(origin);
  }

  function openReview(number) {
    const queue = reviews();
    reviewPage = queue.includes(number) ? number : queue.includes(reviewPage) ? reviewPage : queue[0];
    activeIssue = 0;
    go("review");
  }

  function moveReview(offset) {
    const queue = reviews();
    const next = queue[queue.indexOf(reviewPage) + offset];
    if (next) openReview(next);
  }

  function judgeReview(ok) {
    const queue = reviews();
    const position = queue.indexOf(reviewPage);
    if (position < 0) return;
    if (ok) {
      cleared.add(reviewPage);
      deferred.delete(reviewPage);
    } else deferred.add(reviewPage);
    openReview(queue[position + 1] ?? (ok ? queue[position - 1] : queue[0]));
  }

  function chooseRibbon(number) {
    const gap = missingGap(number);
    ribbonPage = number;
    if (gap) {
      beginJob("fill", gap.first, scene === "list" ? "list" : "scan");
    } else if (issues[number] && !cleared.has(number)) {
      job = null;
      openReview(number);
    } else {
      ribbonPopover = ribbonPopover === number ? null : number;
      render();
    }
  }

  function activate(action) {
    const [name, value] = action.split(":");
    const number = Number(value);
    if (["scan", "list", "review", "resume", "ribbon-return"].includes(name) && job) {
      job = null;
      phase = 0;
      elapsed = 0;
    }
    switch (name) {
      case "demo":
        if (readScene() !== value || !location.hash) location.hash = `scene=${value}`;
        else freshScene(value);
        break;
      case "review": openReview(value ? number : reviewPage); break;
      case "scan": go(paused ? "end" : "scan"); break;
      case "list": go("list"); break;
      case "close-ledger": go(ledgerOrigin === "scan" && paused ? "end" : ledgerOrigin); break;
      case "jump-gap": {
        ledgerHighlight = number;
        render();
        const row = get("#ledger-scroll .highlighted");
        jumpToLedgerGap(row);
        row.focus({ preventScroll: true });
        break;
      }
      case "sound": break;
      case "stop":
        if (stopUntil > Date.now()) {
          paused = true;
          toast = null;
          go("end");
        } else {
          stopUntil = Date.now() + 3000;
          render();
        }
        break;
      case "fill": beginJob("fill", number, scene); break;
      case "cancel-job": {
        const origin = job.origin;
        job = null;
        phase = 0;
        elapsed = 0;
        go(origin);
        break;
      }
      case "retake-latest": beginJob("retake", latest().pages.find(page => page.number)?.number, "scan", latest(), warning || "直前の見開き"); break;
      case "retake-review":
        if (reviews().includes(reviewPage)) beginJob("retake", reviewPage, "review", pageShot(reviewPage), issues[reviewPage][0][0]);
        break;
      case "retake-page":
        beginJob("retake", number, scene, pageShot(number), `p.${number} の見開き`);
        break;
      case "dismiss-toast": toast = null; render(); break;
      case "dismiss-page": ribbonPopover = null; render(); break;
      case "dismiss-notice": notice = null; render(); break;
      case "gap": selectedGap = number; render(); break;
      case "filter": filter = value; get("#page-scroll").scrollTop = 0; render(); break;
      case "discard":
        shots = shots.filter(shot => shot.id !== number || !shot.duplicate);
        notice = `重複した見開き ${shotNumber(number)} を捨てました`;
        render();
        break;
      case "mark": activeIssue = number; render(); break;
      case "format": format = value; render(); break;
      case "previous": moveReview(-1); break;
      case "next": moveReview(1); break;
      case "ok": judgeReview(true); break;
      case "defer": judgeReview(false); break;
      case "ribbon": chooseRibbon(number); break;
      case "map": ribbonPage = number; render(); break;
      case "ribbon-return":
        if (scene === "scan") break;
        ribbonPage = null;
        paused = false;
        camera = "still";
        go("scan");
        break;
      case "resume":
        if (design === "ribbon") ribbonPage = null;
        paused = false;
        camera = "still";
        go("scan");
        break;
      case "finish": finished = true; render(); break;
    }
  }

  app.addEventListener("click", event => {
    enableSound().catch(() => {});
    const control = event.target.closest("[data-action]");
    if (control) activate(control.dataset.action);
  });

  app.addEventListener("pointerover", event => {
    const tick = event.target.closest(".ticks button");
    const tooltip = get(".ribbon-tooltip");
    if (!tick || !tooltip) return;
    const page = Number(tick.dataset.action.split(":")[1]);
    tooltip.style.setProperty("--position", `${Math.max(3, Math.min(97, (page - .5) / 2.4))}%`);
    tooltip.textContent = tick.getAttribute("aria-label");
    tooltip.hidden = false;
  });

  app.addEventListener("pointerout", event => {
    if (event.target.closest(".ticks button")) get(".ribbon-tooltip").hidden = true;
  });

  document.addEventListener("keydown", event => {
    const mapPage = event.target.closest?.(".map-page");
    const mapOffset = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -20, ArrowDown: 20 }[event.key];
    if (mapPage && mapOffset) {
      event.preventDefault();
      const number = Number(mapPage.dataset.action.split(":")[1]) + mapOffset;
      const next = get(`[data-action="map:${number}"]`);
      if (next) {
        activate(next.dataset.action);
        get(`[data-action="map:${number}"]`).focus();
      }
      return;
    }
    const tick = event.target.closest?.(".ticks button");
    if (tick && ["ArrowLeft", "ArrowRight"].includes(event.key)) {
      event.preventDefault();
      const next = event.key === "ArrowLeft" ? tick.previousElementSibling : tick.nextElementSibling;
      if (next) {
        tick.tabIndex = -1;
        next.tabIndex = 0;
        next.focus();
      }
      return;
    }
    if (scene !== "review" || event.altKey || event.ctrlKey || event.metaKey || event.repeat) return;
    const keys = { ArrowLeft: "previous", ArrowRight: "next", Enter: "ok", r: "retake-review", s: "defer" };
    const action = keys[event.key] || keys[event.key.toLowerCase()];
    if (!action || (event.key === "Enter" && event.target.closest?.("button, a"))) return;
    event.preventDefault();
    activate(action);
  });

  window.addEventListener("hashchange", () => freshScene(readScene()));
  window.setInterval(() => {
    if (stopUntil && stopUntil <= Date.now()) {
      stopUntil = 0;
      render();
    }
    if (job) {
      if (Date.now() - job.started >= 6500) finishJob();
      return;
    }
    if (paused || naturalCount >= 121) return;
    elapsed += 250;
    const transitions = [1400, 3400, 4900, 7000, 8650, 10150, 11650, 13150, 15000, 16650, 18150, 20000, 21400, 23000];
    if (elapsed < transitions[phase]) return;
    const sequence = ["turn", "still", "captured", "dark", "turn", "still", "captured", "same", "hands", "still", "captured", "empty", "turn", "still"];
    camera = sequence[phase];
    const capture = camera === "captured";
    if (capture) advanceCapture();
    if (phase === 8) warning = edgeWarning;
    if (cameraStates[camera][2] || phase === 9) sound("warning");
    if (phase === sequence.length - 1) {
      elapsed = 2000;
      phase = 1;
    } else phase += 1;
    updateCamera({ changedShots: capture });
  }, 250);

  freshScene(readScene());
})();
