// 処理の進み具合のモック用ダミーデータ。書名・本文はすべて架空。
(() => {
  "use strict";

  const BOOK = { title: "やさしい行列計算", author: "架空 太郎", pages: 96, shots: 48 };

  // process.py の工程の順。page は「ページごとの進み具合」の何番目の印か（台帳は本全体なので印がない）。
  const PROCESS_STEPS = [
    { key: "fix", label: "補正", short: "補正", avg: 40, sec: 28, page: 0 },
    { key: "ocr", label: "OCR", short: "OCR", avg: 80, sec: 45, page: 1 },
    { key: "recon", label: "再現", short: "再現", avg: 90, sec: 72, page: 2 },
    { key: "style", label: "見た目の補正", short: "見た目", avg: 30, sec: 21, page: 3 },
    { key: "ledger", label: "台帳", short: "台帳", avg: 10, sec: 6, page: null },
    { key: "review", label: "確認一覧", short: "確認", avg: 15, sec: 9, page: 4 }
  ];
  const FINISH_STEPS = [
    { key: "pdf", label: "PDF", avg: 25, sec: 14 },
    { key: "markdown", label: "Markdown", avg: 12, sec: 7 }
  ];
  const PAGE_STEPS = PROCESS_STEPS.filter(step => step.page !== null);
  const BATCH_SIZE = 4;

  // 撮影 n は p.(2n-1)〜2n。番号が推定のものと、撮り直したもの。
  const ESTIMATED = new Set([5, 29, 30, 47]);
  const RETAKEN = 12;
  const range = (from, to) => Array.from({ length: to - from + 1 }, (_, i) => from + i);

  const pad = n => String(n).padStart(4, "0");
  const pages = n => [2 * n - 1, 2 * n];

  // 更新時刻（ダミー）。撮影 1〜24 は 12 月 7 日、25〜 は 12 月 8 日。
  function stamp(n, j) {
    const day = n <= 24 ? 7 : 8;
    const minutes = 9 * 60 + (n % 24) * 17 + j * 3;
    const hh = String(Math.floor(minutes / 60)).padStart(2, "0");
    const mm = String(minutes % 60).padStart(2, "0");
    return `12 月 ${day} 日 ${hh}:${mm}`;
  }

  function fmtTime(entry) {
    return `12 月 ${entry.day} 日 ${String(entry.h).padStart(2, "0")}:${String(entry.m).padStart(2, "0")}`;
  }

  // logs/process.jsonl に当たる記録（新しい順）。steps は工程ごとの所要秒。
  const HISTORY = [
    { day: 8, h: 19, m: 41, kind: "batch", count: 4, result: "done", steps: [31, 49, 77, 22, 6, 10], cost: 0.031 },
    { day: 8, h: 19, m: 33, kind: "batch", count: 4, result: "done", steps: [29, 52, 81, 25, 7, 9], cost: 0.034 },
    { day: 8, h: 19, m: 24, kind: "batch", count: 3, result: "done", steps: [22, 38, 59, 17, 5, 8], cost: 0.024 },
    { day: 8, h: 19, m: 12, kind: "batch", count: 4, result: "done", steps: [30, 47, 74, 23, 6, 9], cost: 0.032 },
    { day: 8, h: 19, m: 3, kind: "batch", count: 4, result: "done", steps: [33, 51, 79, 24, 6, 10], cost: 0.033 },
    { day: 7, h: 22, m: 18, kind: "batch", count: 2, result: "done", steps: [15, 24, 38, 11, 4, 6], cost: 0.016 },
    { day: 7, h: 22, m: 5, kind: "batch", count: 4, result: "failed", failStep: 2, steps: [30, 46, 12], cost: 0.002, reason: "再現で止まった: Haiku の応答が空でした。次の実行で同じ撮影をやり直して済んだ。" },
    { day: 7, h: 21, m: 48, kind: "batch", count: 4, result: "done", steps: [32, 50, 80, 26, 6, 11], cost: 0.033 },
    { day: 7, h: 20, m: 30, kind: "final", count: 0, result: "done", steps: [13, 6], cost: 0 },
    { day: 7, h: 20, m: 11, kind: "batch", count: 4, result: "done", steps: [31, 48, 78, 24, 6, 9], cost: 0.032 }
  ];

  const FAILED_ENTRY = {
    day: 8, h: 20, m: 6, kind: "batch", count: 4, result: "failed", failStep: 2, steps: [29, 44, 8], cost: 0.001,
    reason: "再現で止まった: Haiku を呼べませんでした（接続がタイムアウトした）。撮影 0043 の右ページで失敗。"
  };

  const SCENES = {
    running: "処理中",
    idle: "すべて済み",
    waiting: "待ち（前回の残りあり）",
    failed: "再現で止まった",
    finalizing: "PDF を作成中",
    "no-process": "--no-process で起動"
  };

  function makeState(name) {
    const st = {
      scene: name, noProcess: false, done: new Set(range(1, 48)), stale: new Set(),
      batch: null, queue: [], leftover: [], failed: null,
      finish: { phase: "none", at: "", paper: "A4", reason: "" },
      history: HISTORY.map(item => ({ ...item })), clock: 14
    };
    const undone = list => list.forEach(n => st.done.delete(n));
    if (name === "running") {
      undone([RETAKEN, ...range(41, 48)]);
      st.stale.add(RETAKEN);
      st.batch = { shots: range(41, 44), stage: 2, failed: false };
      st.queue = [RETAKEN, ...range(45, 48)];
    } else if (name === "waiting") {
      undone([RETAKEN, ...range(45, 48)]);
      st.stale.add(RETAKEN);
      st.leftover = [45, 46];
      st.queue = [RETAKEN, 47, 48];
    } else if (name === "failed") {
      undone(range(41, 48));
      st.batch = { shots: range(41, 44), stage: 2, failed: true };
      st.queue = range(45, 48);
      st.failed = {
        step: 2, shot: 43,
        reason: "再現で止まりました: Haiku を呼べませんでした",
        hint: "ネットワークと API キー（.env）を確かめてから、もう一度処理する。済んだ工程はやり直さない。",
        detail: "再現: Haiku を呼べませんでした（接続がタイムアウトした）。撮影 0043 の右ページで失敗。"
      };
      st.history.unshift({ ...FAILED_ENTRY });
      st.history.length = 10;
    } else if (name === "finalizing") {
      st.finish = { phase: "wait", at: "", paper: "A4", reason: "" };
    } else if (name === "idle") {
      st.finish = { phase: "done", at: "12 月 8 日 20:14", paper: "A4", reason: "" };
    } else if (name === "no-process") {
      st.noProcess = true;
      undone([RETAKEN, ...range(33, 48)]);
      st.stale.add(RETAKEN);
      st.queue = [RETAKEN, ...range(33, 48)];
    }
    return st;
  }

  window.progressData = {
    BOOK, PROCESS_STEPS, FINISH_STEPS, PAGE_STEPS, BATCH_SIZE, ESTIMATED, RETAKEN, SCENES,
    pad, pages, stamp, fmtTime, makeState
  };
})();
