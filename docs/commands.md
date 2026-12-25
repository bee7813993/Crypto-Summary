# crypto-summary コマンドリファレンス

## 事前準備（セットアップ）

`crypto-summary` コマンドを使う前に、仮想環境を作って本パッケージをインストールします。**Python 3.11 以上**が必要です。

### Windows（PowerShell）

```powershell
# 1. 仮想環境を作成
python -m venv .venv

# 2. 仮想環境を有効化
.venv\Scripts\Activate.ps1

# 3. 編集可能モードでインストール（dev には Web UI 依存も含まれる）
pip install -e ".[dev]"
```

> `Activate.ps1` の実行がポリシーで拒否される場合は、PowerShell で次を一度実行してください：
> `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`

### macOS / Linux

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### インストールの確認

```bash
crypto-summary --help
```

> **次回以降**：新しいターミナルを開いたら、まず仮想環境を有効化（`.venv\Scripts\Activate.ps1` または `source .venv/bin/activate`）してから `crypto-summary` を実行します。インストールは初回だけで済みます。

### extras（インストールオプション）の違い

| 指定 | 含まれるもの | 用途 |
|---|---|---|
| `pip install -e ".[dev]"` | 本体 + テスト（pytest）+ Web UI + 認証ライブラリ | 開発・動作確認（推奨） |
| `pip install -e ".[web]"` | 本体 + Web UI + 認証ライブラリ（テストツールなし） | Docker / 本番運用 |
| `pip install -e .` | 本体（CLI）のみ | CLI だけ使う場合 |

---

## グローバルオプション

すべてのコマンドに共通して使えます。

```
crypto-summary [--db PATH] <command> [options]
```

| オプション | デフォルト | 説明 |
|---|---|---|
| `--db PATH` | `ledger.db` | 使用する SQLite ファイルのパス |

---

## コマンド一覧

| コマンド | 用途 |
|---|---|
| `web` | Web UI（ダッシュボード）を起動する |
| `status` | ledger の概要を確認する |
| `balance` | 資産残高を表示する |
| `show` | 取引履歴を表示する |
| `import` | 取引所CSVを取り込む |
| `import-wallet` | Arbiscan CSVを取り込む（EVM ウォレット） |
| `fetch` | 取引所APIから最新データを取得する（bitFlyer / Bybit） |
| `fetch-wallet` | ブロックチェーンAPIから取引履歴を取得する（EVM / Solana / Aptos） |
| `add` | 手動でトランザクションを1件追加する |
| `remove` | トランザクションを削除する |
| `exclude-rejected` | 取引所が却下した取引を、原本と照合して集計から外す |
| `excluded` | 集計から外した取引（照合記録）の一覧・取り消し |
| `aptos-gas` | 取り込み済みの Aptos のガス代を、実際に支払ったウォレットに付け直す |
| `export` | 外部形式（Koinly 等）にエクスポートする |
| `clear` | ledger のデータを削除する（再取込前のリセット） |
| `sources` | `import --exchange` で使えるソース一覧を表示する |
| `account` | 口座の API キーを暗号化登録・管理する |

---

## web — Web UI 起動

```
crypto-summary web [--host HOST] [--port PORT] [--lan] [--reload]
```

| オプション | デフォルト | 説明 |
|---|---|---|
| `--host HOST` | `127.0.0.1` | バインドするホスト |
| `--port PORT` | `8000` | ポート番号 |
| `--lan` | — | 同じ Wi-Fi の端末（スマホ等）からアクセス可能にする |
| `--reload` | — | 開発用オートリロード（ファイル変更を自動反映） |

```bash
# 基本（ローカルのみ）
crypto-summary web

# スマホなど同じLANの端末から見る
crypto-summary web --lan

# ポート変更
crypto-summary web --port 80

# 別のDBファイルを使う（--db はサブコマンドの前に置く）
crypto-summary --db .\data\data.db web --port 80
```

> **注意**：`--db` はグローバルオプションのため、`web` などのサブコマンドより**前**に書く必要があります。
> ✅ `crypto-summary --db .\data\data.db web --port 80`
> ❌ `crypto-summary web --port 80 --db .\data\data.db`

---

## status — 概要確認

```
crypto-summary status
```

ソース（口座）ごとのトランザクション件数と最終取込日時を表示します。

