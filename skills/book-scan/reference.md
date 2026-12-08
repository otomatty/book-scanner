# book-scan リファレンス

通常の撮影から結果報告までは [SKILL.md](SKILL.md) の手順に従う。

## 要約 JSON と終了コード

撮影と処理のコマンドは、実行結果を標準出力に 1 つの JSON オブジェクトとして出す。JSON は複数行にわたる。`--help` を指定した場合はヘルプを出す。

| 共通キー | 意味 |
| --- | --- |
| `step` | スクリプト名に対応する工程名。例は `scan`、`process` |
| `book` | 本の ID。引数から有効な ID を得られなければ `null` |
| `ok` | 成功なら `true`、失敗なら `false` |
| `failed` | 失敗した箇所の配列。各項目は `{"page": "0001L", "reason": "失敗理由"}` の形。工程全体で失敗したときは空のことがある |
| `warnings` | 利用者にそのまま伝える日本語の警告文の配列 |
| `elapsed_s` | 経過秒数 |
| `error` | 失敗の概要。失敗時だけ出る |
| `pages`、`skipped` | ページを扱う個別工程の対象ページ ID、作り直さなかったページ ID の配列 |

| 終了コード | 意味 |
| --- | --- |
| `0` | 成功 |
| `1` | 処理の失敗。一部のページが失敗した場合も含む |
| `2` | 引数の誤り。この場合も要約 JSON が出る |

### `scan.py` の主なキー

| キー | 意味 |
| --- | --- |
| `mode` | `reading` または `batch`。要約と `/api/status` に出る |
| `count` | 今回保存した撮影画像の枚数。見開きは 1 枚と数える |
| `session` | 撮影画面の起動時刻 |
| `shots` | 今回保存した撮影画像の記録。`file` は `0001.jpg` のようなファイル名、`blurry` はぶれの有無。`quality` は `blur`（ぼけ）、`hand_frac`（紙の内側の肌色の割合）、`book_fill`（紙の四角形らしさ）、`book_sides`（画面の端に接する辺の数）、`score`（点数）、`good`（ぼけと肌色の割合が基準内か）を持つ。置き換えた項目には `improved`（置き換えの回数）も入る |
| `blurry` | 候補で置き換えた結果も反映した、ぶれのある撮影画像のファイル名の配列。この回に新しく撮った撮影だけを数える。前の回の撮影を候補で置き換えた場合は `improved` の `blur_to` で確かめる |
| `retaken` | 「直前を撮り直す」で取り消した撮影画像のファイル名の配列 |
| `warning_counts` | 画面表示にかかわらず、警告の種類ごとに、めくり検知がその警告を出したフレームを数える。`dark` は暗すぎる、`edge` は本が画面の端にかかっている、`hand` は手が写っていることを示す |
| `attention` | いま続いている、人の操作が要る状態の配列。要約と `/api/status` に出る |
| `attention_counts` | 人の操作が要る状態が始まった回数。状態の種類ごとに数える。要約と `/api/status` に出る |
| `improved` | 置き換えの配列。`file`（ファイル名）、`from`、`to`（前後の点数）、`blur_from`、`blur_to`（前後のぼけ）、`replaced`（残した前の画像の本のフォルダからの相対パス。残さなければ `null`）を持つ |
| `candidates` | 撮った候補の数 |
| `visits` | 戻って読んだ撮影番号の配列。新しく撮らずに読み直しただけの回では `count` が 0 になる。`count` が 0 でも `visits` か `improved` に項目があれば、成功した回として扱う |
| `improvements` | 置き換えの数。`/api/status` に出る |
| `stopped_by` | 撮影が終わったきっかけ |
| `ledger` | 台帳の `missing`（小さな抜け）、`duplicates`（重複）、`mismatches`（食い違い）、`messages`（小さな抜け・重複・食い違いの文）、`skipped`（未読）、`skipped_messages`（未読の文）、`read_ranges`（読んだ範囲）、`bookmark`（栞）、`sessions`（撮影の回ごとの撮影番号とページの範囲）、`pending`（読み取り待ちと読み取り中の撮影の合計）、`unavailable`（撮影時の読み取りを使えない理由。使えれば `null`）、`unread`（撮影中にページ番号を読み終えなかった撮影の数） |

`ledger.missing` の各項目は `kind`（`missing`）、`first`・`last`（抜けた番号の先頭・末尾）、`count`（ページ数）、`numbering`（`arabic` または `roman`）、`label`（表示用の範囲）、`after_shot`・`before_shot`（抜けの前・後の撮影番号）、`after_page`・`before_page`（抜けの前・後のページ ID）、`cause`（`double_turn` は 2 枚同時にめくった可能性。それ以外は `null`）、`message`（利用者に伝える文）を持つ。

