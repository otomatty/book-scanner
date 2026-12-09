(() => {
  "use strict";

  const book = {
    title: "やさしい行列計算",
    author: "森川 遼",
    publisher: "小径図書工房",
    isbn: "978-0-00-000000-2",
    total: 96,
    registered: "2026 年 11 月 24 日",
    shot: "2026 年 11 月 24 日",
    uncertain: ["出版社"],
  };

  const chapters = [
    { start: 1, title: "行列の見方", topics: ["数を四角く並べる", "行と列を取り出す", "成分に名前を付ける"],
      text: ["一日の売上を店ごとに並べてみる。行を店、列を曜日にそろえると、数字の位置にも意味が生まれる。", "左から二列目には、どの店についても火曜日の数が入る。決まった列だけを抜き出せば、店どうしを比べられる。"], formula: "A = [ 2  1 ; 0  3 ]" },
    { start: 17, title: "行列のかけ算", topics: ["行と列を組み合わせる", "積の順番を変える", "単位行列をかける"],
      text: ["左の行列から一行、右の行列から一列を取る。同じ位置の数をかけて足すと、積の成分が一つ決まる。", "小さな表を二つ書き、積の左上だけを先に求めよう。どの行と列を使ったかを線で結ぶと、残りも同じ手順で埋められる。"], formula: "(A B)₁₁ = a₁₁ b₁₁ + a₁₂ b₂₁" },
    { start: 33, title: "連立方程式を解く", topics: ["式を一枚の表にまとめる", "引き算で成分を消す", "解を式に戻す"],
      text: ["二本の式を上下に並べ、同じ文字の係数を縦にそろえる。右辺も表の最後の列に置く。", "上の式を何倍かして下の式から引くと、消える成分を選べる。残った一文字の値を、上の式に戻して確かめる。"], formula: "A x = b" },
    { start: 57, title: "図形を動かす", topics: ["格子の上に点を置く", "基準の矢印を動かす", "変換を重ねる"],
      text: ["座標の二つの数を縦に並べ、左から行列をかける。得られた二つの数が、点を移した先の座標になる。", "横と縦の基準の矢印がどこへ移るかを先に描く。格子も同じ向きに動くので、点の移り先を図から見積もれる。"], formula: "T [ x ; y ] = [ x + y ; y ]" },
    { start: 77, title: "小さな計算を試す", topics: ["手計算と答えを比べる", "誤差が残る場所を見る", "入力を変えて試す"],
      text: ["同じ計算を手とプログラムで試す。まず整数の小さな例を使えば、答えが食い違った場所を追いやすい。", "入力のうち一つだけを変えて、結果を表に書く。どの成分に変化が伝わるかを、かけ算の式と見比べよう。"], formula: "r = b − A x" },
  ];

  const scenes = {
    reading: "読みかけ", info: "本の情報", original: "元ページ", done: "読み終えた本", empty: "撮影のない本",
  };
  const states = {
    read: { label: "読んだ", mark: "✓" },
    unread: { label: "未読", mark: "−" },
    gap: { label: "抜けの疑い", mark: "!" },
    review: { label: "確認が必要", mark: "?" },
    processing: { label: "処理中", mark: "◐" },
    bookmark: { label: "栞", mark: "▾" },
  };
  const bands = [
    { from: 41, to: 56, state: "unread", text: "p.41〜56 は未読（16 ページ）— 読むと撮れます" },
    { from: 63, to: 64, state: "gap", text: "p.63〜64 が抜けているようです（2 枚めくった可能性）" },
    { from: 89, to: 96, state: "unread", text: "p.89〜96 はまだ読んでいません" },
  ];
  const reviews = { 23: "数式の食い違い", 70: "図の切り出し" };
  const bookmark = 88;

  function pages(scene) {
    return Array.from({ length: book.total }, (_, index) => {
      const number = index + 1;
      const chapter = chapters.findLastIndex(item => item.start <= number);
      const result = { number, chapter, state: "read", read: true, target: number };
      if (scene === "done") return result;
      const band = bands.find(item => item.from <= number && number <= item.to);
      const state = band?.state ?? (reviews[number] ? "review" : number >= 85 ? "processing" : "read");
      return { ...result, state, read: state !== "unread", target: band?.from ?? number, band,
        review: reviews[number], estimated: number === 57 || number === 58, bookmark: number === bookmark };
    });
  }

  window.BookMock = { book, chapters, scenes, states, bookmark, pages };
})();