```bash
crypto-summary status
crypto-summary --db my.db status
```

---

## balance — 残高表示

```
crypto-summary balance [options]
```

| オプション | デフォルト | 説明 |
|---|---|---|
| `--source SRC` | 全ソース | 特定ソースに絞り込む（複数指定可） |
| `--by-source` | — | ソース（口座）ごとに分けて表示 |
| `--currency {USD,JPY,EUR,GBP}` | — | CoinGecko から価格取得して評価額を表示 |
| `--since YYYY-MM-DD` | — | この日以降の取引で集計 |
| `--until YYYY-MM-DD` | — | この日以前の取引で集計 |
| `--hide-dust` | 有効 | 微小残高（±0.00000001未満）を非表示 |

```bash
# 全資産の残高
crypto-summary balance

# JPY建て評価額つきで表示
crypto-summary balance --currency JPY

# 口座別
crypto-summary balance --by-source

# 特定ソースのみ
crypto-summary balance --source nexo_spot
```

---

## show — 取引履歴表示

```
crypto-summary show [options]
```

| オプション | デフォルト | 説明 |
|---|---|---|
| `--source SRC` | — | ソースで絞り込み |
| `--type TYPE` | — | 種別で絞り込み（`trade` / `deposit` / `withdraw` / `fee` / `reward` / `transfer`） |
| `--since YYYY-MM-DD` | — | 開始日 |
| `--until YYYY-MM-DD` | — | 終了日 |
| `--limit N` | `30` | 表示件数 |
| `--running-balance` | — | 各取引後の資産残高を表示 |

```bash
# 直近30件
crypto-summary show

# 特定ソースの最新50件
crypto-summary show --source bitflyer --limit 50

# 特定期間の入金だけ
crypto-summary show --type deposit --since 2025-01-01 --until 2025-12-31

# IDを確認してから削除する
crypto-summary show --source pbr_lending
crypto-summary remove --id <ID>
```

---

## import — CSV 取り込み

```
crypto-summary import --file FILE --exchange EXCHANGE [--source-id ID]
```

| オプション | 説明 |
|---|---|
| `--file PATH` | 取り込むCSVファイルのパス（必須） |
| `--exchange NAME` | 取引所・フォーマット名（必須）。`sources` コマンドで一覧確認 |
| `--source-id ID` | カスタムのソースID（省略時は exchange 名が使われる） |

```bash
# bitFlyer の取引履歴
crypto-summary import --file TradeHistory.csv --exchange bitflyer

# 同じ取引所を口座名つきで区別する
crypto-summary import --file nexo_txs.csv --exchange nexo_spot --source-id nexo_main

# 利用可能な exchange 名の一覧
crypto-summary sources
```

**主な exchange 名：**

| exchange | 対応ファイル |
|---|---|
| `bitflyer` | TradeHistory.csv（現物台帳） |
| `bitflyer_collateral` | CollateralHistory.csv（FX証拠金） |
| `bitflyer_conversion` | ConversionHistory.csv（両替） |
| `gmo` | GMOコイン取引履歴 |
| `binance` | Binanceスポット履歴 |
| `bybit` | Bybit（資金調達アカウント履歴／UTA 取引ログ／入出金履歴を自動判定） |
| `summ` | SUMM の取引レポート（`--source-id` と同じ名前の口座の分。その期間は SUMM を正とする） |
| `nexo_auto` | Nexo（取引明細／先物取引履歴を自動判定） |
| `nexo_savings` | Nexo 貯蓄口座（nexo_transactions_*.csv） |
| `nexo_futures` | Nexo 先物取引（nexo_futures_transactions*.csv・実現損益ベース） |
| `nexo_spot` | Nexo Pro スポット取引（貯蓄・先物とは別サービス） |
| `nexo_dnw` | Nexo Pro 入出金 |
| `bitlend` | BitLending 貸出履歴 |
| `pbr` | PBR Lending（取引履歴／入出金履歴／貸出日次レポートを自動判定）|
| `pbr_transfers` | PBR Lending 入出金履歴（形式を明示したい場合）|
| `pbr_lending` | PBR Lending 貸出日次レポート（形式を明示したい場合）|
| `pbr_crawl` | PBR Lending クローラーの正規化 JSON（取り込みは `sync-pbr` を使う。取り込みフォルダでは扱わない）|