`ledger.skipped` の各項目は同じ形式で、`kind` は `skipped`、`cause` は `null`。停止時の要約の `warnings` に入る台帳の文は小さな抜け・重複・食い違いだけで、未読の文は `ledger.skipped_messages` に残す。

`GET /api/status` にも `ledger` がある。撮影画面には表示しない。`ledger.unread` と最上位の `session` は終了時の要約にだけ出る。

### `app.py` の主なキー

`app.py` は表紙の本棚の画面を開き、画面が終わったとき（本棚の「終了」、Ctrl+C、`--max-seconds`）に要約 JSON を 1 つ出す。共通キーのほかに次を持つ。

| キー | 意味 |
| --- | --- |
| `sessions` | 画面で読書を止めた回ごとの配列（止めた順）。撮り直しと撮り足しも 1 回に数える。各項目は `book`、`session`（読書の回の ID）、`shots`（その回に保存した撮影の枚数）、`pages`（その回で読んだページ数）、`first_label`・`last_label`（読んだ範囲の先頭・末尾のページ番号。なければ `null`）、`missing`（止めた時点で本に残っている抜けのラベルの配列）、`skipped`（未読のラベルの配列）、`closed`（本を閉じたか）、`processing_left`（HTML がまだない、または古いページ数） |
| `processing` | 裏の処理の状態。キーは本の ID。各項目は `running`、`step`、`batch`、`queued`、`done_batches`、`failed_batches`、`last_error`、`finalize_pending`（PDF と Markdown の仕上げが残っているか）。`last_error` が `null` でなければ裏の処理が止まっている。`--no-process` のときは空 |
| `stopped_by` | 終わったきっかけ（`button`、`interrupt`、`timeout`、`error`） |
| `warnings` | 撮影中のぶれ、裏の処理の失敗、撮り直しの反映の失敗、ごみ箱に移した本を OS のごみ箱に送れなかったことなどの文。工程名が付くことがある |

読書を一度も始めなければ `sessions` は空になる。削除した本の行は `sessions` に入らない（ごみ箱から戻すと戻る）ので、読んだ本をごみ箱に移して終えたときも空になる。本を閉じるとき（読み終えの画面の「本を閉じる」）に、裏の処理が PDF と Markdown まで作る。

`POST /api/review/exclude` は `book`（本の ID）と `shot`（4 桁の撮影番号）を受け取り、見開きごと台帳と確認一覧から外す。応答の `shot` は撮影番号、`pages` は外したページの `page`（ID）と `label`（ページ番号。なければ `null`）、`archive` は本のフォルダからの相対パス。読書・撮影・裏の処理で本を使用中なら、理由を添えて 409 を返す。除いた後は本を閉じるときと同じ仕組みで PDF と Markdown を仕上げ直す。`--no-process` のときは仕上げを頼まない。

#### `app.py` の引数

| 引数 | 意味 |
| --- | --- |
| `--books-dir` | 本の親フォルダ。既定は環境変数 `BOOK_SCAN_DIR`、なければリポジトリ直下の `books` |
| `--book` | 最初に詳細を開く本の ID。なければ作る。新しい本は画面の「＋ 新しい本」で、最初に空のマットを覚えてから（段 `mat`。覚えたマットは起動の間は次の登録に使う。`POST /api/register/shoot` の「撮る」で手で撮れ、`register/retake` の `side: "mat"` で覚え直せる）、表紙と裏表紙（段 `front`、`back`。続く段は `lookup`、`needs_input`、`done`）を撮って登録する（ISBN だけを国立国会図書館サーチに送る。見つからなければ表紙の画像を Haiku で読む。国立国会図書館サーチにつながらなかったときは、画像を送らず書名を入力する。`--no-process` では画像を送らず、書名を入力する） |
| `--port` | 待ち受けるポート（既定 `8767`） |
| `--no-browser` | ブラウザを開かない |
| `--config` | めくり検知の設定ファイル |
| `--no-record` | 縮小映像と判定を録画しない |
| `--max-seconds` | 起動から指定した秒数で終える |
| `--no-process` | 裏の処理（補正・OCR・図や数式の認識・仕上げ）をしない。処理の担当を作らず、本を閉じても仕上げを頼まない。本棚の「処理の残り」は今までと同じ数え方で出る。処理は撮影のあとに `process.py` で行う |

### 読書の使い方とまとめて撮る使い方

`app.py` の読書中は `reading` の動きをする（撮り直し・撮り足しも同じ）。`--mode` で選べるのは `scan.py` を直接使うときだけ。

本の詳細の「書き出したファイル」で「PDF の用紙」を変えると、`book.json` の `paper` に保存する。撮影済みの本は仕上げを予約し、選んだ用紙で PDF を作り直す。`--no-process` で起動しているときは、用紙を保存したあとに `process.py` を撮影番号なしで実行する。

