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

## スキルとして使う

スキルは `skills/book-scan/` に置く予定（準備中）。使うエージェントのスキルフォルダからリンクする。

Claude Code の例（PowerShell）:

```
New-Item -ItemType Junction -Path "$env:USERPROFILE\.claude\skills\book-scan" -Target (Resolve-Path .\skills\book-scan)
```

## GitHub 側の設定（公開する前に利用者が行う）

リポジトリの Settings のセキュリティ設定で、secret scanning と push protection を有効にする。最初の push の前に `gitleaks git --redact` で履歴全体を検査する。

## 著作権について

撮影した本の画像、OCR の結果、出力（`books/`）はリポジトリに入れない。README やスクリーンショットに著作権のある本のページを載せない。

## ライセンス

MIT（`LICENSE`）。組み込む学習済みモデルのライセンスと表示は、組み込むときにこの節に追記する。

## 詳しい計画

`TASKS.md`