Bybit は `bybit` を指定すれば次の 3 種類をヘッダーから判定する。
API は直近の履歴しか返さないので、過去の取引はこちらで取り込む。

```bash
crypto-summary import --file AssetChangeDetails_fund_XXXX_20260101_20261001_0.csv --exchange bybit
crypto-summary import --file AssetChangeDetails_uta_XXXX_20260101_20261001_0.csv --exchange bybit
crypto-summary import --file assetHistory_withdrawDepositHistory_XXXX_20260101_20261001_0.csv --exchange bybit
```

- 3 種類とも同じ `--source-id` に取り込む（省略時はすべて `bybit`）
- 資金調達アカウント⇔UTA の振替は両側に TRANSFER として記録し、同じ口座の中で相殺される
- 入出金は資金調達アカウント履歴と入出金履歴の両方に載るが、取り込み時に台帳と
  突き合わせて 1 件にまとめる（どちらを先に入れても、入れ直しても重複しない）。
  金額は資金調達側（実際に残高から引かれた額）、Tx ID は入出金履歴側を使う
- 先物・無期限は実現損益ベース（決済損益・資金調達料・手数料）。現物の約定は TRADE
- Earn（Easy Earn など）の申込・解約は記録しない。運用中の元本も保有として数え続ける
- 知らない種別は推測で分類せず、スキップして理由別の件数を表示する
- API で取得した取引とは突き合わせないので、CSV に切り替えるなら同じ口座の API 分は消しておく

SUMM の取引レポート（日本語版）は `summ` で取り込む。取引所の CSV で取れない過去の分を補う用途。

```bash
crypto-summary import --file Summ_取引レポート.csv --exchange summ --source-id bybit
```

- `--source-id` と同じ名前の「アカウント」の行だけを取り込む（送金の相手側の口座の行は入れない）。
  口座が複数あるレポートで名前が合わないと、レポートの口座の一覧を出して止まる
- 時刻はレポートのタイムゾーン（日本語版は Asia/Tokyo）から UTC に直す
- 同じ取引ID の足をまとめる（購入＋売却＋手数料 → TRADE、送金出金＋手数料 → WITHDRAW）
- 「無視」に分類した取引は取り込まない。SUMM 内で重複した送金は 1 回にする
- その口座のレポートが覆う期間（最初〜最後の取引の前後 1 時間）は SUMM を正とする。
  取り込むとその期間の既存の取引（手動追加以外）を置き換え、後から取り込む CSV もその期間の行を飛ばす
- SUMM で直したレポートを取り込み直すと、前の SUMM の取引のうち新しいレポートに無いもの
  （分類を変えた取引の古い形など）は消える

PBR Lending は `pbr` を指定すればヘッダーから形式を自動判定する。

新システムの取引履歴（当年分もエクスポートできる）は 2 ファイルを両方取り込む:

```bash
crypto-summary import --file lending_history_20260302_20261220.csv --exchange pbr
crypto-summary import --file wallet_history_20260302_20261220.csv --exchange pbr
```

- `lending_history` = 日次の利息（日付×通貨で合算）と、旧システムから引き継いだ未受取の
  利息を REWARD として記録する。返還時の「獲得利息」は日次の利息の累計なので記録しない。
- `wallet_history` = 入庫 → DEPOSIT、出庫 + 出庫手数料 → WITHDRAW（手数料付き）。
- 貸出・返還（`internal_move`）とシステム移行の元本（`migration_principal`）はスキップする。
  元本は旧システムのデータ（下の日次レポート・入出金履歴）から入る。
- 日時は日本時間から UTC に直す。
- 同じ日・種類・通貨の取引がクローラー同期（`pbr_crawl`）や旧形式の CSV で入っていれば
  置き換え、後からの同期・旧形式の取り込みではその分を飛ばす
  （`skip_reasons` に `official_history_exists` として計上）。

旧システム（〜2026-03-02）の分は貸出日次レポートを取り込む。入出金履歴があれば併せて入れる:

- 貸出日次レポート = 利確した利息を REWARD、貸出数量を DEPOSIT として記録する
  （旧システムでは入金＝貸出開始）。入出金の記録に同じ入金があれば、そちらを残す。
  新システムの期間の貸出数量は内部移動なので計上しない。