- 読みながら撮るときは `--mode reading` を使う。省略時も `reading`（8-32）。撮れた音と、ぼけ・手の警告は出さない。同じ見開きが続く間に候補を撮り、条件を満たしたときだけ画像を置き換える。候補は間隔（`improve_interval_s` または `improve_retry_s`）が経つ前に止めると撮らない。置き換えは、ぼけ・指・紙の形を合わせた点数が `improve_margin` を超えてよくなり、かつ候補が見開きの全体（左右の両方のページ）で現在の画像と一致したときだけ行う。片側だけ一致するめくりかけのフレームは使わない。要約の `candidates_rejected` は、点数が `improve_margin` を超えて改善したのに見開き全体の照合に通らなかった候補だけを数え、改善幅を満たさない候補は数えない。`edge`（本が画面の端にかかる）または `dark`（暗い）が `attention_s`（既定 3 秒）続いたら、画面に出して低い音を 1 回鳴らす。撮影後に本なしが `attention_lost_s`（既定 10 秒）続いたら `lost` として同じように知らせる。
- データ化のためにまとめて撮るときは `--mode batch` を使う。1 見開き約 5 秒でめくる使い方で、撮れた音とすべての警告を出す。直前の撮影にぼけがあれば、画面で撮り直しを促す。

候補の撮影と置き換え、台帳の候補との照合は `reading` だけで行う。`batch` は、この回の直近の撮影との照合と新規撮影だけを行う。候補の間隔や点数の設定は [めくり検知の設定](scan_config.md) を参照する。

`reading` で再開すると、最初の判定の前に前の回の撮影の特徴の読み込みを最大 `initial_feature_wait_s`（既定 3 秒）、カメラの起動と並行して待つ。間に合わなければ撮影を始め、要約に警告を出す。`batch` は待たない。

### `process.py` の主なキー

`correct` → `ocr` → `rebuild` → `refine` → `ledger` → `export` → `issues` → `markdown` の順に実行し、失敗した工程で止まる。抜けがあっても最後まで処理する。

| キー | 意味 |
| --- | --- |
| `steps` | 実行した工程ごとの要約。`step`、`ok`、`elapsed_s` と、`pages`、`skipped`、`failed` の件数を持つ |
| `stopped_at` | 失敗して止まった工程。最後まで完了すれば `null` |
| `pages` | 成功時は補正工程の対象ページ ID、失敗時は停止した工程の対象ページ ID |
| `pdf` | PDF の、本のフォルダからの相対パス。`export` が成功したときに出る |
| `review` | 確認用 JSON の、本のフォルダからの相対パス。`issues` が成功したときに出る |
| `review_pages` | 確認が必要なページ ID の配列。`issues` が成功したときに出る |
| `ledger` | `issues.py` の要約にある台帳の `missing`（小さな抜け）、`duplicates`、`mismatches`、`messages`、`skipped`（未読）、`skipped_messages`、`read_ranges`、`bookmark`。`issues` が成功したときに出る。台帳の警告として `warnings` に入るのは小さな抜け・重複・食い違いの文で、未読の文は入らない |
| `markdown` | Markdown の、本のフォルダからの相対パス。全工程が成功したときに出る |
| `fallback_pages` | 画像のページの ID の配列。PDF の印刷記録を読めた場合は PDF に実際に入った画像のページ。印刷記録を読めなければ再現工程の結果を使う |
| `counts` | 要確認の理由ごとのページ数。`issues` が成功したときに出る |
| `llm_backend` | 実際に使った経路。再現工程の値を使い、値がなければ見た目の補正工程の値を使う。どちらにもなければ `null` |
| `cost_usd` | HTML の再現と見た目の補正で API に払った額の合計（米ドル）。サブスクリプションの経路では 0 |
| `log` | 本のフォルダからのログの相対パス。書き込めなければ `null` |

引数の誤りや工程の実行前の失敗では、スクリプト固有のキーが一部省かれる。

## 保存先とファイル

本の親フォルダは `--books-dir` の指定、環境変数 `BOOK_SCAN_DIR`、リポジトリ直下の `books/` の順で決まる。その下に本の ID と同名のフォルダを作る。既定の `books/` と `.env` は、実行したフォルダやジャンクションの場所にかかわらず、スクリプトの実体があるリポジトリの直下を使う。

