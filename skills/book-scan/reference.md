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
| `count` | 今回保存した撮影画像の枚数。見開きは 1 枚と数える |
| `shots` | 今回保存した撮影画像の記録。`file` は `0001.jpg` のようなファイル名で、`blurry` はその画像のぶれの有無 |
| `blurry` | ぶれのある撮影画像のファイル名の配列 |
| `retaken` | 「直前を撮り直す」で取り消した撮影画像のファイル名の配列 |
| `warning_counts` | 撮影中に画面に出た警告の種類ごとの回数。撮り漏れの枚数ではない。`dark` は暗すぎる、`edge` は本が画面の端にかかっているか本がないと判定した、`hand` は手が写っている、`blur` は直前の撮影にぶれがあったことを示す |
| `stopped_by` | 撮影が終わったきっかけ |

### `process.py` の主なキー

`correct` → `ocr` → `rebuild` → `refine` → `export` → `issues` の順に実行し、失敗した工程で止まる。

| キー | 意味 |
| --- | --- |
| `steps` | 実行した工程ごとの要約。`step`、`ok`、`elapsed_s` と、`pages`、`skipped`、`failed` の件数を持つ |
| `stopped_at` | 失敗して止まった工程。最後まで完了すれば `null` |
| `pages` | 成功時は補正工程の対象ページ ID、失敗時は停止した工程の対象ページ ID |
| `pdf`、`review` | PDF と確認用 JSON の、本のフォルダからの相対パス。全工程が成功したときに出る |
| `review_pages` | 確認が必要なページ ID の配列。全工程が成功したときに出る |
| `fallback_pages` | 画像のページの ID の配列。PDF の印刷記録を読めた場合は PDF に実際に入った画像のページ。印刷記録を読めなければ再現工程の結果を使う |
| `counts` | 要確認の理由ごとのページ数 |
| `llm_backend` | 実際に使った経路。再現工程の値を使い、値がなければ見た目の補正工程の値を使う。どちらにもなければ `null` |
| `cost_usd` | HTML の再現と見た目の補正で API に払った額の合計（米ドル）。サブスクリプションの経路では 0 |
| `log` | 本のフォルダからのログの相対パス。書き込めなければ `null` |

引数の誤りや工程の実行前の失敗では、スクリプト固有のキーが一部省かれる。

## 保存先とファイル

本の親フォルダは `--books-dir` の指定、環境変数 `BOOK_SCAN_DIR`、リポジトリ直下の `books/` の順で決まる。その下に本の ID と同名のフォルダを作る。既定の `books/` と `.env` は、実行したフォルダやジャンクションの場所にかかわらず、スクリプトの実体があるリポジトリの直下を使う。

| 本のフォルダ内のパス | 内容 |
| --- | --- |
| `raw/0001.jpg` | 補正前の撮影画像。見開きごとに 1 ファイル |
| `pages/0001L.png` | 補正・分割後のページ画像。`L` は左、`R` は右 |
| `layout/0001L.json` | OCR の行、文字、座標、信頼度など |
| `figures/` | 再現 HTML に使う切り出し画像 |
| `html/0001L.html` | ページの再現 HTML。Haiku の応答や差し替え用の画像ページも `html/` に入る |
| `pdf/book.pdf` | 全ページをまとめた PDF。`pdf/book.pages.json` にページごとの印刷方式を記録する |
| `review/issues.json` | 要確認の理由と箇所 |
| `logs/process.jsonl` | `process.py` 1 回につき 1 行。全体の要約と各工程の要約を記録する |
| `scan_log.jsonl` | 撮影の要約。撮影画像ごとのぶれの記録を含む |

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
| `page_number_gap` | 読み取ったページ番号の差が、撮影したページの並びから予想される差と合わない。撮り漏れなどを確認する |
| `code_text_minor`、`table_text_minor` | コードまたは表の食い違いが要確認のしきい値未満だった。`info` にだけ入る |

## 処理の引数

`--book` は必須。`--pages` の番号は `raw/` のファイル名に対応する撮影番号で、紙に印刷されたページ番号とは別に振られる。例えば撮影番号 `3` は `0003.jpg` に対応し、分割した左右のページが対象になる。

ページ ID の先頭 4 桁の数字が撮影番号を表す。例えば `0020R` の撮影番号は `20`。末尾の `L` は左、`R` は右を表す。

| 引数 | 使う場面 |
| --- | --- |
| `--pages 1-3,5` | 特定の撮影分だけを補正、OCR、再現、見た目の補正、確認一覧の更新の対象にする。省略時は全ページを対象にする。PDF は指定にかかわらず全ページをまとめる |
| `--force` | 補正、OCR、HTML の再現、見た目の測定をやり直す。通常は既存の結果を再利用する |
| `--llm claude-cli` | HTML の再現と見た目の補正で使う経路を固定する。[Haiku の呼び出し経路](#haiku-の呼び出し経路) を参照する |
| `--no-haiku` | Haiku を呼ばず、新たに再現するページを画像のページにする。見た目の工程は測定だけ行う。既存の HTML も画像のページとして作り直すときは `--force` を併用する |
| `--pdf-name scan.pdf` | 本の `pdf/` に別名で出力する。ファイル名だけを渡す。既定は `book.pdf` |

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

## 各工程を個別に実行する

ふだんは `process.py` を使う。原因を調べるときや、工程を指定して実行するよう利用者に頼まれたときは、該当するコマンドを使う。`BOOK_ID` と `${CLAUDE_SKILL_DIR}` の扱いは [SKILL.md](SKILL.md) と同じ。工程を順に実行する場合は、各工程の要約で `ok` が `true` であることを確認してから次へ進む。

| 工程 | コマンド |
| --- | --- |
| 自動撮影 | `uv run "${CLAUDE_SKILL_DIR}/scripts/scan.py" --book BOOK_ID` |
| 指定枚数の撮影 | `uv run "${CLAUDE_SKILL_DIR}/scripts/capture.py" --book BOOK_ID --count 1` |
| 見開きの補正と分割 | `uv run "${CLAUDE_SKILL_DIR}/scripts/correct.py" --book BOOK_ID` |
| OCR | `uv run "${CLAUDE_SKILL_DIR}/scripts/ocr.py" --book BOOK_ID` |
| HTML の再現 | `uv run "${CLAUDE_SKILL_DIR}/scripts/rebuild.py" --book BOOK_ID` |
| HTML の見た目の補正 | `uv run "${CLAUDE_SKILL_DIR}/scripts/refine.py" --book BOOK_ID` |
| PDF の出力 | `uv run "${CLAUDE_SKILL_DIR}/scripts/export.py" --book BOOK_ID --output book.pdf` |
| 要確認ページの一覧 | `uv run "${CLAUDE_SKILL_DIR}/scripts/issues.py" --book BOOK_ID --pdf-name book.pdf` |

`export.py` に `--output` で指定したファイル名を `issues.py` の `--pdf-name` にも渡すと、その PDF の印刷記録を参照して画像に差し替わったページを一覧に反映する。