- 入出金履歴 = 入庫/出庫に加え、利息・返還利息・プレミアム満期を REWARD として記録する。
  貸出・返還は貸出準備ウォレットとの内部移動なのでスキップする。

取り込む順番は問わない。同じ出来事が複数のデータにあるときの優先順位は README の
「PBR Lending の取り込み方」の表のとおり。落とした行は理由別に件数を出す:

| `skip_reasons` | 意味 |
|---|---|
| `deposit_already_recorded` | 貸出数量に対応する入金の記録がある |
| `deposit_amount_mismatch` | 近い日に入金の記録があるが金額が合わない（足していないので要確認） |
| `old_system_return` | 旧システムの返還・手数料。出金は入出金履歴で取り込む |
| `interest_already_recorded` | 新システムの期間の利息が他のデータにある |
| `daily_report_exists` | 旧システムの利息が日次レポートで取り込み済み |
| `official_history_exists` | 取引履歴で取り込み済み |

---

## inbox — 取り込みフォルダ

`IMPORT_DIR/<取引所>/<ファイル>` に置かれた取引履歴を台帳へ反映する。
Web サーバーが動いていれば自動で走査する（既定 30 秒ごと）ので、CLI は
サーバーを動かしていない運用、cron、状態の確認用。設計: `docs/inbox-design.md`

```bash
crypto-summary inbox status [--dir DIR]
crypto-summary inbox sync   [--dir DIR] [--dry-run] [--retry PATH ...] [--watch] [--interval SEC]
crypto-summary inbox forget PATH [--dir DIR] [-y]
```

- `--dir` を省略すると環境変数 `IMPORT_DIR` を使う
- `sync` は必要なファイルだけ取り込む: 新規は取り込み、同じ内容は何もしない、
  内容が変わっていれば旧バッチを消して入れ直す。消えたファイルのデータは残す
- `--retry PATH` は内容が同じでも入れ直す（エラーの再試行、「データを削除」した後の入れ直し）。
  PATH は入口からの相対パス（例 `bybit/2025-01.csv`）
- `--watch` で常駐して繰り返す（`--interval` 省略時は `INBOX_POLL_SECONDS`、既定 30）
- `forget` はそのファイル由来の取引を削除する。ファイルがまだフォルダにあれば
  「削除済み」として記録し、次の走査で入れ直さない

```bash
# 置く
mkdir -p /data/inbox/bybit && cp ~/Downloads/bybit-2025-01.csv /data/inbox/bybit/
# 予定を見る → 取り込む → 状態を見る
crypto-summary inbox sync --dry-run
crypto-summary inbox sync
crypto-summary inbox status
```

## sync-pbr — PBR Lending クローラー同期

> `crypto-summary inbox sync` でも同じ処理が走る（`PBR_CRAWL_DIR` が設定されていれば
> 取り込みフォルダの「フォルダ単位の取引所」として扱う）。このコマンドは PBR 部分だけを
> プレビュー付きで実行する互換経路で、結果は取り込みフォルダの一覧にも記録される。

```
crypto-summary sync-pbr [--crawl-dir DIR] [--force] [--dry-run]
                        [--purge-year YYYY] [--yes]
```

ローカルのクローラー（PBRLending-History-Check）の出力を読み込んで台帳へ取り込む。
`--crawl-dir` を省略すると環境変数 `PBR_CRAWL_DIR` を使う。

読むファイルは 2 種類。どちらか一方だけでも取り込める。

| ファイル | 内容 | 取り込む範囲 |
|---|---|---|
| `pbrlending_crawled.latest.json` | クロール結果（当年分） | 全部 |
| `viewer_ledger.json` / `viewer_transfers.json` | クローラー画面へ手動インポートした公式データ | クロール期間の**外側**（前も後ろも）。クロール結果が無ければ全期間 |

クロールしていなくても、クローラー画面に公式 CSV を読ませてあれば取り込める
（その場合はヘルスチェックを行わず、手動インポート分だけを取り込む）。

```bash
# 何が起きるか確認してから
crypto-summary sync-pbr --dry-run

# 取り込む（対象期間を洗い替える）
crypto-summary sync-pbr
```

**洗い替え方式**: クローラーは同じ期間を何度でも取り直し、過去日の利率訂正も
反映される。そのため追記ではなく「取り込む期間を丸ごと置き換える」。
何度実行しても結果は同じで、行が消えた場合にも追随する。

