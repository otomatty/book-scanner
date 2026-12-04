# book-scanner

## 概要

紙の書籍を裁断せずにオーバーヘッド型スキャナー（iOCHOW S5）の下でめくるだけで、補正済みのページ画像、再現 HTML、Markdown、PDF の電子書籍を作る Agent Skill。開発中。

## 必要なもの

- iOCHOW S5
- Windows 11
- uv
- Anthropic の API キー（図・数式・レイアウトの認識に Claude Haiku を使う）
- gitleaks

GPU は不要。

## セットアップ

リポジトリを取得したあと、次を実行する。

```
git config core.hooksPath .githooks
```

`.env.example` を `.env` にコピーして API キーを入れる。

## 使い方（現状）

カメラの検証:

```
uv run tools/probe_camera.py
```

実行前に Windows の「カメラ」アプリなど、カメラを使うアプリを閉じる。

## 正解テキストを作る（OCR の評価用）

撮影した本のページから下書きを作り、画面で添削して正解テキストにします。ファイルは `books/<id>/gt/` に保存され、リポジトリには入りません。

1. 撮影する: `uv run skills/book-scan/scripts/capture.py --book <id>`（撮影画像は `books/<id>/raw/`）
2. 下書きを作る: `uv run tools/gt_draft.py --book <id>`
   - 見開きを左右のページに切り出し、NDLOCR-Lite（ローカル）と Claude Haiku でそれぞれ下書きを作ります。
   - Claude Haiku を使うには、`.env` に `ANTHROPIC_API_KEY` を入れます。ないときはローカルの下書きだけを作ります。
   - NDLOCR-Lite は初回にモデル（約 157MB）を取得します。
   - 対象を絞るときは `--pages 1-5,8`、作り直すときは `--force`。
3. 添削する: `uv run tools/gt_review.py --book <id>`
   - ブラウザで添削画面が開きます（このパソコンからだけ接続できます）。
   - ページ画像、2 つの下書きの食い違い、編集欄が並びます。直したら「保存」（Ctrl+S）。
   - 各ページを「調整用」か「評価用」に分けます（目安は 10 ページずつ）。

## スキルとして使う

スキルの手順は [`skills/book-scan/SKILL.md`](skills/book-scan/SKILL.md) にある。リポジトリの直下で、使うエージェントに対応する PowerShell のコマンドを実行する。

### Claude Code

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.claude\skills"
New-Item -ItemType Junction -Path "$env:USERPROFILE\.claude\skills\book-scan" -Target (Resolve-Path .\skills\book-scan)
```

### Codex

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.agents\skills"
New-Item -ItemType Junction -Path "$env:USERPROFILE\.agents\skills\book-scan" -Target (Resolve-Path .\skills\book-scan)
```

`books/` と `.env` はリポジトリの直下を使う。設定したエージェントに「本をスキャンして PDF にして」と頼む。

## GitHub 側の設定（公開する前に利用者が行う）

リポジトリの Settings のセキュリティ設定で、secret scanning と push protection を有効にする。最初の push の前に `gitleaks git --redact` で履歴全体を検査する。

## 著作権について

撮影した本の画像、OCR の結果、出力（`books/`）はリポジトリに入れない。README やスクリーンショットに著作権のある本のページを載せない。

## ライセンス

MIT（`LICENSE`）。組み込む学習済みモデルのライセンスと表示は、組み込むときにこの節に追記する。

## 詳しい計画

`TASKS.md`