| 本のフォルダ内のパス | 内容 |
| --- | --- |
| `cover/front.jpg`、`cover/back.jpg` | 本棚と本の詳細に表示する表紙と裏表紙 |
| `cover/original/front.jpg`、`cover/original/back.jpg` | 切り抜き直しに使う、元の解像度の写真 |
| `cover/_replaced/` | 撮り直し前の表紙の控え。元の写真があれば中の `original/` に残す |
| `raw/0001.jpg` | 補正前の撮影画像。見開きごとに 1 ファイル |
| `raw/_retake/0001.jpg` | 撮り直しで差し替える前の画像（同じ番号の画像が既にあれば `retake-` で始まるフォルダに入る） |
| `raw/_replaced/NNNN-<k>.jpg` | 置き換え前の画像。実機で点数を確かめるために残す。消してよい |
| `_excluded/<NNNN>/` | 確認で除いた撮影の写真と成果物を元の相対パスで保存する。`excluded.json` に時刻、撮影番号、ページ ID とページ番号を残す。同じ番号の退避があれば別のフォルダを作る。最後の撮影を除くときは直前の PDF と Markdown も入る。手で戻す前に、まず本の詳細の「処理の残り」が 0 で、「処理中」と「仕上げ待ち」の札がどちらも出ていないことを確かめる。除いたあとの PDF と Markdown の仕上げは裏で行う。仕上げが終わる前に `process.py` を実行すると、あとから PDF が上書きされ、戻した撮影が抜けることがある。次に、同じ番号の新しい撮影がないことを確かめる。写真とページごとの成果物を元の場所に移す。退避先に `pages/pages.json` があれば、該当項目を元の `pages/pages.json` に追加する。なければ追加は省き、戻した raw 画像から処理し直す。退避先に `review/decisions.json` があれば、その `pages` の項目を元の `review/decisions.json` の `pages` に追加すると、確認の判定も戻る。`uv run "${CLAUDE_SKILL_DIR}/scripts/process.py" --book BOOK_ID --pages <NNNN>` を実行して、台帳と確認の一覧に戻す。アプリの起動時に `--books-dir` で別のフォルダを指定した場合は、`uv run "${CLAUDE_SKILL_DIR}/scripts/process.py" --book BOOK_ID --books-dir BOOKS_DIR --pages <NNNN>` のように同じフォルダを渡す。`--books-dir` を省くと環境変数 `BOOK_SCAN_DIR` を使い、それもなければリポジトリ直下の `books` を使う。PDF と Markdown は `--pages` を指定しても全ページ分を作り直す。台帳の撮影の置き場所（`after`）と読書の回（`session`）は `excluded.json` に残らないため、復元されない。除いたときに、その撮影を置き場所にしていたほかの撮影の `after` も解除されている |
| `rec/<日時>/` | 撮影中の縮小フレームと判定の録画 |
| `ledger.json` | ページの台帳。撮影番号とページ番号の対応、本の順、抜け、未読、栞 |
| `ledger.broken-<日時>.json` | 壊れた台帳の退避 |
| `pages/0001L.png` | 補正・分割後のページ画像。`L` は左、`R` は右 |
| `layout/0001L.json` | OCR の行、文字、座標、信頼度など |
| `figures/` | 再現 HTML に使う切り出し画像 |
| `katex/` | 数式のある再現 HTML と PDF の書き出しに使う KaTeX のファイル |
| `html/0001L.html` | ページの再現 HTML。Haiku の応答や差し替え用の画像ページも `html/` に入る |
| `pdf/book.pdf` | 全ページの本文を指定の用紙に流し込んだ PDF。`--layout page` では元の 1 ページを PDF の 1 ページにする |
| `pdf/book.flow.html` | 流し込みの印刷に使った HTML（実行ごとの一時ファイルで印刷し、成功したら置き換える。本文の幅を超える数式は縮め、`warnings` に個数を出す） |
| `pdf/book.pages.json` | 印刷の記録。バージョン 1 の `pages` に元のページ ID、`source`（再現は `haiku`、画像は `fallback`、`page` でのはみ出しによる差し替えは `overflow_fallback`）、再現 HTML の `html_sha256` を記録する。`layout` は `flow` または `page` で、`flow` のときは `paper` に用紙名も入る |
| `review/issues.json` | 要確認の理由と箇所 |
| `review/decisions.json` | 画面の確認での判定。`pages` にページ ID ごとの `decision`（`ok`、`later`、`retake`）、`at`、`items_sig`（判定したときの確認箇所の署名）を持つ。`ok` で、箇所が変わっていないページは確認の列から外れる |
| `reading.json` | 読書の回の記録（開始、終了、読書時間、読み終えを見たか） |
| `book.json` | 書名、総ページ数、作成日時、PDF の用紙 `paper`。用紙は `A4`、`A5`、`B5`（JIS）、`Letter` から選ぶ。省略時は A4 |
| `md/book.md` | 全ページをまとめた Markdown。図は `md/figures/` の画像を `![](figures/...)` の形で参照する |
| `logs/process.jsonl` | `process.py` 1 回につき 1 行。全体の要約と各工程の要約を記録する |
| `scan_log.jsonl` | 撮影の要約。撮影画像ごとのぶれの記録を含む |

