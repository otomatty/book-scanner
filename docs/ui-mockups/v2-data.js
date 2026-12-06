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

  function dummySpread({ seed = 12, empty = false, hands = false } = {}) {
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
        ${hands ? `<ellipse cx="116" cy="389" rx="14" ry="32" transform="rotate(-23 116 389)" fill="url(#finger)"/>
        <ellipse cx="522" cy="390" rx="15" ry="31" transform="rotate(25 522 390)" fill="url(#finger)"/>` : ""}`}`);
  }

  const designs = {
    tabs: { number: 1, name: "タブで切り替える" },
    side: { number: 2, name: "台帳を右に常設" },
    ribbon: { number: 3, name: "本の帯で全体を見せる" }
  };

  const cameraStates = {
    empty: ["本なし", "#bac5db"],
    dark: ["暗い", "#d3aeff", "照明が暗い"],
    turn: ["めくり中", "#ffba78"],
    hands: ["手が写っている", "#ff9a9a", "手が写っています"],
    still: ["静止待ち", "#f6dd8c"],
    captured: ["撮影済み", "#97f0bb"],
    same: ["同じページ", "#96d5ff"]
  };

  const edgeWarning = "本が画面の端にかかっています";
  const blurWarning = "直前のページがぼけています。撮り直してください";
  const stages = ["待ち", "補正", "OCR", "再現", "済", "失敗"];

  const issues = {
    7: [["再現できず画像のページ", "画像で収録"]],
    12: [["コードの食い違い", "サンプルの記号"]],
    17: [["表の食い違い", "サンプルの列見出し"], ["信頼度の低い行 2", "ダミーの本文"]],
    23: [["数式（Haiku の書き起こし）", "サンプルの式"]],
    31: [["信頼度の低い行 3", "ダミーの本文"]],
    39: [["ページ番号の飛び", "前の見開きとの間に抜け"]],
    62: [["ぼけ", "ページの下部"]],
    73: [["ぼけ", "ページの下部"]]
  };

  const gapSpecs = [
    { first: 36, last: 37, before: 17, after: 18, threshold: 39 },
    { first: 88, last: 89, before: 45, after: 46, threshold: 46 }
  ];

  function numberedPair(first) {
    return [first, first + 1].filter(page => page <= 240);
  }

  function capturePages(id) {
    if (id === 1) return [null, 1];
    if (id <= 16) return numberedPair(id * 2 - 2);
    if (id === 17) return [34, 35];
    if (id <= 23) return numberedPair(id * 2 + 2);
    if (id === 24) return [null, null];
    if (id <= 26) return [50, 51];
    if (id === 27) return [32, 33];
    return numberedPair(id * 2 - 4 + (id >= 46 ? 2 : 0));
  }

  function makeShot(id, pages = capturePages(id), stage = 0) {
    return {
      id,
      duplicate: id === 26,
      pages: pages.map((number, side) => ({
        number, side,
        estimated: id === 1 || number === 17,
        stage: number === 7 ? 5 : stage
      }))
    };
  }

  function initialShots(count) {
    return Array.from({ length: count }, (_, offset) => {
      const id = offset + 1;
      return makeShot(id, capturePages(id), Math.min(4, Math.max(0, count - id - 1)));
    });
  }

  const spreadCache = new Map();
  function spreadArtwork(seed, state = "") {
    const key = seed + state;
    if (!spreadCache.has(key)) {
      spreadCache.set(key, dummySpread({ seed, empty: state === "empty", hands: state === "hands" || state === "turn" }));
    }
    return spreadCache.get(key);
  }

  const shotNumber = id => String(id).padStart(4, "0");
  const pageRange = (first, last) => first === last ? `p.${first}` : `p.${first}–${last}`;

  window.bookMock = {
    designs, cameraStates, edgeWarning, blurWarning, stages, issues, gapSpecs,
    makeShot, initialShots, spreadArtwork, dummyPage, shotNumber, pageRange
  };
})();
