(() => {
  "use strict";

  const svgImage = (viewBox, artwork) => "data:image/svg+xml;charset=utf-8," +
    encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="${viewBox}">${artwork}</svg>`);

  function pageArtwork({ seed = 1, side = "left", figure = true, heading = true, variant = "photo" } = {}) {
    let value = seed >>> 0;
    const random = () => {
      value = (Math.imul(1664525, value) + 1013904223) >>> 0;
      return value / 4294967296;
    };
    const photo = variant === "photo";
    const gutter = side === "left" ? 148 : 0;
    const outer = side === "left" ? 0 : 148;
    const gradient = `paper-${side}-${seed}`;
    const bars = [];
    for (let y = heading ? 43 : 30; y < 193; y += 4.6) {
      if ((figure && y > 91 && y < 136) || Math.abs(y - 76) < 3 || Math.abs(y - 160) < 3) continue;
      const isLastLine = bars.length % 7 === 6;
      const width = isLastLine ? 38 + random() * 55 : 98 + random() * 23;
      bars.push(`<rect x="13" y="${y}" width="${width.toFixed(1)}" height="1.45" rx=".65" opacity="${(.48 + random() * .28).toFixed(2)}"/>`);
    }
    return `
      <defs><linearGradient id="${gradient}" gradientUnits="userSpaceOnUse" x1="${outer}" x2="${gutter}" y1="0" y2="0">
        <stop stop-color="#eee6d3"/><stop offset=".16" stop-color="#f5efdf"/>
        <stop offset=".82" stop-color="#f2ebda"/><stop offset=".96" stop-color="#d9cdb6"/><stop offset="1" stop-color="#a19682"/>
      </linearGradient></defs>
      <rect width="148" height="210" rx="1" fill="${photo ? `url(#${gradient})` : "#fff"}"/>
      <g fill="#666964">
        <rect x="13" y="14" width="30" height="1.45" rx=".5" opacity=".64"/>
        <path d="M13 19H135" stroke="#8d8d82" stroke-width=".4" opacity=".52"/>
        ${heading ? '<rect x="13" y="27" width="65" height="5" rx=".75"/>' : ""}
        ${bars.join("")}
        ${figure ? `<rect x="23" y="95" width="101" height="30" rx="1" fill="none" stroke="#8c8d82" stroke-width=".7"/>
          <path d="M34 116h19l10-10 12 5 15-9 23 14M34 102v14h79" fill="none" stroke="#95978e" stroke-width=".75"/>
          <rect x="54" y="129" width="40" height="1.3" rx=".6" opacity=".65"/>` : ""}
        <rect x="${side === "left" ? 13 : 125}" y="200" width="10" height="1.65" rx=".6" opacity=".75"/>
      </g>`;
  }

  function dummyPage(options = {}) {
    const paper = pageArtwork(options);
    return options.variant === "rebuild"
      ? svgImage("0 0 148 210", paper)
      : svgImage("0 0 148 210", `<rect width="148" height="210" fill="#e3dccd"/><g transform="translate(1.5 1.5) scale(.98 .985) rotate(-.4 74 105)">${paper}</g>`);
  }

  function dummySpread({ seed = 12, empty = false } = {}) {
    return svgImage("0 0 640 480", `
      <defs>
        <radialGradient id="mat"><stop stop-color="#383d3e"/><stop offset="1" stop-color="#1a1e21"/></radialGradient>
        <linearGradient id="finger" x2="1" y2="1" gradientUnits="objectBoundingBox">
          <stop stop-color="#b78c71"/><stop offset="1" stop-color="#806052"/>
        </linearGradient>
        <pattern id="threads" width="5" height="5" patternUnits="userSpaceOnUse"><path d="M0 0h5M0 0v5" stroke="#cbd1ca" stroke-opacity=".055"/></pattern>
      </defs>
      <rect width="640" height="480" fill="url(#mat)"/>
      <rect width="640" height="480" fill="url(#threads)"/>
      ${empty ? "" : `
        <path d="M98 74Q211 64 320 83Q433 66 543 79L552 411Q430 405 320 416Q210 403 94 411Z" fill="#101515" opacity=".72"/>
        <path d="M103 72L323 80L540 74L543 402L322 408L100 403Z" fill="#bcb09a"/>
        <g transform="translate(105 65) skewY(2.4) scale(1.45 1.54)">${pageArtwork({ seed, side: "left" })}</g>
        <g transform="translate(320 74) skewY(-2.5) scale(1.45 1.54)">${pageArtwork({ seed: seed + 1, side: "right", heading: false })}</g>
        <ellipse cx="116" cy="389" rx="14" ry="32" transform="rotate(-23 116 389)" fill="url(#finger)"/>
        <ellipse cx="522" cy="390" rx="15" ry="31" transform="rotate(25 522 390)" fill="url(#finger)"/>`}`);
  }

  const app = document.querySelector("#app");
  const screen = document.body.dataset.screen;
  const params = new URLSearchParams(location.search);
  const get = (selector) => app.querySelector(selector);
  const spreadName = (number) => String(number).padStart(4, "0");
  const pageRange = (number) => `p.${number * 2 - 2}–${number * 2 - 1}`;
  const action = (name, label, className = "") =>
    `<button type="button" class="${className}" data-action="${name}">${label}</button>`;
  const home = '<a class="home-link" href="index.html">‹ 画面デザイン比較</a>';

  function runScan() {
    const vertical = screen !== "scan-b";
    const retake = screen === "scan-retake";
    const states = [
      ["本なし", "#bac5db"], ["暗い", "#d3aeff"], ["めくり中", "#ffba78"],
      ["手が写っている", "#ff9a9a"], ["静止待ち", "#f6dd8c"],
      ["撮影済み", "#97f0bb"], ["同じページ", "#96d5ff"]
    ];
    const warningText = {
      dark: "照明が暗い",
      hand: "手が写っています",
      blur: "直前のページがぼけています。撮り直してください",
      edge: "本が画面の端にかかっています"
    };
    const target = Number(params.get("spread"));
    const number = retake && target >= 2 && target <= 99 && Number.isInteger(target) ? target : 12;
    const backPage = params.get("from") === "review-b" ? "review-b.html" : "review-a.html";
    const backParams = new URLSearchParams(params);
    backParams.delete("from");
    backParams.delete("spread");
    backParams.delete("reason");
    backParams.delete("done");
    backParams.delete("cancelled");
    const returnUrl = (complete) => {
      const query = new URLSearchParams(backParams);
      if (complete) {
        query.set("done", "1");
        if (!query.has("page")) query.set("page", String(number * 2 - 1));
      } else if (params.get("from") === "review-a" || params.get("from") === "review-b") {
        query.set("cancelled", "1");
      }
      return `${backPage}${query.size ? "?" + query : ""}`;
    };
    let count = retake ? 0 : 12;
    let state = retake ? 0 : 4;
    const blurredShots = new Set([12]);
    let phase = "ready";
    const warnings = new Set(retake ? [] : ["blur"]);
    const blurredReference = params.get("reason") !== "review";
    let audio;
    let stopTimer;
    let stopped = false;
    let replaceNext = false;
    let cameraKey = "";

    function enableSound() {
      if (!audio) audio = new (window.AudioContext || window.webkitAudioContext)();
      if (audio.state === "suspended") audio.resume().catch(() => {});
      get('[data-action="sound"]').hidden = true;
    }

    function playSound(kind) {
      if (!audio) return;
      const preset = get("#warning-sound").value;
      const tones = kind === "success" ? [[1200, .12, 0]]
        : preset === "low" ? [[440, .15, 0], [440, .15, .23]]
        : preset === "fall" ? [[880, .15, 0], [587, .15, .15]]
        : [[220, .35, 0, "square"]];
      const start = audio.currentTime + .02;
      for (const [frequency, duration, offset, type = "sine"] of tones) {
        const oscillator = audio.createOscillator();
        const gain = audio.createGain();
        const at = start + offset;
        oscillator.type = type;
        oscillator.frequency.value = frequency;
        gain.gain.setValueAtTime(.001, at);
        gain.gain.exponentialRampToValueAtTime(type === "square" ? .025 : .11, at + .012);
        gain.gain.exponentialRampToValueAtTime(.001, at + duration);
        oscillator.connect(gain).connect(audio.destination);
        oscillator.start(at);
        oscillator.stop(at + duration);
      }
    }

    const status = `<div class="scan-status" id="scan-status" aria-live="polite">
      <strong id="state"></strong><span class="scan-count"><b id="count"></b> 枚</span><small class="fps">7.9 fps</small>
    </div>`;
    const preview = `<figure class="preview" id="preview">
      <img id="camera" alt="書画カメラのダミー映像">
      <figcaption>カメラ映像</figcaption>
    </figure>`;
    const stop = action("stop", "停止", "danger stop-button");
    const retry = action("retry", "直前を撮り直す", "capture-button");
    const warningArea = '<div id="warnings" class="warnings" aria-live="polite" hidden></div>';
    const flow = '<div id="retake-flow" class="retake-flow" aria-live="polite"></div>';
    const recent = `<section class="recent"><h2>${retake ? "置くページの目印" : "直前に撮った見開き"}</h2><div id="recent"></div></section>`;
    const aside = `<aside class="scan-aside" aria-label="撮影の状態">
      ${status}
      ${recent}
      ${warningArea}
      <div class="aside-actions">${retry}${stop}</div>
    </aside>`;
    const filmstrip = vertical
      ? '<section class="filmstrip"><h2>撮影したページ</h2><div id="film" class="film" aria-label="撮影したページ"></div></section>'
      : '<details class="filmstrip"><summary>撮影したページ</summary><div id="film" class="film" aria-label="撮影したページ"></div></details>';

    app.className = `scan-shell ${vertical ? "scan-vertical" : "scan-horizontal"}${retake ? " scan-retake" : ""}`;
    app.innerHTML = `
      <header class="scan-header">
        <div class="scan-title">${home}<h1>書籍スキャン</h1></div>
        ${retake ? `<a class="button" href="${returnUrl(false)}" id="cancel-retake">撮り直しをやめる</a>` : (vertical ? retry : "")}
        ${action("sound", "🔇 音が出ません — クリックで有効化", "sound-button")}
        ${screen === "scan-a" ? stop : ""}
      </header>
      ${retake ? `<section class="retake-banner">
        <div class="retake-instructions"><h2>撮り直し: 見開き ${spreadName(number)}（${pageRange(number)}）</h2>
          <p>この見開きを置いてください。撮れたら確認画面に戻ります。</p>
          <p id="retake-original-note">元の ${spreadName(number)}.jpg はそのまま残ります。</p>
        </div>
        ${recent}
      </section>` : ""}
      ${vertical ? `<div class="scan-stage">${preview}${status}${warningArea}${retake ? flow : ""}</div>`
        : `<div class="scan-stage">${preview}${aside}</div>`}
      ${retake ? "" : filmstrip}
      <details class="demo">
        <summary>デモ操作</summary>
        <div class="demo-content">
          <div class="demo-actions">
            ${action("state", "状態を切り替える")}${action("capture", "撮影する", "capture-button")}
            ${action("blur", "警告: ぼけ")}${action("hand", "警告: 手")}${action("edge", "警告: 端")}${action("clear", "警告を消す")}
          </div>
          <div class="demo-audio">
            ${action("success-sample", "成功音を聞く")}
            <label for="warning-sound">警告音</label>
            <select id="warning-sound">
              <option value="low" selected>低い音 2 回</option><option value="fall">下がる 2 音</option><option value="buzz">ブザー</option>
            </select>
            ${action("warning-sample", "警告音を聞く")}
          </div>
        </div>
      </details>`;

    function thumbnail(id, isBlurred, badge = "ぼけ") {
      return `<figure class="shot${isBlurred ? " blurred" : ""}">
        <div class="shot-image"><img src="${dummySpread({ seed: id })}" alt="">
        ${badge ? `<span class="shot-badge">${badge}</span>` : ""}</div>
        <figcaption>${spreadName(id)}.jpg</figcaption></figure>`;
    }

    function resetStopButton() {
      const button = get('[data-action="stop"]');
      clearTimeout(stopTimer);
      stopTimer = undefined;
      button.textContent = stopped ? "撮影を再開する" : "停止";
    }

    function renderState() {
      const [label, color] = states[state];
      get("#state").textContent = stopped ? "停止しました" : label;
      get("#scan-status").style.setProperty("--status", stopped ? states[0][1] : color);
      get("#count").textContent = count;
      const key = `${state === 0}:${retake ? number : count}`;
      if (key !== cameraKey) {
        get("#camera").src = dummySpread({ seed: retake ? number : count, empty: state === 0 });
        cameraKey = key;
      }
    }

    function renderShots() {
      if (retake || !vertical) {
        const isBlurred = retake ? blurredReference : blurredShots.has(count);
        get("#recent").innerHTML = thumbnail(retake ? number : count, isBlurred,
          isBlurred ? "ぼけ" : (retake ? "要確認" : ""));
      }
      if (!retake) {
        const first = Math.max(1, count - 11);
        get("#film").innerHTML = Array.from({ length: count - first + 1 }, (_, offset) => {
          const id = count - offset;
          const isBlurred = blurredShots.has(id);
          return thumbnail(id, isBlurred, isBlurred ? "ぼけ" : "");
        }).join("");
      }
    }

    function renderWarnings() {
      const container = get("#warnings");
      const visible = [...warnings].reverse();
      if (vertical) visible.splice(1);
      container.hidden = visible.length === 0;
      container.innerHTML = visible.map((key) => `<div class="warning">
        <span aria-hidden="true">⚠</span><span>${warningText[key]}</span>
        ${vertical && !retake && key === "blur" ? retry : ""}
      </div>`).join("");
    }

    function setState(next) {
      for (const key of ["dark", "hand"]) warnings.delete(key);
      const warning = { 1: "dark", 3: "hand" }[next];
      if (warning) {
        warnings.add(warning);
        playSound("warning");
      }
      state = next;
      renderState();
      renderWarnings();
    }

    function flash() {
      const frame = get("#preview");
      frame.classList.remove("flash");
      void frame.offsetWidth;
      frame.classList.add("flash");
    }

    function processRetake() {
      phase = "processing";
      get("#cancel-retake").hidden = true;
      get("#retake-original-note").hidden = true;
      const panel = get("#retake-flow");
      panel.innerHTML = '<p>撮れました。補正・OCR・再現をしています…</p><progress aria-label="処理の進捗" max="100" value="0"></progress>';
      const progress = panel.querySelector("progress");
      let value = 0;
      const timer = setInterval(() => {
        value += 10;
        progress.value = value;
        if (value < 100) return;
        clearInterval(timer);
        phase = "done";
        panel.innerHTML = `<div class="retake-return"><p id="return-countdown">5 秒後に確認画面に戻ります</p>
          <a class="button capture-button" href="${returnUrl(true)}">確認画面に戻る</a></div>`;
        let seconds = 5;
        const countdown = setInterval(() => {
          seconds -= 1;
          if (seconds === 0) {
            clearInterval(countdown);
            location.href = returnUrl(true);
          } else get("#return-countdown").textContent = `${seconds} 秒後に確認画面に戻ります`;
        }, 1000);
      }, 150);
    }

    function capture() {
      if (stopped || phase !== "ready") return;
      if (retake && state !== 4 && state !== 5) {
        setState(4);
        return;
      }
      if (!replaceNext) count += 1;
      replaceNext = false;
      blurredShots.delete(count);
      warnings.clear();
      setState(5);
      renderShots();
      flash();
      playSound("success");
      if (retake) processRetake();
    }

    function nextState() {
      if (stopped || phase !== "ready") return;
      setState((state + 1) % states.length);
    }

    function retryCapture() {
      if (stopped) return;
      replaceNext = true;
      warnings.delete("blur");
      setState(4);
    }

    function toggleStop() {
      const button = get('[data-action="stop"]');
      if (!stopped && !stopTimer) {
        button.textContent = "本当に停止しますか？ もう一度押すと停止";
        stopTimer = setTimeout(resetStopButton, 3000);
        return;
      }
      stopped = !stopped;
      resetStopButton();
      renderState();
      app.querySelectorAll('[data-action="retry"]').forEach((button) => { button.disabled = stopped; });
    }

    function showWarning(key) {
      if (phase !== "ready") return;
      warnings.delete(key);
      warnings.add(key);
      if (key === "blur" && !retake) {
        blurredShots.add(count);
        renderShots();
      }
      renderWarnings();
      playSound("warning");
    }

    const actions = {
      sound: enableSound, state: nextState, capture, stop: toggleStop, retry: retryCapture,
      blur: () => showWarning("blur"), hand: () => showWarning("hand"), edge: () => showWarning("edge"),
      clear: () => { warnings.clear(); renderWarnings(); },
      "success-sample": () => playSound("success"), "warning-sample": () => playSound("warning")
    };
    app.addEventListener("click", (event) => {
      const button = event.target.closest("[data-action]");
      if (button || event.target.closest(".demo summary")) enableSound();
      if (!button) return;
      actions[button.dataset.action]();
    });

    renderState();
    renderShots();
    renderWarnings();
  }

  const issueTypes = {
    image: ["再現できず画像のページ", "ページ全体を画像として再現しています。"],
    rewrite: ["本文を書き換え", "本文の書き換え: OCR『ダミーの本文』→ Haiku『ダミー本文』"],
    low: ["OCR の信頼度が低い行", "OCR の信頼度が低い行: 『ダミーの本文です。』を元ページと照合してください。"],
    blur: ["ぼけ 0.19", "ぼけ 0.19: 文字の輪郭がぼけています。"],
    skip: ["ページ番号が飛んでいる（2 枚めくり？）", "ページ番号が飛んでいます。見開きの順番を確認してください。"],
    figure: ["図の位置ずれ", "ダミーの図の位置を元ページと照合してください。"],
    caption: ["図の説明を確認", "図の説明: OCR『ダミーの図』→ Haiku『ダミー図』"],
    code: ["コードの行分けを確認", "ダミーのコードの行分けを元ページと照合してください。"],
    page: ["ページ番号を確認", "ページ番号の位置を元ページと照合してください。"]
  };
  const issue = (type, x, y, w, h, label) => ({
    type, label: label || issueTypes[type][0], detail: issueTypes[type][1], x, y, w, h
  });
  const symbols = ["①", "②", "③", "④", "⑤"];
  const reviewPages = [
    { page: 18, issues: [] },
    { page: 19, issues: [issue("image")] },
    { page: 20, issues: [issue("low", 8, 40, 84, 6, "OCR の信頼度が低い行 5")] },
    { page: 21, issues: [] },
    { page: 22, issues: [] },
    { page: 23, issues: [issue("rewrite", 8, 20, 84, 9, "本文を書き換え 2 か所"), issue("rewrite", 8, 68, 84, 9), issue("blur")] },
    { page: 24, issues: [issue("skip", 76, 91, 18, 7)] },
    { page: 25, issues: [issue("figure", 14, 44, 72, 17)] },
    { page: 26, issues: [] },
    { page: 27, issues: [issue("caption", 30, 60, 40, 5)] },
    { page: 28, issues: [issue("code", 9, 75, 82, 12)] },
    { page: 29, issues: [issue("page", 76, 91, 18, 7)] },
    { page: 30, issues: [] },
    { page: 31, issues: [] }
  ].map((entry) => {
    const number = Math.floor(entry.page / 2) + 1;
    const side = entry.page % 2 ? "right" : "left";
    const issues = [...entry.issues]
      .sort((a, b) => (a.y ?? 100) - (b.y ?? 100))
      .map((item, index) => ({ ...item, marker: item.y === undefined ? "" : symbols[index] }));
    return { ...entry, issues, number, side, name: spreadName(number) + (side === "right" ? "R" : "L") };
  });
  const flagged = reviewPages.filter((entry) => entry.issues.length);
  const results = { o: "OK", s: "あとで", p: "撮り直し待ち" };

  function runReview() {
    const overlay = screen === "review-b";
    const verdicts = new Map();
    const saved = params.get("results") || "";
    const savedPages = saved.length === reviewPages.length ? reviewPages : flagged;
    savedPages.forEach((entry, index) => {
      if (Object.prototype.hasOwnProperty.call(results, saved[index])) verdicts.set(entry.page, saved[index]);
    });
    const retakes = new Map();
    for (const item of params.get("retaken")?.split(",") || []) {
      const [number, count] = item.split(":").map(Number);
      if (Number.isSafeInteger(count) && count > 0 && reviewPages.some((entry) => entry.number === number)) {
        retakes.set(number, count);
      }
    }
    const needsReview = (entry) => entry.issues.length > 0 || retakes.has(entry.number) || verdicts.has(entry.page);
    const queuePages = () => reviewPages.filter(needsReview);
    const isRecheck = (entry) => retakes.has(entry.number) && !verdicts.has(entry.page);
    const imageSeed = (entry) => entry.page + 100 * (retakes.get(entry.number) || 0);
    const pageIssues = (entry) => retakes.has(entry.number)
      ? entry.issues.filter((item) => item.type !== "blur")
      : entry.issues;
    let showAll = params.get("scope") === "all";
    let current = reviewPages.find((entry) => entry.page === Number(params.get("page"))) || flagged[0];
    const cancelled = params.get("cancelled") === "1";
    if (params.get("done") === "1") {
      retakes.set(current.number, (retakes.get(current.number) || 0) + 1);
      for (const entry of reviewPages) {
        if (entry.number === current.number) verdicts.delete(entry.page);
      }
    } else if (!showAll && !cancelled && !needsReview(current)) current = flagged[0];
    let format = "html";
    let mode = "split";
    if (overlay) mode = "slider";
    let selected = -1;
    let zoomed = false;
    let spaceHeld = false;
    let split = 50;
    let dragging = false;

    const modeButtons = `<div class="segmented" aria-label="比較方法">
      ${action("slider", "スライダー")}${action("switch", "切り替え（Space）")}${action("split", "左右に並べる")}
    </div>`;
    const tabs = `<div class="segmented format-tabs" aria-label="再現形式">
      ${action("html", "HTML")}${action("pdf", "PDF")}
    </div>`;
    const controls = `<nav class="review-actions" aria-label="判定とページ移動">
      ${action("prev", "← 前")}${action("ok", "OK <kbd>Enter</kbd>", "approve")}
      ${action("retake", "撮り直す <kbd>R</kbd>", "retake-button")}${action("later", "あとで <kbd>S</kbd>")}${action("next", "次 →")}
    </nav>`;
    app.className = `review-shell${overlay ? " review-overlay" : ""}`;
    app.innerHTML = `
      <header class="review-header">
        <div class="review-title">${home}<h1>ページ確認</h1></div>
        <div class="review-progress"><strong id="progress-text"></strong><progress id="review-progress" aria-label="表示中のページ"></progress></div>
        <div class="review-position"><strong id="page-name"></strong><span class="verdict" id="current-verdict"></span></div>
        <div class="segmented scope" aria-label="表示するページ">${action("flagged", "要確認だけ")}${action("all", "全ページ")}</div>
      </header>
      ${overlay ? "" : '<div id="reasons" class="reasons"></div>'}
      <div class="review-workspace">
        <section class="comparison" aria-label="ページの比較">
          ${overlay ? `<div class="compare-toolbar">${modeButtons}${tabs}</div>` : ""}
          <div id="compare" class="compare"></div>
          ${overlay ? `<div class="split-control" id="split-control">
            <label for="split-range">元ページ</label><input type="range" id="split-range" min="0" max="100" value="50" aria-label="元ページの表示範囲"><span>再現</span>
          </div>` : ""}
        </section>
        <section class="issues" aria-labelledby="issue-heading">
          <div class="issues-heading"><h2 id="issue-heading">問題箇所</h2><span id="issue-count"></span>
            ${overlay ? action("unzoom", "全体を表示", "unzoom") : ""}</div>
          ${overlay ? '<div id="reasons" class="reasons"></div>' : ""}
          <div id="issue-list" class="issue-list"></div>
        </section>
      </div>
      ${controls}
      <section class="queue" aria-labelledby="queue-heading">
        <div class="queue-title"><h2 id="queue-heading">要確認ページ</h2><span id="queue-count"></span>
          ${action("summary", "まとめを見る", "summary-button")}</div>
        <div id="queue-items" class="queue-items"></div>
      </section>
      <dialog id="retake-dialog" aria-labelledby="retake-title">
        <h2 id="retake-title">撮り直しの確認</h2><p id="retake-message"></p>
        <div class="dialog-actions">${action("cancel", "戻る <kbd>Esc</kbd>")}<a id="retake-link" class="button approve" href="scan-retake.html">撮影画面を開く <kbd>Enter</kbd></a></div>
      </dialog>
      <dialog id="summary-dialog" aria-labelledby="summary-title">
        <h2 id="summary-title">確認結果</h2><p id="summary-text"></p>
        <div class="dialog-actions">${action("close-summary", "判定を見直す")}
          <a id="summary-retake" class="button approve" hidden></a>
          <a class="button" href="index.html">終了</a></div>
      </dialog>`;

    const retakeDialog = get("#retake-dialog");
    const summaryDialog = get("#summary-dialog");
    const visiblePages = () => showAll ? reviewPages : queuePages();

    function retakeUrl(entry) {
      const query = new URLSearchParams({
        from: screen, page: entry.page, spread: entry.number,
        results: reviewPages.map((item) => verdicts.get(item.page) || "-").join(""),
        retaken: [...retakes].map(([number, count]) => `${number}:${count}`).join(","),
        scope: showAll ? "all" : "flagged",
        reason: pageIssues(entry).some((item) => item.type === "blur") ? "blur" : "review"
      });
      return `scan-retake.html?${query}`;
    }

    function setPressed(name, pressed) {
      const button = get(`[data-action="${name}"]`);
      if (button) button.setAttribute("aria-pressed", String(pressed));
    }

    function paperLayers(entry, kind) {
      const original = kind === "original";
      const photo = dummyPage({ seed: imageSeed(entry), side: entry.side, variant: "photo" });
      const rebuild = pageIssues(entry).some((item) => item.type === "image")
        ? `<img src="${photo}" alt="画像によるダミーの再現">`
        : `<div class="rebuild-page">
            <div class="paper-running">ダミーのページ</div>
            <div class="paper-heading">ダミーの見出し</div>
            <p>ダミーの本文です。ダミーの本文です。ダミーの本文です。ダミーの本文です。</p>
            <p>ダミーの本文です。ダミーの本文です。ダミーの本文です。ダミーの本文です。</p>
            <figure><div class="paper-diagram" aria-hidden="true"></div><figcaption>図 1 ダミーの図</figcaption></figure>
            <p>ダミーの本文です。ダミーの本文です。ダミーの本文です。</p>
            <pre>ダミーのコード
    ダミーの行</pre>
            <p class="paper-number">${entry.page}</p>
          </div>`;
      return original ? `<img src="${photo}" alt="元ページのダミー画像">` : rebuild;
    }

    function markers(entry) {
      return pageIssues(entry).map((item, index) => item.marker ?
        `<button class="issue-marker" type="button" data-issue="${index}"
          aria-label="${item.marker} ${item.label}" aria-pressed="false"
          style="--x:${item.x}%;--y:${item.y}%;--w:${item.w}%;--h:${item.h}%"><span>${item.marker}</span></button>` : "").join("");
    }

    function paper(entry, kind) {
      const isOverlay = kind === "both";
      const original = kind === "original" || isOverlay;
      const rebuild = kind === "rebuild" || isOverlay;
      return `<div class="page-bed"><div class="paper-frame${format === "pdf" && rebuild ? " pdf-paper" : ""}">
        <div class="paper-zoom">
          ${rebuild ? `<div class="paper-layer paper-rebuild">${paperLayers(entry, "rebuild")}</div>` : ""}
          ${original ? `<div class="paper-layer paper-original">${paperLayers(entry, "original")}</div>` : ""}
          ${markers(entry)}
        </div>
        ${isOverlay ? '<span class="split-line" aria-hidden="true"><b>↔</b></span>' : ""}
      </div></div>`;
    }

    function renderComparison() {
      const compare = get("#compare");
      spaceHeld = false;
      compare.className = `compare compare-${mode}`;
      if (mode === "split") {
        compare.innerHTML = `<article class="compare-pane"><header><h2>元ページ（補正済み）</h2></header>${paper(current, "original")}</article>
          <article class="compare-pane"><header><h2>再現</h2>${overlay ? "" : tabs}</header>${paper(current, "rebuild")}</article>`;
      } else {
        compare.innerHTML = `<article class="compare-pane"><header><h2 id="layer-label">${mode === "slider" ? "元ページと再現" : "再現"}</h2>
          ${mode === "switch" ? action("peek", "元ページを表示", "peek") : '<small>境界線を左右にドラッグ</small>'}</header>${paper(current, "both")}</article>`;
      }
      if (overlay) {
        get("#split-control").hidden = mode !== "slider";
        for (const name of ["slider", "switch", "split"]) setPressed(name, name === mode);
        updateSplit(split);
      }
      setPressed("html", format === "html");
      setPressed("pdf", format === "pdf");
      updateMarkers();
    }

    function updateMarkers() {
      app.querySelectorAll("[data-issue]").forEach((button) => {
        button.setAttribute("aria-pressed", String(Number(button.dataset.issue) === selected));
      });
      if (!overlay) return;
      const button = get('[data-action="unzoom"]');
      button.hidden = !zoomed;
      const selectedIssue = pageIssues(current)[selected];
      app.querySelectorAll(".paper-zoom").forEach((layer) => {
        layer.classList.toggle("zoomed", zoomed);
        if (zoomed && selectedIssue) {
          const { x, y, w, h } = selectedIssue;
          layer.style.transformOrigin = `${x + w / 2}% ${y + h / 2}%`;
          const zoom = Math.max(1.25, Math.min(2.15, 90 / w, 88 / h));
          layer.style.setProperty("--zoom", zoom);
        }
      });
      if (mode === "slider") updateSplit(split);
    }

    function renderQueue() {
      const queue = queuePages();
      get("#queue-count").textContent = `${verdicts.size} / ${queue.length} 判定済み`;
      get('[data-action="summary"]').hidden = verdicts.size < queue.length;
      get("#queue-items").innerHTML = queue.map((entry) => {
        const verdict = verdicts.get(entry.page);
        const recheck = isRecheck(entry);
        return `<button type="button" class="queue-item" data-page="${entry.page}" aria-current="${entry === current ? "true" : "false"}">
          <img src="${dummyPage({ seed: imageSeed(entry), side: entry.side })}" alt="">
          <span><strong>${entry.name}</strong><span class="verdict" data-verdict="${verdict || (recheck ? "recheck" : "")}">${results[verdict] || (recheck ? "再確認" : "未判定")}</span></span>
        </button>`;
      }).join("");
      get("#queue-items").querySelector('[aria-current="true"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }

    function renderReview() {
      const pages = visiblePages();
      const index = pages.indexOf(current);
      const verdict = verdicts.get(current.page);
      const reviewable = needsReview(current);
      const recheck = isRecheck(current);
      const progress = get("#review-progress");
      progress.max = pages.length;
      progress.value = index + 1;
      get("#progress-text").textContent = `確認 ${index + 1} / ${pages.length}`;
      get("#page-name").textContent = `${current.name}（p.${current.page}）`;
      get("#current-verdict").textContent = results[verdict] || (recheck ? "撮り直し済み・再確認" : (reviewable ? "未判定" : "指摘なし"));
      get("#current-verdict").dataset.verdict = verdict || (recheck ? "recheck" : "");
      setPressed("flagged", !showAll);
      setPressed("all", showAll);
      get('[data-action="prev"]').disabled = index === 0;
      get('[data-action="next"]').disabled = index === pages.length - 1;
      get('[data-action="later"]').disabled = !reviewable;
      get('[data-action="ok"]').disabled = !reviewable;
      const issues = pageIssues(current);
      const reasons = issues.filter((item, _, items) =>
        item.label !== "本文を書き換え" || !items.some((other) => other.label.startsWith("本文を書き換え ")));
      get("#reasons").innerHTML = reasons.length
        ? reasons.map((item) => `<span class="reason">${item.label}</span>`).join("")
        : '<span class="reason reason-none">確認が必要な箇所はありません</span>';
      get("#issue-count").textContent = `${issues.length} 件`;
      get("#issue-list").innerHTML = issues.map((item, itemIndex) =>
        `<button type="button" class="issue-item" data-issue="${itemIndex}" aria-pressed="false">
          <span class="issue-symbol">${item.marker || "ページ全体"}</span><span>${item.detail}</span>
        </button>`).join("");
      renderComparison();
      renderQueue();
    }

    function openPage(entry) {
      current = entry;
      selected = -1;
      zoomed = false;
      renderReview();
    }

    function navigate(offset) {
      const pages = visiblePages();
      const entry = pages[pages.indexOf(current) + offset];
      if (entry) openPage(entry);
    }

    function showSummary() {
      const queue = queuePages();
      const counts = { o: 0, s: 0, p: 0 };
      verdicts.forEach((value) => { counts[value] += 1; });
      const pendingText = counts.p ? `、撮り直し待ち ${counts.p}` : "";
      const retakenText = retakes.size ? `（撮り直した見開き ${retakes.size}）` : "";
      get("#summary-text").textContent = `要確認 ${queue.length} 枚: OK ${counts.o}、あとで ${counts.s}${pendingText}${retakenText}`;
      const entry = queue.find((item) => verdicts.get(item.page) === "p");
      const link = get("#summary-retake");
      link.hidden = !entry;
      if (entry) {
        link.href = retakeUrl(entry);
        link.textContent = `残りの撮り直し（${counts.p} 件）`;
      }
      summaryDialog.showModal();
    }

    function judge(verdict) {
      if (verdict === "p" || needsReview(current)) verdicts.set(current.page, verdict);
      const unjudged = queuePages().filter((entry) => !verdicts.has(entry.page));
      const mate = retakes.has(current.number) && unjudged.find((entry) => entry.number === current.number);
      const next = mate || unjudged.find((entry) => entry.page > current.page) || unjudged[0];
      if (next) openPage(next);
      else {
        renderReview();
        showSummary();
      }
    }

    function requestRetake() {
      get("#retake-message").textContent = `見開き ${spreadName(current.number)}（${pageRange(current.number)}）を撮り直します。撮影画面を開きます。`;
      get("#retake-link").href = retakeUrl(current);
      retakeDialog.showModal();
      get("#retake-link").focus();
    }

    function changeScope(all) {
      showAll = all;
      if (all || needsReview(current)) openPage(current);
      else {
        const queue = queuePages();
        openPage(queue.find((entry) => entry.page > current.page) || queue[0]);
      }
    }

    function updateSplit(value) {
      split = Math.round(Math.max(0, Math.min(100, value)));
      const compare = get("#compare");
      compare.style.setProperty("--split", `${split}%`);
      const frame = compare.querySelector(".paper-frame");
      const layer = frame?.querySelector(".paper-zoom");
      const layerWidth = layer?.getBoundingClientRect().width || 1;
      if (mode === "slider" && frame) {
        const frameRect = frame.getBoundingClientRect();
        const x = frameRect.left + frameRect.width * split / 100;
        const inner = (x - layer.getBoundingClientRect().left) / layerWidth * 100;
        compare.style.setProperty("--layer-split", `${Math.max(0, Math.min(100, inner))}%`);
      }
      get("#split-range").value = split;
    }

    function peek(active) {
      if (mode !== "switch") return;
      spaceHeld = active;
      get("#compare").classList.toggle("show-original", active);
      get("#layer-label").textContent = active ? "元ページ（補正済み）" : "再現";
      const button = get('[data-action="peek"]');
      button.textContent = active ? "再現を表示" : "元ページを表示";
      button.setAttribute("aria-pressed", String(active));
    }

    function changeMode(next) {
      mode = next;
      renderComparison();
    }

    const actions = {
      prev: () => navigate(-1), next: () => navigate(1), ok: () => judge("o"), later: () => judge("s"),
      retake: requestRetake, cancel: () => retakeDialog.close(), summary: showSummary,
      "close-summary": () => summaryDialog.close(),
      flagged: () => changeScope(false), all: () => changeScope(true),
      html: () => { format = "html"; renderComparison(); }, pdf: () => { format = "pdf"; renderComparison(); },
      slider: () => changeMode("slider"), switch: () => changeMode("switch"), split: () => changeMode("split"),
      peek: () => peek(!spaceHeld), unzoom: () => { zoomed = false; updateMarkers(); }
    };
    app.addEventListener("click", (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.dataset.issue !== undefined) {
        selected = Number(button.dataset.issue);
        zoomed = overlay && Boolean(pageIssues(current)[selected].marker);
        updateMarkers();
        get(`.issue-item[data-issue="${selected}"]`).scrollIntoView({ block: "nearest" });
      } else if (button.dataset.page) {
        openPage(queuePages().find((entry) => entry.page === Number(button.dataset.page)));
        get(`.queue-item[data-page="${current.page}"]`).focus({ preventScroll: true });
      } else actions[button.dataset.action]?.();
    });
    if (overlay) {
      const compare = get("#compare");
      get("#split-range").addEventListener("input", (event) => updateSplit(Number(event.target.value)));
      const pointerSplit = (event) => {
        const { left, width } = compare.querySelector(".paper-frame").getBoundingClientRect();
        updateSplit((event.clientX - left) / width * 100);
      };
      compare.addEventListener("pointerdown", (event) => {
        if (mode !== "slider" || event.button !== 0 || event.target.closest("button") || !event.target.closest(".paper-frame")) return;
        dragging = true;
        compare.setPointerCapture(event.pointerId);
        pointerSplit(event);
      });
      compare.addEventListener("pointermove", (event) => { if (dragging) pointerSplit(event); });
      compare.addEventListener("lostpointercapture", () => { dragging = false; });
      window.addEventListener("resize", () => updateSplit(split));
      window.addEventListener("blur", () => peek(false));
    }

    document.addEventListener("keydown", (event) => {
      if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
      if (retakeDialog.open) {
        if (event.key === "Enter" && !event.repeat && event.target !== get('[data-action="cancel"]')) {
          event.preventDefault();
          location.href = get("#retake-link").href;
        }
        return;
      }
      if (summaryDialog.open || event.target.matches("input, select, textarea")) return;
      if (event.code === "Space" && mode === "switch") {
        event.preventDefault();
        if (!event.repeat) peek(true);
        return;
      }
      if (event.key === "Enter" && event.target.matches("button:focus-visible, a:focus-visible")) return;
      const name = { Enter: "ok", r: "retake", s: "later", ArrowLeft: "prev", ArrowRight: "next" }[event.key === "Enter" ? event.key : (event.key.length === 1 ? event.key.toLowerCase() : event.key)];
      if (!name) return;
      event.preventDefault();
      if (!event.repeat && !get(`[data-action="${name}"]`).disabled) actions[name]();
    });
    document.addEventListener("keyup", (event) => {
      if (event.code === "Space" && spaceHeld) peek(false);
    });

    if (cancelled && params.get("done") !== "1") judge("p");
    else renderReview();
  }

  if (screen.startsWith("scan-")) runScan();
  if (screen.startsWith("review-")) runReview();
})();