削除範囲は *展開後の取引が実在する期間* に限る。他ソースの行や Web の手動入力行
（`manual:` で始まる ID）には触れない。

削除範囲はソースごとに変える:

- `pbr_crawl`（自前のデータ）は取り込む全期間
- `pbr`（CSV を直接取り込んだもの）は**クロールがカバーする期間のうち新システムの
  期間（2026-03-03〜）だけ**、かつ**当年の窓のときだけ**。当年の旧形式データは手作り CSV で取り込んだ
  クロール期間のものなので重複を避けて掃除する。
  取引履歴 CSV（`pbrh:` で始まる ID）は当年でも消さない。
  過年度に直接取り込んだ公式データは消さない。

**二重計上の防止**: ビューア側の手動インポートは、クロールがカバーする期間を
除いて取り込む（同じ期間はクロール結果を正とする）。さらに、直接取り込んだデータに
同じ日・種類・通貨の取引があれば、ビューア側のその行を飛ばす
（`skip_reasons` に `official_import_exists:<年>` として計上。取引履歴 CSV によるものは
`official_history_exists`）。日次レポートの貸出数量から補った入金は、ビューア側に
入金の記録があればそちらに入れ替える。
公式 CSV はクローラー画面・Crypto-Summary のどちらに読ませてもよく、
両方に読ませても重複しない。

**再取り込みの判定**: 取り込み元のファイル（クロール結果と `viewer_*.json`）の
更新時刻・サイズと `runId` をまとめた指紋を同期記録に持つ。前回から変わって
いれば、Web 画面を開いたときに自動で取り込み直す。クロールしていなくても、
クローラー画面に公式 CSV を読ませるだけで反映される。

**ヘルスチェック**: `last_crawl.json` の `phase` が `done` でない、または
`failedCurrencies` が空でない場合は取り込まない（少なくとも 1 通貨の利息が
欠けている可能性があるため）。`phase: partial` は「CSV は作れたが一部の通貨を
読めなかった」状態で、`failedCurrencies` は通貨名の文字列・
`{"currency", "reason"}` のどちらの形でも読み、理由も警告に出す。
内容を確認したうえで `--force` で強制できるが、欠けた通貨のクロール由来の
取引も洗い替えで消える点に注意（通常はクロールをやり直す）。
クロール結果のファイル自体が無い場合は `--force` でも実行できない。

**残高照合**: 取り込み後、台帳の PBR 残高（`pbr` + `pbr_crawl` の合算）と
クローラーが記録したサイト実残高を突き合わせて表示する。差分は「契約内で
発生済みだが、まだウォレットに付与されていない利息」であることが多い。

| 状態 | 意味 |
|---|---|
| 一致 | 差分なし |
| 未収利息の範囲内 | 差分が未収利息以内 — 通常はこれ |
| 要確認 | 差分が未収利息を超える — データの欠落・重複を疑う |

照合は情報提供のみで、結果によって同期が失敗することはない。

**年次パージ（公式 CSV への移行）**: 年が明けて旧形式の年間履歴 CSV が公開されたら
（取引履歴 CSV を取り込んだ期間は自動で置き換わるので不要）、

```bash
crypto-summary sync-pbr --purge-year 2026        # クロール由来のみ削除
crypto-summary import --file 2026.csv --exchange pbr   # 公式データを取り込む
```

削除対象は `pbr_crawl` の当該年だけで、公式 CSV 由来の `pbr` には触れない。

---

## import-wallet — Arbiscan CSV 取り込み（EVMウォレット）

```
crypto-summary import-wallet --exchange arbiscan --wallet 0x... \
    --normal FILE [--erc20 FILE] [--internal FILE] [--source-id ID]
```

Arbiscan (arbiscan.io) のアドレスページから各タブの CSV をダウンロードして指定します。

```bash
crypto-summary import-wallet \
  --exchange arbiscan \
  --wallet 0xABC...123 \
  --normal export_normal.csv \
  --erc20 export_erc20.csv \
  --internal export_internal.csv \
  --source-id my_arbitrum
```

---

## fetch — 取引所API取得（bitFlyer / Bybit）