KaTeX 0.16.22 は数式のあるページを初めて再現するときに取得し、キャッシュの `katex/0.16.22/` に保存する。キャッシュの起点は `BOOK_SCAN_CACHE` で指定できる。既定は Windows では `%LOCALAPPDATA%\book-scan`、それ以外では `$XDG_CACHE_HOME/book-scan`（`XDG_CACHE_HOME` が未設定なら `~/.cache/book-scan`）。以後はキャッシュから本のフォルダにコピーするので、確認画面と PDF の書き出しで数式をオフラインで描ける。

以前の HTML や取得に失敗したときの HTML は、`rebuild.py --force --reuse` で作り直せる。

再現 HTML の `content-box` メタタグには、配置した OCR 行、図、表、OCR 行のない柱やページ番号を囲む四角を `x0 y0 x1 y1` の順で記録する。座標の単位は補正済みページ画像の画素。配置した範囲が空なら全 OCR 行、それもなければ画像全体を使う。`page-size-mm` は、その四角に左右 15 mm・上下 12 mm ずつ足したページの幅と高さを記録する。

## Markdown の形

- ページの区切りに `<!-- 0012R p.23 -->` のような HTML コメントを入れる。紙面のページ番号をコメントに入れられないときはページ ID だけを入れる。Haiku で再現したページでは、柱とページ番号は本文に出さない。画像のページと、保存した Haiku の応答を読めないページでは OCR の行を分類せずに載せるので、OCR が読んだ柱やページ番号も本文に残る。
- 見出しは Haiku の `heading_level` の 1〜4 を `#`〜`####` に対応させる。
- 前のページの本文の末尾と次のページの本文の先頭がともに空でない段落で、前の段落が文末の記号（`。．.！？!?」』）)：:`）で終わらなければ結合する。つなぎ目にページのコメントを残し、前後が英数字なら空白を 1 つ入れる。
- 図は `![キャプション](figures/...)` の形で入れる。直後のキャプションを代替テキストに使い、なければ直前を見る。キャプション自体も本文に残す。図の画像がなければ、図の中の OCR の文字を載せる。
- `unverified` は、保存済みの Haiku 応答を使って書き出すページのうち、再現 HTML に `haiku-response` の記録がなく図の対応を照合できなかったページ ID の配列。
- 脚注はページ末尾に `> ` の引用で入れる。未配置の OCR 行もページ末尾に `<!-- 未配置の OCR 行 -->` を付けて残す。
- 数式は LaTeX があれば `$$` のブロックにする。コードは言語を指定しないフェンスで囲む。
- 表は GFM の表にし、1 行目を見出し行にする。セルに文字がなければ OCR の行を載せる。
- 再現時に画像のページになった場合や、保存した Haiku の応答を読めない場合は、`> [!NOTE]` の注記と OCR の文字を載せる。

## 確認が必要な理由

`review/issues.json` の最上位には `version`（現在は `1`）、`book`、`generated_at`、`min_confidence`、`pdf_name`、`pages_checked`、`pages` がある。`pages_checked` は確認したページ ID の配列、`pages` は要確認または参考情報のあるページの配列。

`pages` の各項目は、`page`（ページ ID）、`reasons`（理由の種類をキー、箇所数を値とする辞書）、`items`（要確認箇所）、`info`（参考情報）を持つ。`items` と `info` の各項目には `kind` と `box` がある。`box` は補正後のページ画像での `[左, 上, 右, 下]` の座標で、枠を示せない場合は `null` になる。`reasons` が空のページは要確認に数えない。

| `kind` | 意味 |
| --- | --- |
| `not_rebuilt` | 再現 HTML や入力が見つからないか、読み込めなかった |
| `stale` | ページ画像や OCR が更新され、再現 HTML が古くなった |
| `fallback` | 補正済みの画像に透明な OCR 文字を重ねたページ。`cause` が `rebuild` なら再現時点で画像のページになり、`overflow` なら PDF に収まらず出力時に差し替えた |
| `haiku_response_unreadable` | 保存した Haiku の応答を読み取れなかった |
| `code_text_differs` | コードの OCR と Haiku の結果に連続 8 文字以上の食い違いがある。比較前に OCR が取り違えやすい文字をそろえる |
| `code_text_missing` | OCR が読み取ったコードに対応する文字が Haiku の結果にない |
| `table_text_differs` | 表の OCR と Haiku の結果に連続 8 文字以上の食い違いがある。比較前に OCR が取り違えやすい文字をそろえる |
| `equation_latex` | 数式に Haiku が読み取った LaTeX を使った |
| `unplaced_lines` | OCR の行を Haiku がどの領域にも割り当てなかった |
| `unknown_line_ids` | Haiku が OCR に存在しない行 ID を参照した |
| `low_confidence` | 再現に OCR の文字を使う行などで、OCR の信頼度がしきい値（既定 `0.7`）を下回った |
| `blur` | 元の撮影画像にぶれの記録がある |
| `page_number_gap` | 台帳の小さな抜け（2 ページ以下）だけが対象。抜けの両側のページに付き、`label`、`message`、`other_page` を持つ。未読は要確認に数えない |
| `page_number_duplicate` | 同じページ番号を 2 回以上撮った |
| `page_number_mismatch` | 前後のページ番号と合わない。読み誤りか撮影の順の誤り |
| `code_text_minor`、`table_text_minor` | コードまたは表の食い違いが要確認のしきい値未満だった。`info` にだけ入る |

