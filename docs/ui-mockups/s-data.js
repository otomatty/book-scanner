(() => {
  "use strict";

  // 本はすべて架空。表紙と裏表紙は SVG で描く。
  const FORMATS = { shinsho: 0.8, a5: 1, kiku: 0.94, b5: 1.14 };

  const catalog = [
    {
      id: "sample-a", title: "サンプルの技術書 A", author: "山科 ひろ", publisher: "橙文社", body: "978499990101",
      total: 240, format: "b5", bookmark: 134, read: 111, lastRead: "2026-12-06", unreadPages: 127, gaps: 2, review: 5, pending: 6,
      registeredAt: "2026-11-20", shotAt: "2026-11-20", shots: 128, pdf: true, md: true, disk: "1.2 GB",
      cover: { bg: "#27465a", ink: "#f4efe3", accent: "#d6a24c", pattern: "circles", lines: ["サンプルの", "技術書 A"], publisher: "橙文社" },
      blurb: ["準備から運用までを", "章ごとにたどる", "架空の技術書です。"]
    },
    {
      id: "garden", title: "静かな庭の設計", author: "三枝 みどり", publisher: "青樹舎", body: "978499990202",
      total: 192, format: "a5", bookmark: 192, read: 192, lastRead: "2026-11-28", unreadPages: 0, gaps: 0, review: 0, pending: 0,
      registeredAt: "2026-11-02", shotAt: "2026-11-02", shots: 98, pdf: true, md: true, disk: "0.9 GB",
      cover: { bg: "#e9e1cf", ink: "#2f3a2f", accent: "#6f8f6a", pattern: "stripes", lines: ["静かな庭", "の設計"], publisher: "青樹舎" },
      blurb: ["石と水と苔で", "小さな庭をつくる。", "手順を図で示します。"]
    },
    {
      id: "harbor", title: "港町の数学史", author: "岡部 遼", publisher: "潮見書房", body: "978499990303",
      total: 320, format: "kiku", bookmark: 12, read: 12, lastRead: "2026-12-05", unreadPages: 308, gaps: 0, review: 0, pending: 0,
      registeredAt: "2026-12-04", shotAt: "2026-12-04", shots: 8, pdf: false, md: false, disk: "0.2 GB",
      cover: { bg: "#8f3f35", ink: "#fbf1e4", accent: "#e8c58a", pattern: "waves", lines: ["港町の", "数学史"], publisher: "潮見書房" },
      blurb: ["船乗りの計算から", "生まれた数の考え方を", "年代順に紹介します。"]
    },
    {
      id: "stars", title: "星図の読み方", author: "久米 なぎさ", publisher: "夜明け堂", body: "978499990404",
      total: 144, format: "shinsho", bookmark: 0, read: 0, lastRead: null, unreadPages: 144, gaps: 0, review: 0, pending: 0,
      registeredAt: "2026-12-06", shotAt: "2026-12-06", shots: 0, pdf: false, md: false, disk: "12 MB",
      cover: { bg: "#1f2740", ink: "#eef0f8", accent: "#c9d3f0", pattern: "dots", lines: ["星図の", "読み方"], publisher: "夜明け堂" },
      blurb: ["夜空を地図として読む。", "はじめての星図の", "手引きです。"]
    },
    {
      id: "maps", title: "古い地図の修復", author: "鵜飼 昭", publisher: "白砂社", body: "978499990505",
      total: 260, format: "b5", bookmark: 201, read: 190, lastRead: "2026-12-02", unreadPages: 58, gaps: 4, review: 9, pending: 0,
      registeredAt: "2026-11-11", shotAt: "2026-11-11", shots: 105, pdf: true, md: true, disk: "1.5 GB",
      cover: { bg: "#d8c9a5", ink: "#3a2f1e", accent: "#8a5a2b", pattern: "grid", lines: ["古い地図", "の修復"], publisher: "白砂社" },
      blurb: ["紙の傷みを見きわめ、", "ていねいに直す。", "実例を写真で解説します。"]
    },
    {
      id: "bridge", title: "川と橋の歩き方", author: "河合 凪", publisher: "石畳出版", body: "978499990606",
      total: 208, format: "a5", bookmark: 86, read: 86, lastRead: "2026-12-07", unreadPages: 122, gaps: 0, review: 1, pending: 14,
      registeredAt: "2026-12-01", shotAt: "2026-12-01", shots: 44, pdf: false, md: false, disk: "0.6 GB",
      cover: { bg: "#3f6b66", ink: "#f2f6f1", accent: "#f0d9a0", pattern: "arch", lines: ["川と橋", "の歩き方"], publisher: "石畳出版" },
      blurb: ["街の川に架かる橋を", "歩いてめぐる。", "散歩の地図つきです。"]
    },
    {
      id: "words", title: "言葉の小さな辞典", author: "柏木 しずく", publisher: "橙文社", body: "978499990707",
      total: 176, format: "shinsho", bookmark: 176, read: 176, lastRead: "2026-11-15", unreadPages: 0, gaps: 0, review: 0, pending: 0,
      registeredAt: "2026-10-28", shotAt: "2026-10-28", shots: 90, pdf: true, md: true, disk: "0.8 GB",
      cover: { bg: "#f1ece0", ink: "#4a2a2a", accent: "#b5483c", pattern: "bands", lines: ["言葉の", "小さな", "辞典"], publisher: "橙文社" },
      blurb: ["日々の言葉を", "ひとつずつ拾う。", "短い読み物の辞典です。"]
    }
  ];

  const drafts = {
    found: {
      id: "book-20261207", title: "雨の日の植物図鑑", author: "三枝 みどり", publisher: "青樹舎", body: "978499990808",
      total: 208, format: "a5",
      cover: { bg: "#5d7f58", ink: "#f6f3e6", accent: "#e6d7a3", pattern: "stripes", lines: ["雨の日の", "植物図鑑"], publisher: "青樹舎" },
      blurb: ["雨の日にだけ", "見つかる草花を", "写真と文で集めました。"]
    },
    nobarcode: {
      id: "book-20261207", title: "灯台守の手紙", author: "森下 澄", publisher: "", body: null,
      total: null, format: "kiku", weak: ["title", "author"],
      cover: { bg: "#34495e", ink: "#f4f1e8", accent: "#e3c27a", pattern: "waves", lines: ["灯台守", "の手紙"], publisher: "" },
      blurb: ["", "", ""]
    }
  };

  function makeBook(source) {
    return {
      bookmark: 0, read: 0, lastRead: null, unreadPages: source.total || 0, gaps: 0, review: 0, pending: 0,
      registeredAt: "2026-12-07", shotAt: "2026-12-07", shots: 2, pdf: false, md: false, disk: "8 MB",
      ...structuredClone(source)
    };
  }

  const makeBooks = () => catalog.map(makeBook);
  const makeDraft = kind => makeBook(drafts[kind]);

  function checkDigit(body) {
    const sum = [...body].reduce((total, digit, index) => total + Number(digit) * (index % 2 ? 3 : 1), 0);
    return (10 - sum % 10) % 10;
  }
  function isbn(book) {
    if (!book.body) return "";
    const b = book.body;
    return `${b.slice(0, 3)}-${b[3]}-${b.slice(4, 8)}-${b.slice(8, 12)}-${checkDigit(b)}`;
  }

  // EAN-13 の縦線。
  const L = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"];
  const parity = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"];
  const flip = bits => [...bits].map(bit => bit === "1" ? "0" : "1").join("");
  function eanBits(digits) {
    const d = [...digits].map(Number);
    let bits = "101";
    for (let i = 1; i <= 6; i++) {
      const code = L[d[i]];
      bits += parity[d[0]][i - 1] === "L" ? code : [...flip(code)].reverse().join("");
    }
    bits += "01010";
    for (let i = 7; i <= 12; i++) bits += flip(L[d[i]]);
    return bits + "101";
  }
  function barcode(book) {
    const digits = book.body + checkDigit(book.body);
    const bits = eanBits(digits);
    let bars = "";
    for (let i = 0; i < bits.length; i++) {
      if (bits[i] === "1") bars += `<rect x="${5 + i}" y="4" width="1" height="${i < 3 || i > 91 || (i > 44 && i < 50) ? 48 : 44}"/>`;
    }
    return `<svg viewBox="0 0 105 62" aria-hidden="true" focusable="false"><rect width="105" height="62" fill="#fff"/><g fill="#111">${bars}</g>
      <text x="52.5" y="59" font-size="7" text-anchor="middle" fill="#111" font-family="monospace">${digits[0]} ${digits.slice(1, 7)} ${digits.slice(7)}</text></svg>`;
  }

  function pattern(c) {
    const a = c.accent, i = c.ink;
    switch (c.pattern) {
      case "circles":
        return `<g fill="none" stroke="${a}" stroke-width="1.2"><circle cx="50" cy="30" r="22"/><circle cx="50" cy="30" r="15"/><circle cx="50" cy="30" r="8" fill="${a}"/></g>`;
      case "stripes":
        return `<g stroke="${a}" stroke-width="2.2" opacity=".75">${Array.from({ length: 12 }, (_, n) => `<path d="M${n * 10 - 20} 0l45 45"/>`).join("")}</g>`;
      case "waves":
        return `<g fill="none" stroke="${a}" stroke-width="1.3">${[0, 7, 14, 21].map(y => `<path d="M0 ${14 + y}q12.5 -9 25 0t25 0t25 0t25 0"/>`).join("")}</g>`;
      case "dots":
        return `<g fill="${a}">${Array.from({ length: 40 }, (_, n) => `<circle cx="${10 + (n % 8) * 11.4}" cy="${8 + Math.floor(n / 8) * 9}" r="${(n * 7) % 5 === 0 ? 1.8 : 0.9}"/>`).join("")}</g>`;
      case "grid":
        return `<g stroke="${a}" stroke-width=".7" opacity=".8">${Array.from({ length: 9 }, (_, n) => `<path d="M${n * 12.5} 0v44M0 ${n * 5.5}h100"/>`).join("")}</g><circle cx="62" cy="22" r="6" fill="none" stroke="${a}" stroke-width="1.4"/>`;
      case "arch":
        return `<g fill="none" stroke="${a}" stroke-width="1.6"><path d="M8 44v-14a14 14 0 0 1 28 0v14M36 44v-14a14 14 0 0 1 28 0v14M64 44v-14a14 14 0 0 1 28 0v14"/><path d="M0 44h100"/></g>`;
      case "bands":
      default:
        return `<rect y="0" width="100" height="12" fill="${a}"/><rect y="16" width="100" height="1.4" fill="${i}"/><rect y="20" width="100" height=".7" fill="${i}"/>`;
    }
  }

  function cover(book) {
    const c = book.cover;
    const title = c.lines.map((line, n) => `<text class="cv-title" x="50" y="${66 + n * 13}" font-size="${line.length > 5 ? 9.4 : 11}" text-anchor="middle" fill="${c.ink}">${line}</text>`).join("");
    const logo = c.publisher
      ? `<circle cx="39" cy="131" r="2.6" fill="none" stroke="${c.ink}" stroke-width=".7"/><path d="M37.6 131.4l1.4-2.4 1.4 2.4z" fill="${c.ink}"/><text x="44" y="132.4" font-size="3.6" fill="${c.ink}">${c.publisher}</text>`
      : "";
    return `<svg viewBox="0 0 100 141.4" preserveAspectRatio="xMidYMid slice" aria-hidden="true" focusable="false">
      <rect width="100" height="141.4" fill="${c.bg}"/>${pattern(c)}${title}
      <rect x="40" y="${70 + c.lines.length * 13}" width="20" height=".8" fill="${c.accent}"/>
      <text x="50" y="119" font-size="4.6" text-anchor="middle" fill="${c.ink}">${book.author}</text>${logo}</svg>`;
  }

  function back(book) {
    const c = book.cover;
    const blurb = book.blurb.map((line, n) => `<text class="cv-title" x="12" y="${28 + n * 7}" font-size="4.4" fill="${c.ink}">${line}</text>`).join("");
    const code = book.body
      ? `<rect x="54" y="106" width="40" height="26" fill="#fff"/><g transform="translate(55 107) scale(.37)">${barcode(book).replace(/<svg[^>]*>|<\/svg>/g, "")}</g>`
      : `<rect x="54" y="106" width="40" height="26" fill="none" stroke="${c.ink}" stroke-width=".4" stroke-dasharray="1.5 1.5" opacity=".6"/>`;
    return `<svg viewBox="0 0 100 141.4" preserveAspectRatio="xMidYMid slice" aria-hidden="true" focusable="false">
      <rect width="100" height="141.4" fill="${c.bg}"/>
      <rect x="6" y="14" width="88" height="40" fill="${c.accent}" opacity=".28"/>
      <rect x="6" y="14" width="1.6" height="40" fill="${c.accent}"/>${blurb}
      <rect x="12" y="62" width="60" height=".6" fill="${c.ink}" opacity=".5"/><rect x="12" y="67" width="46" height=".6" fill="${c.ink}" opacity=".5"/><rect x="12" y="72" width="54" height=".6" fill="${c.ink}" opacity=".5"/>
      <text x="8" y="123" font-size="3.4" fill="${c.ink}">${book.body ? `ISBN${isbn(book).replace(/-/g, "-")}` : "ISBN"}</text>
      <text x="8" y="130" font-size="3.4" fill="${c.ink}">定価（本体 3,200 円＋税）</text>${code}</svg>`;
  }

  const fmtDate = iso => {
    if (!iso) return "—";
    const [y, m, d] = iso.split("-").map(Number);
    return `${y} 年 ${m} 月 ${d} 日`;
  };

  window.shelfData = { FORMATS, makeBooks, makeDraft, isbn, cover, back, barcode, fmtDate };
})();