```
crypto-summary fetch [--exchange EXCHANGE] [--source-id ID] \
    [--api-key KEY] [--api-secret SECRET]
```

APIキーは **読み取り専用権限のみ** 付与してください（出金・送付権限は絶対に付与しないこと）。

```bash
# 事前に口座登録してから（推奨）
crypto-summary account add-api --exchange bitflyer --source-id bf \
    --api-key xxx --api-secret yyy
crypto-summary fetch --source-id bf

# 環境変数から（.env に BITFLYER_API_KEY / BITFLYER_API_SECRET を設定）
crypto-summary fetch --exchange bitflyer

# 直接指定
crypto-summary fetch --exchange bybit --api-key xxx --api-secret yyy
```

---

## fetch-wallet — ブロックチェーンAPI取得（EVM / Solana / Aptos）

```
crypto-summary fetch-wallet --chain CHAIN --wallet ADDRESS [options]
```

| オプション | 説明 |
|---|---|
| `--chain` | `ethereum` / `arbitrum` / `polygon` / `base` / `optimism` / `solana` / `aptos` |
| `--wallet` | ウォレットアドレス（EVM: `0x` + 40桁 / Solana: base58 / Aptos: `0x` + 64桁） |
| `--source-id ID` | カスタムのソースID |
| `--api-key KEY` | Etherscan V2 APIキー（EVM用、または環境変数 `ETHERSCAN_API_KEY`） |
| `--helius-api-key KEY` | Helius APIキー（Solana用、または環境変数 `HELIUS_API_KEY`） |
| `--aptos-api-key KEY` | Aptos Indexer APIキー（Aptos用・任意、または環境変数 `APTOS_API_KEY`） |
| `--no-gas` | ガス代を記録しない |

```bash
# Arbitrum ウォレット
crypto-summary fetch-wallet --chain arbitrum \
    --wallet 0xABC...123 --source-id my_arb

# Solana ウォレット
crypto-summary fetch-wallet --chain solana \
    --wallet YOURWALLET... --source-id my_sol

# Aptos ウォレット（APT・Aptos ネイティブ USDC などを取得）
crypto-summary fetch-wallet --chain aptos \
    --wallet 0xABC...（64桁） --source-id my_aptos
```