## ページの台帳と撮り足し

ページ番号が飛んだとき、足りないページが 2 ページ以下（見開き 1 枚分）なら小さな抜け `missing` として、本を閉じるとき（撮影停止）に知らせる。それより大きい飛びは拾い読みなどの未読 `skipped` として台帳に残す。未読は 1 冊を仕上げるときか、利用者が尋ねたときに知らせる。

同じ本の ID で撮影を分けても、記録は 1 つの台帳に積み上がる。前に撮った見開きに戻り、最後に撮った見開きと違う撮影に一致したら、二重に撮らずに台帳の `visit` に残す。`bookmark` は戻った撮影の最後のページを示し、`bookmark.visited` は `true` になる。新しく撮ったら、栞は最新の撮影に戻り、`visited` は `false` になる。`bookmark.next_label` があれば、次に読むページの番号として使う。最後のページ番号が決まらなければ `next_label` は `null`。

PDF、`review/issues.json`、Markdown はページ番号をもとに台帳で決めた本の順に並ぶ。抜けたページを同じ本の ID で撮り足すと、撮影番号は続きから振られる。ページ番号が読めれば、撮り足した撮影が本の順に入る。

ページ番号を読めない撮影は、例えば次のコマンドで撮影 `0012` の直後に置く。同じ `--shot` を指定し、`--after 0012` を `--clear` に替えると指定を解除できる。

```sh
uv run "${CLAUDE_SKILL_DIR}/scripts/ledger.py" --book BOOK_ID place --shot 0051 --after 0012
```

`ledger.py --book BOOK_ID check` は処理の結果から台帳を確かめ直す。要約には `order`（本の順のページ ID）、`missing`、`duplicates`、`mismatches`、`skipped`、`read_ranges`、`bookmark`、`sessions`、`unread`（番号が決まらなかったページ ID の配列）が出る。1 冊を仕上げるときは `check --finish` を使う。`warnings` に小さな抜け・重複・食い違いに加えて未読の文も入る。

`ledger.py --book BOOK_ID find --number 24` は p.24 を撮った記録を本の順で `matches` に返す。各項目の `shot` は撮影番号、`raw` は撮影画像（例は `raw/0012.jpg`）、`page_image` は補正・分割後のページ画像の相対パス。ページ画像がなければ `page_image` は `null`。ローマ数字は `--roman`、推定した番号も含めるときは `--inferred` を付ける。

## 処理の引数

`--book` は必須。`--pages` の番号は `raw/` のファイル名に対応する撮影番号で、紙に印刷されたページ番号とは別に振られる。例えば撮影番号 `3` は `0003.jpg` に対応し、分割した左右のページが対象になる。

ページ ID の先頭 4 桁の数字が撮影番号を表す。例えば `0020R` の撮影番号は `20`。末尾の `L` は左、`R` は右を表す。

