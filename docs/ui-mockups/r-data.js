(() => {
  "use strict";

  const chapters = [
    "準備", "構成", "設定", "入力", "変換", "検証", "運用", "付録"
  ];

  const books = [
    {
      id: "A", title: "サンプルの技術書 A", total: 240, bookmark: 134,
      date: "12/06", chapters,
      history: [
        { date: "12/06", first: 111, last: 134, minutes: 45 },
        { date: "12/04", first: 59, last: 89 },
        { date: "12/03", first: 1, last: 58 }
      ],
      gaps: [122, 123], skipped: [[90, 110]],
      processing: { 126: "再現", 127: "再現", 129: "OCR", 130: "OCR", 133: "補正", 134: "補正" },
      issues: {
        54: ["再現できず画像のページ"],
        87: ["コードの食い違い"],
        114: ["表の食い違い"],
        125: ["数式（Haiku の書き起こし）", "信頼度の低い行 2"],
        132: ["ページ番号の飛び"]
      }
    },
    {
      id: "B", title: "サンプルの技術書 B", total: 180, bookmark: 74, date: "12/04",
      history: [{ date: "12/04", first: 49, last: 74 }], readThrough: 74
    },
    {
      id: "C", title: "サンプルの技術書 C", total: 150, bookmark: 32, date: "12/01",
      history: [{ date: "12/01", first: 1, last: 32 }], readThrough: 32
    }
  ];

  // The drawings use only abstract marks. The reproduction varies within the flagged area.
  function pageArt(page, reproduced, numberless) {
    const lines = Array.from({ length: 24 }, (_, index) => {
      const y = 44 + index * 6;
      const width = (index % 6 === 5 ? 42 : 110) - ((page + index * 17) % 19);
      if (index >= 8 && index <= 13) return "";
      return `<rect x="19" y="${y}" width="${width}" height="1.2" rx=".6"/>`;
    });
    return `<rect width="148" height="210" fill="${reproduced ? "#fdfbf6" : "#f2ecdf"}"/>
      <g fill="#72736b">
        <rect x="19" y="15" width="30" height="1.5"/>
        <rect x="19" y="29" width="66" height="4" rx="1"/>
        ${lines.join("")}
        <rect x="24" y="93" width="100" height="29" fill="none" stroke="#838377" stroke-width=".7"/>
        <path d="M30 116h18l13-${reproduced ? 6 : 14} 15 7 13-8 25 6" fill="none" stroke="#717e74" stroke-width="1.4"/>
        ${numberless ? "" : `<text x="128" y="197" font-size="7" text-anchor="end">${page}</text>`}
      </g>`;
  }

  function svg(viewBox, content) {
    return "data:image/svg+xml;charset=utf-8," +
      encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="${viewBox}">${content}</svg>`);
  }

  function pageImage(page, reproduced, numberless) {
    return svg("0 0 148 210", pageArt(page, reproduced, numberless));
  }

  function spreadImage(first, last) {
    return svg("0 0 344 244", `<rect width="344" height="244" fill="#292e2c"/>
      <g transform="translate(23 17)">${pageArt(first)}</g>
      <g transform="translate(173 17)">${pageArt(last)}</g>
      <path d="M172 17v210" stroke="#716d61" stroke-width="2"/>`);
  }

  window.readingMock = { books, pageImage, spreadImage };
})();