> Aptos は APIキーなしでも取得できますが、匿名アクセスはレート制限が厳しく
> 履歴が多いと途中で失敗します。`APTOS_API_KEY` の設定を推奨します。
> Aptos は取引ハッシュの代わりに `transaction_version`（チェーン全体で一意の連番）を
> `tx_hash` として記録します。Aptos Explorer はこの version で参照できます。
> Aptos のガス代は実際に支払ったアドレスにだけ計上します。スポンサー付き取引
> （アプリなど別のアドレスがガス代を負担する取引）のガス代は送信元の支出にせず、
> 支払者のアドレスつきで照合記録（`excluded`）に残します。詳しくは
> [aptos-gas](#aptos-gas--aptos-のガス代を実際の支払者に付け直す) を参照。

---

## add — 手動でトランザクション追加

CSVが出力されない期間の入出金などを手作業で補う場合に使います。

```
crypto-summary add --source ID --type TYPE --date DATE \
    [--received ASSET AMOUNT] [--sent ASSET AMOUNT] [--fee ASSET AMOUNT] [--note TEXT]
```

| `--type` の値 | 説明 |
|---|---|
| `deposit` | 入金・受取 |
| `withdraw` | 出金・送付 |
| `trade` | 売買 |
| `reward` | 報酬（レンディング利息など） |
| `fee` | 手数料 |
| `transfer` | 内部移動 |

```bash
# 入金
crypto-summary add --source pbr_lending --type deposit \
    --date 2026-01-13 --received USDC 3000

# 出金（メモつき）
crypto-summary add --source pbr_lending --type withdraw \
    --date 2026-06-02 --sent XRP 50 --note "返還"

# 売買
crypto-summary add --source manual --type trade \
    --date 2025-09-01 --sent JPY 500000 --received BTC 0.01

# 時刻まで指定
crypto-summary add --source myexchange --type reward \
    --date 2025-12-31T23:59:00 --received USDT 12.5
```

---

## remove — トランザクション削除

```
# 1件を ID で削除
crypto-summary remove --id TX_ID [--yes]

# CSV単位で削除（import したファイルと同じものを指定）
crypto-summary remove --file FILE --exchange EXCHANGE [--source-id ID] [--yes]
```

```bash
# IDを確認する
crypto-summary show --source pbr_lending

# 1件削除（確認プロンプトあり）
crypto-summary remove --id a1b2c3d4e5f6...

# 確認スキップ
crypto-summary remove --id a1b2c3d4e5f6 --yes

# CSVファイル全体を取り消す
crypto-summary remove --file TradeHistory.csv --exchange bitflyer
```

---

## exclude-rejected — 取引所が却下した取引を集計から外す

```
crypto-summary exclude-rejected --file FILE --exchange EXCHANGE [--source-id ID] [--id ID ...] [--yes]
crypto-summary excluded [--restore ID] [--yes]
```

取引所が「却下」と明示した取引（Nexo の取引明細で Details が `rejected / ...` の行など）は
実行されていないので、取り込み時に記録しません。ただし以前のバージョンは出金として
取り込んでいたため、取り込み済みの台帳には残っています。このコマンドはそれを外します。

1. 原本の CSV を取り込みと同じ形式で読み、却下された行を集める
2. 同じ取引 ID の記録が台帳にあり、取り込んだときの原本の行が今の原本と全列一致するか照合する
3. 一致したものだけを台帳から外し、照合記録（原本のファイル名・SHA-256・行、外した理由と時刻、外す前の記録）を残す

外す前に照合結果と残高の増減を表示して確認を求めます。外した取引は残高・資産推移・
エクスポートのすべてから外れ、同じ CSV を取り込み直しても台帳に戻りません。
`excluded` で照合記録を確認でき、`--restore` で元に戻せます。

| オプション | 説明 |
|---|---|
| `--file FILE` | 取引所からダウンロードした原本の CSV |
| `--exchange EXCHANGE` | CSV の形式（取り込んだときと同じ値。例: `nexo_auto`） |
| `--source-id ID` | 取り込み先の口座 ID（取り込んだときと同じ値。省略時は exchange 名） |
| `--id ID` | 対象を絞る（台帳の取引 ID か、取引所の取引 ID）。複数指定可 |
| `--yes` | 確認プロンプトをスキップ |

```bash
# 照合結果と残高の増減を見てから外す
crypto-summary exclude-rejected --file nexo_transactions.csv --exchange nexo_auto

# 1 件だけ外す（取引所の取引 ID でも台帳の ID でもよい）
crypto-summary exclude-rejected --file nexo_transactions.csv --exchange nexo_auto --id NXT...

# 照合記録を見る / 取り消す
crypto-summary excluded
crypto-summary excluded --restore a1b2c3d4e5f67890
```

---

## aptos-gas — Aptos のガス代を実際の支払者に付け直す

```
crypto-summary aptos-gas [--source-id ID ...] [--address ADDRESS] [--aptos-api-key KEY] [--yes]
```

Aptos のガス代は、通常の取引では送信元（`sender`）、スポンサー付き取引では署名の
`fee_payer_address` が支払います。以前のバージョンはガス代をすべて送信元の支出として
記録していたため、スポンサー付き取引の多いウォレットでは APT 残高が実際より少なく
出ていました。今は同期のたびに支払者で振り分けます。このコマンドは取り込み済みの
履歴を直し、残高の差分を確かめるのに使います。

1. 各ウォレットの履歴を Aptos Indexer から取り直し、ガス代ごとに支払者を決める
   （Indexer の `gas_fee_payer_address`。空なら署名種別で通常の取引かを確かめ、
   決まらなければ取引原本の `signature.fee_payer_address`）
2. 台帳のガス代のうち、支払者が別のアドレスのものを照合記録つきで集計から外す
3. このウォレットが他のアドレスの取引のガス代を払っていて台帳に無いものを足す
   （台帳に取り込み済みの version の範囲だけ。新しい取引は次の同期で入る）
4. 支払者を特定できないものは要確認として表示し、台帳は変えない

アドレスは大文字小文字と先頭ゼロを正規化して照合します。ガス代は octa 単位の整数で
`gas_used × gas_unit_price − storage_fee_refund_octas` として求めます。送受取や両替の行には
触れません。外したガス代は再同期・再取り込みでも台帳に戻らず、`excluded` で支払者の
アドレスとともに確認できます。

| オプション | 説明 |
|---|---|
| `--source-id ID` | 対象のウォレットの登録名。複数指定可。省略時は登録済みの全 Aptos ウォレット |
| `--address ADDRESS` | `--source-id` が未登録のときのアドレス（`--source-id` を 1 つだけ指定したとき） |
| `--aptos-api-key KEY` | Aptos Indexer APIキー（省略時は画面で保存したキー、無ければ匿名） |
| `--yes` | 確認プロンプトをスキップ |

```bash
# ウォレットごとの内訳と APT 残高の差分を見てから直す
crypto-summary --db data/<利用者>.db aptos-gas

# 1 つだけ直す
crypto-summary --db data/<利用者>.db aptos-gas --source-id my_aptos -y
```

---

## export — 外部形式エクスポート

```
crypto-summary export --sink FORMAT [options]
```

| オプション | 説明 |
|---|---|
| `--sink FORMAT` | 出力形式。現在は `koinly` のみ（Web UIから Cryptact / Koinly を選択してエクスポートも可能） |
| `--source SRC` | ソース絞り込み |
| `--since YYYY-MM-DD` | 開始日 |
| `--until YYYY-MM-DD` | 終了日 |
| `--out PATH` | 出力ファイルパス（省略時: `out/koinly.csv`） |

```bash
crypto-summary export --sink koinly --since 2025-01-01 --until 2025-12-31
```

> **Web UI から確定申告用エクスポート**も可能です（Cryptact / Koinly 形式、年・口座・形式を選択）。

---

## clear — データ削除

```
crypto-summary clear [--source SRC] [--yes]
```

```bash
# 特定ソースだけ削除
crypto-summary clear --source nexo_spot

# 全データ削除（確認スキップ）
crypto-summary clear --yes
```

---

## account — APIキー管理

口座のAPIキーを暗号化してローカルに保存します。

### account gen-key — マスター鍵の生成

```
crypto-summary account gen-key
```

生成したキーを `.env` の `CS_SECRET_KEY` に設定してください。

### account add-api — 口座を登録

```
crypto-summary account add-api \
    --exchange EXCHANGE --source-id ID \
    --api-key KEY --api-secret SECRET \
    [--category CATEGORY]
```

```bash
crypto-summary account add-api \
    --exchange bitflyer --source-id bf \
    --api-key xxx --api-secret yyy

# Bybit（カテゴリ指定）
crypto-summary account add-api \
    --exchange bybit --source-id bybit_main \
    --api-key xxx --api-secret yyy --category spot
```

### account list-api — 登録済み口座一覧

```
crypto-summary account list-api
```

### account remove-api — 口座を削除

```
crypto-summary account remove-api --source-id ID
```

---

## 環境変数（.env）

| 変数名 | 用途 |
|---|---|
| `COINGECKO_API_KEY` | CoinGecko Demo APIキー（任意。設定するとレート制限が緩和される） |
| `BITFLYER_API_KEY` / `BITFLYER_API_SECRET` | bitFlyer API（読み取り専用） |
| `ETHERSCAN_API_KEY` | Etherscan V2 APIキー（EVM ウォレット取得用） |
| `HELIUS_API_KEY` | Helius APIキー（Solana ウォレット取得用） |
| `APTOS_API_KEY` | Aptos Indexer APIキー（Aptos ウォレット取得用・任意） |
| `CS_SECRET_KEY` | 口座APIキーの暗号化マスター鍵（`account gen-key` で生成） |

---

## よくある使い方の流れ

### 初回セットアップ

```bash
# 1. DB を初期化しながら最初のデータを取り込む
crypto-summary import --file TradeHistory.csv --exchange bitflyer

# 2. 残高を確認
crypto-summary balance --currency JPY

# 3. Web UI を起動
crypto-summary web
```

### 定期更新（API連携）

```bash
# 登録済み口座から最新データを取得
crypto-summary fetch --source-id bf

# Web UI で確認
crypto-summary web
```

### シングルユーザー動作確認（開発・テスト）

```bash
# .env を読み込んで起動（カレントディレクトリの .env が自動読み込みされる）
crypto-summary web --lan

# 別のDBで試す
crypto-summary --db test.db import --file sample.csv --exchange bitflyer
crypto-summary --db test.db web --port 9000
```
