(() => {
  "use strict";

  const D = window.progressData;
  const app = document.querySelector("#app");
  const toastArea = document.querySelector("#toast-area");

  const PROC = D.PROCESS_STEPS;
  const STATUS_TEXT = { done: "済み", processing: "処理中", waiting: "待ち", failed: "止まった", stale: "撮り直し後で古い" };
  const GLYPH = { done: "✓", processing: "◐", waiting: "・", failed: "!", stale: "↻" };
  const FILTERS = { open: "済んでいないものだけ", all: "すべて", failed: "止まったもの" };

  let st = D.makeState("running");
  let filter = "open";
  let selected = null;
  const openHist = new Set();
  let ticker;
  let toastTimer;

  const esc = text => String(text ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  const dur = sec => (sec >= 60 ? `${Math.floor(sec / 60)} 分${sec % 60 ? ` ${sec % 60} 秒` : ""}` : `${sec} 秒`);
  const range = (from, to) => Array.from({ length: to - from + 1 }, (_, i) => from + i);

  // ---------- 状態の読み取り ----------
  function pageStatus(n, j) {
    if (st.done.has(n)) return "done";
    const proc = D.PAGE_STEPS[j] && PROC.indexOf(D.PAGE_STEPS[j]);
    if (st.batch && st.batch.shots.includes(n)) {
      if (proc < st.batch.stage) return "done";
      if (proc === st.batch.stage) return st.batch.failed ? "failed" : "processing";
      return "waiting";
    }
    return st.stale.has(n) ? "stale" : "waiting";
  }

  const shotList = () => range(1, D.BOOK.shots);
  const pending = () => [...st.leftover, ...st.queue];

  function spreadSummary(n) {
    const list = D.PAGE_STEPS.map((_, j) => pageStatus(n, j));
    const at = s => D.PAGE_STEPS[list.indexOf(s)].label;
    if (list.includes("failed")) return `止まった（${at("failed")}）`;
    if (list.includes("processing")) return `処理中（${at("processing")}）`;
    if (list.every(s => s === "done")) return "済み";
    if (list.includes("stale")) return "撮り直し後で古い";
    return "待ち";
  }
  const isOpen = n => D.PAGE_STEPS.some((_, j) => pageStatus(n, j) !== "done");
  const isFailed = n => D.PAGE_STEPS.some((_, j) => pageStatus(n, j) === "failed");

  function pageRange(n) {
    const [a, b] = D.pages(n);
    return `p.${a}〜${b}`;
  }
  // 連続する撮影番号をまとめる: 0041〜0044（p.81〜88）・0012（p.23〜24）
  function shotText(shots) {
    const sorted = [...shots].sort((a, b) => a - b);
    const groups = [];
    sorted.forEach(n => {
      const last = groups[groups.length - 1];
      if (last && last[last.length - 1] === n - 1) last.push(n);
      else groups.push([n]);
    });
    return groups.map(g => {
      const first = g[0];
      const last = g[g.length - 1];
      const label = first === last ? D.pad(first) : `${D.pad(first)}〜${D.pad(last)}`;
      return `${label}（p.${D.pages(first)[0]}〜${D.pages(last)[1]}）`;
    }).join("・");
  }

  // 実行中の工程の並び。仕上げの実行中だけ PDF と Markdown が付く。
  function currentIndex() {
    if (st.batch) return st.batch.stage;
    if (st.finish.phase === "pdf") return PROC.length;
    if (st.finish.phase === "md") return PROC.length + 1;
    return -1;
  }
  const activeSteps = () => (currentIndex() >= PROC.length ? [...PROC, ...D.FINISH_STEPS] : PROC);

  function stepSeconds(step) { return step.sec; }

  function etaText() {
    const idx = currentIndex();
    if (idx < 0) return "";
    const all = [...PROC, ...D.FINISH_STEPS];
    let sec = all.slice(idx).reduce((sum, step) => sum + step.avg, 0) - all[idx].avg / 2;
    if (st.batch) {
      const more = Math.ceil(pending().length / D.BATCH_SIZE);
      sec += more * PROC.reduce((sum, step) => sum + step.avg, 0);
    }
    if (sec <= 0) return "目安: もうすぐ済む";
    return sec < 60 ? "目安: あと 1 分足らず" : `目安: あと約 ${Math.round(sec / 60)} 分`;
  }

  function overall() {
    if (st.noProcess) return { cls: "off", label: "処理しない" };
    if (st.failed) return { cls: "failed", label: "止まりました" };
    if (st.batch || ["pdf", "md"].includes(st.finish.phase)) return { cls: "running", label: "処理中" };
    if (st.finish.phase === "wait") return { cls: "wait", label: "仕上げ待ち" };
    if (pending().length) return { cls: "wait", label: "待ち" };
    return { cls: "done", label: "すべて済み" };
  }

  // ---------- 描画 ----------
  function banner() {
    if (!st.failed) return "";
    return `<section class="p-banner" role="alert" aria-label="止まった処理">
      <div><strong>${esc(st.failed.reason)}</strong><p>${esc(st.failed.hint)}</p></div>
      <button type="button" class="primary" data-action="retry" data-key="retry">もう一度処理する</button></section>`;
  }

  function nowSection() {
    if (st.noProcess) {
      return `<section class="p-sec" aria-labelledby="h-now"><h2 id="h-now">いまの処理</h2>
        <p class="p-note" role="status"><strong>この起動では裏の処理をしません。</strong>アプリを <code>--no-process</code> で起動したため、撮れた見開きは待ったまま。処理するには、このオプションを付けずに起動し直す。</p></section>`;
    }
    const idx = currentIndex();
    if (idx < 0) {
      const text = st.finish.phase === "wait" ? "いま処理しているものはありません。仕上げの順番を待っている。" : "いま処理しているものはありません。";
      return `<section class="p-sec" aria-labelledby="h-now"><h2 id="h-now">いまの処理</h2><p class="p-note" role="status">${text}</p></section>`;
    }
    const steps = activeSteps();
    const failed = Boolean(st.batch && st.batch.failed);
    const items = steps.map((step, i) => {
      let cls = "todo";
      let text = "まだ";
      let mark = "";
      if (i < idx) { cls = "done"; text = "済み"; mark = "✓"; }
      if (i === idx) {
        cls = failed ? "failed" : "current";
        text = failed ? "止まった" : "いま";
        mark = failed ? "!" : "◐";
      }
      const time = i === idx && !failed ? `<small>${dur(stepSeconds(step))}</small>` : "";
      return `<li class="step ${cls}" ${i === idx && !failed ? 'aria-current="step"' : ""}><span class="step-mark" aria-hidden="true">${mark}</span><b>${esc(step.label)}</b><span>${text}</span>${time}</li>`;
    }).join("");
    const cur = steps[idx];
    const line = failed
      ? `${cur.label}が止まっている。`
      : `${cur.label}${st.batch ? "をしています" : "を作っています"}（${dur(stepSeconds(cur))}）`;
    const target = st.batch
      ? `対象: 撮影 ${esc(shotText(st.batch.shots))}`
      : `対象: 本全体（${esc(D.BOOK.pages)} ページ）`;
    const eta = failed ? "" : `<span class="eta">${etaText()}</span>`;
    return `<section class="p-sec" aria-labelledby="h-now"><h2 id="h-now">いまの処理</h2>
      <ol class="steps" aria-label="工程">${items}</ol>
      <p class="now-line" role="status">${esc(line)}</p>
      <p class="now-meta"><span>${target}</span>${eta}</p></section>`;
  }

  function queueSection() {
    if (st.noProcess) {
      const rest = pending();
      return `<section class="p-sec" aria-labelledby="h-queue"><h2 id="h-queue">待っている撮影</h2>
        <p class="p-note">残り <b>${rest.length}</b> 見開き（${rest.length * 2} ページ）。この起動では処理しない。</p></section>`;
    }
    const tags = list => list.map(n => `<li class="shot-tag${st.stale.has(n) ? " retake" : ""}"><b>${D.pad(n)}</b> ${pageRange(n)}${st.stale.has(n) ? " <em>撮り直し</em>" : ""}</li>`).join("");
    const row = (label, list) => `<div class="queue-row"><h3>${label}</h3>${list.length ? `<ul class="tags">${tags(list)}</ul>` : '<p class="muted">ありません</p>'}</div>`;
    return `<section class="p-sec" aria-labelledby="h-queue"><h2 id="h-queue">待っている撮影</h2>
      ${row("待ち行列", st.queue)}
      ${st.leftover.length ? row("前回の残り（アプリを閉じたとき処理が終わっていなかった分）", st.leftover) : ""}
</section>`;
  }

  function finishSection() {
    const f = st.finish;
    let text;
    if (st.noProcess) text = "この起動では作りません。";
    else if (f.phase === "none") text = "本を閉じると作ります。";
    else if (f.phase === "wait") text = "待ち。";
    else if (f.phase === "pdf") text = "作成中（PDF）。";
    else if (f.phase === "md") text = "作成中（Markdown）。";
    else if (f.phase === "failed") text = `止まりました: ${esc(f.reason)}`;
    else text = `済み ${esc(f.at)}・${esc(f.paper)}`;
    const links = f.phase === "done"
      ? `<span class="links"><a href="#" data-action="open-pdf">PDF を開く</a><a href="#" data-action="open-md">Markdown を開く</a></span>` : "";
    return `<section class="p-sec finish" aria-labelledby="h-finish"><h2 id="h-finish">仕上げ（PDF と Markdown）</h2>
      <p class="finish-line"><span>${text}</span>${links}</p></section>`;
  }

  function summaryBars() {
    const total = D.BOOK.pages;
    const items = D.PAGE_STEPS.map((step, j) => {
      const count = shotList().reduce((sum, n) => sum + (pageStatus(n, j) === "done" ? 2 : 0), 0);
      return `<li><span>${esc(step.label)}</span><b>${count} / ${total}</b>
        <progress max="${total}" value="${count}" aria-label="${esc(step.label)} ${count} / ${total}"></progress></li>`;
    }).join("");
    return `<ul class="bars" aria-label="工程ごとの集計">${items}</ul>`;
  }

  function marks(n) {
    return D.PAGE_STEPS.map((step, j) => {
      const s = pageStatus(n, j);
      return `<span class="mk ${s}" role="img" aria-label="${esc(step.label)}: ${STATUS_TEXT[s]}" title="${esc(step.label)}: ${STATUS_TEXT[s]}">${GLYPH[s]}</span>`;
    }).join("");
  }

  function tableSection() {
    const all = shotList();
    const rows = all.filter(n => (filter === "open" ? isOpen(n) : filter === "failed" ? isFailed(n) : true));
    const chips = Object.entries(FILTERS).map(([key, label]) =>
      `<button type="button" class="chip" data-filter="${key}" data-key="f-${key}" aria-pressed="${filter === key}">${label}</button>`).join("");
    const head = `<span class="marks hdr" aria-hidden="true">${D.PAGE_STEPS.map(x => `<span>${esc(x.short)}</span>`).join("")}</span>`;
    const body = rows.map(n => {
      const est = D.ESTIMATED.has(n);
      const summary = spreadSummary(n);
      const cls = summary.startsWith("止まった") ? " bad" : "";
      return `<tr class="${selected === n ? "sel" : ""}">
        <th scope="row"><button type="button" class="rowbtn" data-shot="${n}" data-key="r-${n}" aria-expanded="${selected === n}" aria-controls="spread-detail">${D.pad(n)}</button></th>
        <td class="pg${est ? " est" : ""}">${est ? `<em>${pageRange(n)}</em> <span class="estimate-label">推定</span>` : pageRange(n)}</td>
        <td><span class="marks">${marks(n)}</span></td><td><span class="marks">${marks(n)}</span></td>
        <td class="sum${cls}">${esc(summary)}</td></tr>`;
    }).join("");
    const table = rows.length
      ? `<div class="tbl" data-scroll><table><caption class="sr">本の順の見開きと、左右のページの工程ごとの状態</caption>
          <thead><tr><th scope="col">撮影</th><th scope="col">ページ</th><th scope="col">左ページ${head}</th><th scope="col">右ページ${head}</th><th scope="col">状態</th></tr></thead><tbody>${body}</tbody></table></div>`
      : `<p class="p-note" role="status">${filter === "failed" ? "止まったものはありません。" : "すべて済んでいます。"}</p>`;
    return `<section class="p-sec" aria-labelledby="h-pages"><div class="sec-head"><h2 id="h-pages">ページごとの進み具合</h2>
      <div class="chips" role="group" aria-label="絞り込み">${chips}</div></div>
      ${summaryBars()}
      <ul class="legend mk-legend" aria-label="印の意味">${Object.keys(STATUS_TEXT).map(k => `<li><span class="mk ${k}" aria-hidden="true">${GLYPH[k]}</span>${STATUS_TEXT[k]}</li>`).join("")}</ul>
      ${table}${detailPanel()}</section>`;
  }

  function detailPanel() {
    if (selected === null) return "";
    const n = selected;
    const rows = D.PAGE_STEPS.map((step, j) => {
      const s = pageStatus(n, j);
      const time = s === "done" ? D.stamp(n, j) : "—";
      return `<tr><th scope="row">${esc(step.label)}</th><td><span class="mk ${s}" aria-hidden="true">${GLYPH[s]}</span> ${STATUS_TEXT[s]}</td><td>${esc(time)}</td></tr>`;
    }).join("");
    const reason = isFailed(n) && st.failed ? `<p class="p-reason"><b>止まった理由</b> ${esc(st.failed.detail)}</p>` : "";
    const retake = st.stale.has(n) ? `<p class="muted">撮り直したので、前の結果は古い。もう一度処理する。</p>` : "";
    return `<div class="detail" id="spread-detail" role="region" aria-label="撮影 ${D.pad(n)} の詳しい状態">
      <div class="detail-head"><strong>撮影 ${D.pad(n)}（${pageRange(n)}）</strong><button type="button" class="plain" data-action="close-detail" data-key="close-detail">閉じる</button></div>
      <table class="dt"><thead><tr><th scope="col">工程（左右とも）</th><th scope="col">状態</th><th scope="col">更新時刻</th></tr></thead><tbody>${rows}</tbody></table>
      ${reason}${retake}</div>`;
  }

  function historySection() {
    const entries = st.history.slice(0, 10);
    const all = [...PROC.map(s => ({ ...s, cls: s.key })), ...D.FINISH_STEPS.map(s => ({ ...s, cls: s.key }))];
    const legend = all.map(s => `<li><i class="seg seg-${s.key}" aria-hidden="true"></i>${esc(s.label)}</li>`).join("");
    const rows = entries.map((e, i) => {
      const labels = e.kind === "final" ? D.FINISH_STEPS : PROC;
      const total = e.steps.reduce((a, b) => a + b, 0);
      const kind = e.kind === "final" ? "仕上げ" : `見開き ${e.count} 件`;
      const failed = e.result === "failed";
      const result = failed ? `止まった（${esc(PROC[e.failStep].label)}）` : "済み";
      const bar = e.steps.map((sec, k) => `<span class="seg seg-${labels[k].key}" style="flex:${sec} 0 0" title="${esc(labels[k].label)} ${dur(sec)}"></span>`).join("");
      const cost = e.cost ? `$${e.cost.toFixed(3)}` : "—";
      const label = `${D.fmtTime(e)}、${kind}、${failed ? "止まった" : "済み"}`;
      const main = `<span class="h-time">${esc(D.fmtTime(e))}</span><span>${kind}</span><span class="res ${failed ? "bad" : "ok"}">${failed ? "! " : "✓ "}${result}</span><span class="h-dur">${dur(total)}</span><span class="h-cost">${cost}</span><span class="stack" role="img" aria-label="工程ごとの所要時間: ${e.steps.map((sec, k) => `${esc(labels[k].label)} ${dur(sec)}`).join("、")}">${bar}</span>`;
      if (!failed) return `<li class="h-row">${main}</li>`;
      const open = openHist.has(i);
      return `<li class="h-row failed-row"><button type="button" class="h-btn" data-hist="${i}" data-key="h-${i}" aria-expanded="${open}" aria-label="${esc(label)}。理由を${open ? "閉じる" : "開く"}">${main}</button>
        ${open ? `<p class="p-reason">${esc(e.reason)}</p>` : ""}</li>`;
    }).join("");
    return `<section class="p-sec" aria-labelledby="h-hist"><h2 id="h-hist">これまでの実行</h2>
      <ul class="legend hist-legend" aria-label="工程の色">${legend}</ul>
      <ol class="hist">${rows}</ol>
      <p class="muted small">記録は <code>logs/process.jsonl</code>。新しい順に最大 10 件。費用は Haiku を呼んだ分。</p></section>`;
  }

  function picker() {
    const items = Object.entries(D.SCENES).map(([key, label]) =>
      `<a href="#state=${key}" ${st.scene === key ? 'aria-current="page"' : ""}>${label}</a>`).join("");
    return `<details class="scene-picker"><summary>モック · 場面</summary><nav aria-label="モックの場面">${items}</nav></details>`;
  }

  function viewHtml() {
    const tag = overall();
    return `<main class="frame">
      <header class="heading p-heading">
        <div class="p-title"><button type="button" class="plain" data-action="back" data-key="back">← 本の詳細</button>
          <h1>${esc(D.BOOK.title)} <span>処理の進み具合</span></h1></div>
        <span class="tag ${tag.cls}" role="status">${tag.label}</span>
      </header>
      ${banner()}${nowSection()}${queueSection()}${finishSection()}${tableSection()}${historySection()}
    </main>`;
  }

  let view;
  let pickerBox;
  function render() {
    const active = document.activeElement;
    const key = active && active.dataset ? active.dataset.key : null;
    const scroller = view.querySelector("[data-scroll]");
    const top = scroller ? scroller.scrollTop : 0;
    const winTop = window.scrollY;
    view.innerHTML = viewHtml();
    const next = view.querySelector("[data-scroll]");
    if (next) next.scrollTop = top;
    window.scrollTo(0, winTop);
    if (key) {
      const el = view.querySelector(`[data-key="${CSS.escape(key)}"]`);
      if (el) el.focus({ preventScroll: true });
    }
  }

  // ---------- 動き ----------
  function startBatch() {
    const next = pending().slice(0, D.BATCH_SIZE);
    if (!next.length) { st.batch = null; return; }
    st.leftover = st.leftover.filter(n => !next.includes(n));
    st.queue = st.queue.filter(n => !next.includes(n));
    st.batch = { shots: next, stage: 0, failed: false };
  }

  function tick() {
    if (st.noProcess || st.failed) return;
    if (st.batch) {
      st.batch.stage++;
      if (st.batch.stage >= PROC.length) {
        const shots = st.batch.shots;
        shots.forEach(n => { st.done.add(n); st.stale.delete(n); });
        st.clock += 4;
        st.history.unshift({ day: 8, h: 20, m: st.clock, kind: "batch", count: shots.length, result: "done",
          steps: PROC.map(s => s.sec), cost: Number((0.008 * shots.length).toFixed(3)) });
        st.history.length = Math.min(st.history.length, 10);
        startBatch();
      }
    } else if (st.finish.phase === "wait") st.finish.phase = "pdf";
    else if (st.finish.phase === "pdf") st.finish.phase = "md";
    else if (st.finish.phase === "md") {
      st.finish = { phase: "done", at: "12 月 8 日 20:14", paper: "A4", reason: "" };
      st.history.unshift({ day: 8, h: 20, m: 14, kind: "final", count: 0, result: "done", steps: D.FINISH_STEPS.map(s => s.sec), cost: 0 });
      st.history.length = Math.min(st.history.length, 10);
    } else return;
    render();
  }

  function schedule() {
    clearInterval(ticker);
    const live = !st.noProcess && !st.failed && (st.batch || ["wait", "pdf", "md"].includes(st.finish.phase));
    if (live) ticker = setInterval(tick, 2000);
  }

  // ---------- 知らせ ----------
  function showToast(message) {
    clearTimeout(toastTimer);
    toastArea.innerHTML = `<div class="toast" role="status"><span>${esc(message)}</span></div>`;
    toastTimer = setTimeout(() => { toastArea.innerHTML = ""; }, 4000);
  }

  // ---------- 場面 ----------
  function open() {
    const name = new URLSearchParams(location.hash.slice(1)).get("state");
    const scene = Object.hasOwn(D.SCENES, name) ? name : "running";
    st = D.makeState(scene);
    filter = "open";
    selected = null;
    openHist.clear();
    pickerBox.innerHTML = picker();
    render();
    schedule();
  }

  app.addEventListener("click", event => {
    const target = event.target.closest("[data-action],[data-filter],[data-shot],[data-hist]");
    if (!target) return;
    const { action, filter: f, shot, hist } = target.dataset;
    if (action) {
      event.preventDefault();
      if (action === "back") showToast("モックでは本の詳細に戻りません");
      else if (action === "retry") showToast("モックでは処理しません");
      else if (action === "open-pdf") showToast("モックでは PDF を開きません");
      else if (action === "open-md") showToast("モックでは Markdown を開きません");
      else if (action === "close-detail") { selected = null; render(); }
    } else if (f) { filter = f; render(); }
    else if (shot) { const n = Number(shot); selected = selected === n ? null : n; render(); }
    else if (hist !== undefined) { const i = Number(hist); if (openHist.has(i)) openHist.delete(i); else openHist.add(i); render(); }
  });

  app.innerHTML = '<div id="view"></div><div id="picker"></div>';
  view = app.querySelector("#view");
  pickerBox = app.querySelector("#picker");
  window.addEventListener("hashchange", open);
  open();
})();