| 引数 | 使う場面 |
| --- | --- |
| `--pages 1-3,5` | 特定の撮影分だけを補正、OCR、再現、見た目の補正、確認一覧の更新の対象にする。省略時は全ページを対象にする。PDF と Markdown は指定にかかわらず全ページをまとめる |
| `--force` | 補正、OCR、HTML の再現、見た目の測定をやり直す。通常は既存の結果を再利用する |
| `--llm claude-cli` | HTML の再現と見た目の補正で使う経路を固定する。[Haiku の呼び出し経路](#haiku-の呼び出し経路) を参照する |
| `--no-haiku` | Haiku を呼ばず、新たに再現するページを画像のページにする。見た目の工程は測定だけ行う。既存の HTML も画像のページとして作り直すときは `--force` を併用する |
| `--no-export` | `export` と `markdown` の工程を飛ばす。`app.py` が読書中に裏で流すときに使う。要約に `pdf` と `markdown` は出ない |
| `--pdf-name scan.pdf` | 本の `pdf/` に別名で出力する。ファイル名だけを渡す。既定は `book.pdf` |
| `--layout {flow,page}` | PDF の印刷方式。`flow` が既定で、本文を指定の用紙に流し込む。`page` では元の 1 ページを PDF の 1 ページにする |
| `--paper {A4,A5,B5,Letter}` | `flow` の用紙。省略時は `book.json` の有効な `paper`、それもなければ A4 |

`process.py` は指定された `--layout` と `--paper` を `export.py` に渡す。`app.py` が本を閉じるときの仕上げでは、この 2 つの引数を渡さないので、`export.py` が `book.json` の `paper` を読み、用紙を決める。

`--pages` を付けずに `--force` を使うと全ページをやり直し、全ページ分の API 費用またはサブスクリプションの利用枠を使う。ふつうは `--pages` で対象を絞る。

例えば、撮影番号 `3` と `5` だけを作り直すには次を実行する。使える経路を用意したあとで画像のページを再現する場合も、この例の `3,5` を対象ページの撮影番号に置き換える。

```sh
uv run "${CLAUDE_SKILL_DIR}/scripts/process.py" --book BOOK_ID --pages 3,5 --force
```

実行後は [手順 3](SKILL.md#手順) と同じように `ok` を見て、結果の報告または失敗時の対応に進む。

## Haiku の呼び出し経路

`--llm` を指定するとその値を使う。省略すると `.env` などの `BOOK_SCAN_LLM` を読み、値がなければ `auto` を使う。

| 値 | 動作 |
| --- | --- |
| `auto` | `ANTHROPIC_API_KEY` があれば API、次に `claude`、最後に `codex` の順に探す。キーが無効、コマンドが起動できない、未ログインなどの場合は次の経路へ進む。拒否、レート制限、通信や応答形式の失敗はそのページの結果として扱う |
| `api` | `ANTHROPIC_API_KEY` を使って Anthropic API の Haiku を呼ぶ |
| `claude-cli` | `claude` で Haiku を呼ぶ。API キーと認証トークンを子プロセスに渡さず、Claude Code のログインでサブスクリプションを使う |
| `codex-cli` | `codex` を ChatGPT のログインで使う。Codex では Claude Haiku は使えず、Haiku の代わりに OpenAI のモデル（既定は Codex の既定のモデル）で同じ処理を行う。結果は Haiku と変わることがある |

`BOOK_SCAN_CLAUDE_BIN` と `BOOK_SCAN_CODEX_BIN` で CLI の実行ファイルを指定できる。省略すると PATH で探す。`BOOK_SCAN_CODEX_MODEL` で Codex が使う OpenAI のモデルを指定できる。費用や利用枠を抑えるときは安いモデルを指定する。指定しなければ Codex の既定のモデルを使い、`usage.jsonl` の `model` は `codex-default` になる。

CLI は専用の一時フォルダで起動し、渡した画像と文章で応答させる。Claude Code では道具を無効にする。Codex では道具を使わないよう指示し、シェルとウェブ検索を無効にする。利用者の設定やルールの読み込みを無効にし、読み取り専用で実行する。

| `usage.jsonl` のキー | 意味 |
| --- | --- |
| `backend` | 呼び出しに使った経路 |
| `cost_usd` | API で払った額（米ドル）。サブスクリプションは 0。額が分からなければ `null` |
| `estimated_cost_usd` | CLI が返した定価での見積もり（米ドル）。見積もりがなければ `null` |
| `attempt` | 同じ呼び出しの何回目か（1 から。スキーマ不一致の再試行で増える） |
| `rejected` | 応答がスキーマに合わなかった、または JSON として読めなかったときだけ付く。`rejected/` に保存したファイル名 |

応答がスキーマに合わない（JSON スキーマ、または `rebuild` の `blocks` や `refine` の応答の確認で弾かれた）ときだけ、同じ経路で既定 1 回呼び直す。回数は `BOOK_SCAN_SCHEMA_RETRIES`（0〜5、`.env` にも書ける）で変えられる。0 にすると呼び直さない。拒否、`max_tokens`、JSON として読めない応答、通信の失敗では呼び直さない。呼び直した分の費用とトークンも要約に入る。

合わなかった応答は、`usage.jsonl` と同じフォルダの `rejected/` に 1 回ごとに JSON で残る（`books/` の下なのでリポジトリには入らない）。`mismatch` に最初に合わなかった項目の場所（例 `$.blocks[3].heading_level`）が、`raw` に応答の本文（API キーは伏せる）が入る。

## `scan.py` で自動撮影だけを使う

画面（`app.py`）を使わず、撮影だけの画面で撮るときの手順。ふだんは SKILL.md の手順 2（`app.py`）を使う。

```sh
uv run "${CLAUDE_SKILL_DIR}/scripts/scan.py" --book BOOK_ID
```

起動前に「ページをめくると自動で撮影されます。今日はここまでというときは、撮影画面の『停止』を押してください。直前の 1 枚を撮り直すときは『直前を撮り直す』を押してください」と伝える。バックグラウンドで起動し、終了の通知を待ってから出力の JSON を読む。

- `ok` が `false` でも `count` が正なら、撮れた枚数を伝え、原因に対応したあと、続きを撮るか、撮れた分だけ処理するか聞く。撮影番号は続きから振られる。
- `ok` が `true` なら、`count` の撮影枚数と、`blurry` のファイル名から撮影番号（`0003.jpg` なら `0003`）を伝える。`ledger.unavailable` が `null` でなければ、抜けは処理のあとで確かめると `warnings` の文をそのまま伝える。
- `blurry` に項目があれば、撮り直すか聞く。撮影中は「直前を撮り直す」で直せる。停止後に特定のページだけ差し替えるには、`app.py` の確認の場面から撮り直す。
- `ledger.bookmark` があり `next_label` が `null` でなければ「次は p.<next_label> からです」と伝える。`ledger.missing` または `ledger.duplicates` に項目があれば、`ledger.messages` の文をそのまま伝える。`ledger.skipped` は、利用者が尋ねたときだけ `ledger.skipped_messages` の文を伝える。
- `ledger.missing` があれば、`after_shot` の見開きの次のページを開いて同じ ID で撮り足せると伝える。`app.py` の画面からも撮り足せる。

## 各工程を個別に実行する

ふだんは `process.py` を使う。原因を調べるときや、工程を指定して実行するよう利用者に頼まれたときは、該当するコマンドを使う。`BOOK_ID` と `${CLAUDE_SKILL_DIR}` の扱いは [SKILL.md](SKILL.md) と同じ。工程を順に実行する場合は、各工程の要約で `ok` が `true` であることを確認してから次へ進む。

案内にある個別のコマンドを使うときは、`skills/book-scan/scripts/` から始まるパスを、下の表と同じ形の `"${CLAUDE_SKILL_DIR}/scripts/<スクリプト名>"` に読み替える。

| 工程 | コマンド |
| --- | --- |
| 画面（本棚、本の詳細、登録、読書、確認、撮り直し、撮り足し） | `uv run "${CLAUDE_SKILL_DIR}/scripts/app.py" --book BOOK_ID` |
| 自動撮影（読みながら撮る） | `uv run "${CLAUDE_SKILL_DIR}/scripts/scan.py" --book BOOK_ID` |
| 自動撮影（まとめて撮る） | `uv run "${CLAUDE_SKILL_DIR}/scripts/scan.py" --book BOOK_ID --mode batch` |
| 指定枚数の撮影 | `uv run "${CLAUDE_SKILL_DIR}/scripts/capture.py" --book BOOK_ID --count 1` |
| 見開きの補正と分割 | `uv run "${CLAUDE_SKILL_DIR}/scripts/correct.py" --book BOOK_ID` |
| OCR | `uv run "${CLAUDE_SKILL_DIR}/scripts/ocr.py" --book BOOK_ID` |
| HTML の再現 | `uv run "${CLAUDE_SKILL_DIR}/scripts/rebuild.py" --book BOOK_ID` |
| HTML の見た目の補正 | `uv run "${CLAUDE_SKILL_DIR}/scripts/refine.py" --book BOOK_ID` |
| ページの台帳の確認 | `uv run "${CLAUDE_SKILL_DIR}/scripts/ledger.py" --book BOOK_ID check` |
| PDF の出力 | `uv run "${CLAUDE_SKILL_DIR}/scripts/export.py" --book BOOK_ID --output book.pdf` |
| 要確認ページの一覧 | `uv run "${CLAUDE_SKILL_DIR}/scripts/issues.py" --book BOOK_ID --pdf-name book.pdf` |
| Markdown の出力 | `uv run "${CLAUDE_SKILL_DIR}/scripts/markdown.py" --book BOOK_ID` |

| `export.py` の引数 | 使う場面 |
| --- | --- |
| `--layout {flow,page}` | `flow` が既定で、本文を指定の用紙に流し込む。`page` では元の 1 ページを PDF の 1 ページにする |
| `--paper {A4,A5,B5,Letter}` | `flow` の用紙。省略時は `book.json` の有効な `paper`、それもなければ A4。不正な `paper` は要約の警告に出る |
| `--keep-page-size` | `--layout page` で元のページごとの用紙寸法を維持する |
| `--output scan.pdf` | 本の `pdf/` に保存するファイル名。既定は `book.pdf` |

`export.py` に `--output` で指定したファイル名を `issues.py` の `--pdf-name` にも渡すと、その PDF の印刷記録を参照して画像に差し替わったページを一覧に反映する。
