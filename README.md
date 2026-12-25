# Crypto-Summary

暗号資産ポートフォリオの残高・評価額・推移を一元管理するセルフホスト型ツールです。複数の取引所・ウォレットの取引履歴を取り込んで正規化し、Web ダッシュボードで可視化したり、確定申告ソフト（Cryptact / Koinly）向けの CSV としてエクスポートできます。

> 価格データは [CoinGecko](https://www.coingecko.com/)（読み取り専用）から取得します。取引所・ウォレットの API キーは**読み取り専用権限のみ**で動作し、出金・送付の権限は一切不要です。

---

## 主な機能

- 📊 **Web ダッシュボード** — 総資産評価額、資産構成（円グラフ）、資産推移グラフ（資産ごとに価格／評価額／保有数を切替）、口座別・資産別の内訳、取引履歴（古い順／新しい順・月ごとにまとめて表示）
- 🔌 **多様なデータソース** — 取引所 API / CSV インポート / EVM・Solana・Aptos・Bitcoin ウォレット取得に対応
- 💱 **マルチ通貨表示** — USD / JPY / EUR / GBP（日本円は「億万千円」表示にも対応）
- 🧾 **確定申告用エクスポート** — 年・口座を指定して Cryptact / Koinly 形式の CSV を出力
- 🔐 **マルチユーザー対応** — Google OAuth ログインでユーザーごとにデータを分離（Docker 運用時）
- 🤖 **AI エージェント連携（MCP）** — Claude・Codex・Gemini・Cursor など MCP 対応のエージェントから台帳を参照。書き込みを許したトークンなら、取引の追加・修正や同期の実行も（[`docs/mcp.md`](./docs/mcp.md)）
- 🌐 **日英 i18n / ダークモード / 金額マスクモード**
- 🪙 **暗号資産アイコン表示**（CoinGecko 画像）

---

## アーキテクチャ

「正規化された中間データ（Canonical Transaction）」を介して、**データソース（N種）とエクスポート形式（M種）を疎結合**にする2段構成です。

```
[Source Adapters]          [Core]                [Sink Adapters]
 取引所API / CSV       →  正規化(Canonical)  →  Cryptact CSV
 EVM/Solana/Aptos/BTC  →  重複排除・台帳保存  →  Koinly CSV
                       →  SQLite 永続化       →  SUMM CSV
                                              ↓
                                       [Web UI / CLI]
```

- **Core** は外部 I/O を持たない純粋ロジック（テスト容易）
- **Source / Sink** は共通インターフェースのプラグイン（新規取引所 = 1ファイル追加）
- 設計の詳細は [`DESIGN.md`](./DESIGN.md) を参照

### 技術スタック

| 領域 | 使用技術 |
|---|---|
| バックエンド | Python 3.11+ / FastAPI / SQLite |
| フロントエンド | Vanilla JS / Chart.js |
| CLI | Click / Rich |
| 価格データ | CoinGecko API（read-only） |
| 認証（任意） | Google OAuth 2.0（authlib） |

---

## クイックスタート

### 1. セットアップ

Python 3.11 以上が必要です。

```bash
# 仮想環境を作成・有効化
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\Activate.ps1

# インストール（dev には Web UI + テストツールが含まれる）
pip install -e ".[dev]"
```

> Windows PowerShell で `Activate.ps1` が拒否される場合は、一度だけ
> `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` を実行してください。

### 2. データを取り込む

```bash
# 取引所の CSV を取り込む
crypto-summary import --file TradeHistory.csv --exchange bitflyer

# 利用可能なソース一覧
crypto-summary sources
```

### 3. ダッシュボードを起動

```bash
crypto-summary web
# → http://127.0.0.1:8000 をブラウザで開く

# 同じ Wi-Fi のスマホ等から見る場合
crypto-summary web --lan
```

詳しいコマンドは [`docs/commands.md`](./docs/commands.md) を参照してください。

---

## 対応データソース

### 取引所（CSV インポート）

| ソース名 | 説明 |
|---|---|
| `bitflyer` | bitFlyer 現物取引履歴 |
| `bitflyer_collateral` | bitFlyer FX/CFD 証拠金履歴 |
| `bitflyer_conversion` | bitFlyer 両替履歴 |
| `gmo` | GMOコイン取引履歴 |
| `binance` | Binance スポット履歴 |
| `bybit` | Bybit（資金調達アカウント履歴／UTA 取引ログ／入出金履歴を自動判定）|
| `summ` | SUMM の取引レポート（ソースIDと同じ名前の口座の分。その期間は SUMM を正とする）|
| `nexo_auto` | Nexo（取引明細／先物取引履歴を自動判定。Nexo が却下した取引は記録しない）|
| `nexo_savings` | Nexo 貯蓄口座 |
| `nexo_futures` | Nexo 先物取引（実現損益・資金調達料・手数料を記録） |
| `nexo_spot` / `nexo_dnw` | Nexo Pro スポット取引 / 入出金（貯蓄・先物とは別サービス）|
| `bitlend` | BitLending 貸出履歴 |
| `pbr` | PBR Lending（取引履歴／入出金履歴／貸出日次レポートを自動判定）|
| `pbr_crawl` | PBR Lending クローラーの正規化 JSON（取り込みは `sync-pbr`）|

#### Bybit の取り込み方

Bybit の API は直近の履歴しか返さない（約定は 7 日、入出金は 30 日ずつ）ため、
過去の取引は「データのエクスポート」で書き出した CSV から取り込む。
`bybit` を選べば次の 3 種類をヘッダーから判定するので、**3 種類とも同じ口座に**取り込む。

| ファイル | 内容 |
|---|---|
| `AssetChangeDetails_fund_*.csv` | 資金調達アカウントの残高変動（入出金・振替・Earn・両替）|
| `AssetChangeDetails_uta_*.csv` | 統合取引アカウント（UTA）の取引ログ（現物・先物の約定、資金調達料、振替）|
| `assetHistory_withdrawDepositHistory_*.csv` | 入出金履歴（Tx ID 付き）|

- 資金調達アカウント⇔UTA の振替は両側に「振替」として残り、同じ口座の中で相殺される。
  片方の CSV だけでも、そのアカウントの残高列どおりの増減になる
  （資金調達アカウントは、下記の Earn の元本の出入りを除く）
- 入出金は資金調達アカウント履歴と入出金履歴の両方に載るが、取り込み時に突き合わせて
  1 件にまとめる（どちらを先に入れても、入れ直しても重複しない）。金額は資金調達側
  （実際に残高から引かれた額）、Tx ID は入出金履歴側を使う
- 先物・無期限は実現損益ベース（決済損益・資金調達料・手数料）、現物の約定は売買として記録する
- Earn（Easy Earn など）の申込・解約は記録しない。運用中の元本も保有として数え続け、利息は報酬になる
- 知らない種別は推測で分類せずスキップする（件数は取り込み結果に出る）
- API で取得した取引とは突き合わせないので、CSV に切り替えるなら同じ口座の API 分は消しておく
- Bybit の CSV で取れない過去の分は、下の SUMM の取引レポートで補える

#### SUMM の取引レポートの取り込み方

取引所の CSV ではもう取れない過去の履歴を、SUMM（旧 Crypto Tax Calculator）が
API で集めていたデータで補う。SUMM の取引一覧から書き出した取引レポート
（日本語版。1 行目が「…にSumm（https://summ.com）が生成した…取引レポート」で始まる CSV）を
`summ` で取り込む。

- **ソースID に取り込み先の口座名を入れる**（例: `bybit`）。レポートの「アカウント」列が
  同じ名前の行だけを取り込む（大文字・小文字や記号の違いは無視）。口座で絞ったレポートにも
  送金の相手側（入金先のウォレットなど）の行が入っているため。口座が 1 つだけのレポートなら名前は問わない
- 時刻はレポートに書かれたタイムゾーン（日本語版は Asia/Tokyo）から UTC に直す
- 同じ取引ID の足をまとめて記録する（購入＋売却＋手数料 → 売買、送金出金＋手数料 → 出金）。
  実現損益は先物と同じ扱い、Staking 報酬・収入は報酬
- 「無視」に分類した取引（手動の残高調整など）は取り込まない。SUMM 内で同じ送金が
  2 回載っているもの（取引所 API の出金と、相手ウォレットの入金から組み立てた送金）は 1 回にする
- **SUMM のレポートは、その口座のレポートが覆う期間（最初〜最後の取引の前後 1 時間）の正とする**。
  取り込むと、同じ口座のその期間の取引（Bybit の CSV など）を置き換え、後から取り込む CSV も
  その期間の行は飛ばす。どの順で入れても結果は同じ。手動で追加した取引は残る
- SUMM で取引を直したら、書き出し直したレポートをそのまま取り込み直せばよい。前に取り込んだ
  SUMM の取引のうち、新しいレポートの期間にあって新しいレポートに無いもの（分類を変えた取引の
  古い形など）は消える。期間の外の SUMM の取引には触れない
- SUMM のレポートのバッチを削除すると、置き換えた期間の取引は戻らない。必要なら元の CSV を入れ直す

#### PBR Lending の取り込み方

`pbr` を選べば、次のどの形式でもヘッダーから自動判定される。2026-03-02 のシステム移行で
公式エクスポートの形式が変わったので、期間ごとに使うファイルが違う:

| 期間 | 使うファイル |
|---|---|
| 旧システム（〜2026-03-02） | 貸出日次レポート（`…取引履歴_<開始>_<終了>….csv`）。入出金履歴があれば併せて |
| 新システム（2026-03-02〜） | 取引履歴 `lending_history_*.csv` と `wallet_history_*.csv` の両方 |

取り込む順番は問わない。同じファイルを入れ直しても、クローラー同期と併用しても重複しない。
全期間のファイルを取り込めば、クローラーや手作りの CSV が無くても残高と利息はすべてそろう。

公式のファイルで分からないのは、旧システムの**入金日**だけ（日次レポートにあるのは貸出開始日）。
入金から貸出まで日が空いた場合、その間の残高には出ない。正確にしたいときは入金を手動で
追加し、その期間の日次レポートを取り込み直すと、貸出開始日の入金と入れ替わる。

**取引履歴（新システム。当年分もエクスポートできる）** — 次の 2 ファイルを両方取り込む。

| ファイル | 取り込む内容 |
|---|---|
| `lending_history_*.csv` | 日次の利息（契約をまたいで日付×通貨で合算）と、旧システムから引き継いだ未受取の利息 |
| `wallet_history_*.csv` | 入庫・出庫（出庫手数料は出庫の手数料としてまとめる）、運営からの付与 |

- 貸出・返還は貸出準備ウォレットとの内部移動なので計上しない。返還時の「獲得利息」は
  日次の利息の累計と同じものなので、これも計上しない（両方入れると二重になる）
- **システム移行の「元本」は計上しない。** 元本は旧システムのデータから入るので、
  移行前（〜2026-03-02）のファイルを取り込んでいないと、そのぶん残高が少なく出る
- 期間が重なるファイルや、書き出し直したファイルを取り込んでも重複しない
- 同じ日・同じ種類・同じ通貨の取引がクローラー同期や旧形式の CSV で入っていれば、
  この CSV の内容に置き換える。後からクローラーを同期しても、この CSV の内容が残る
  （年次パージは不要）
- 取り消すときは、取り込んだバッチを削除してから「クロール結果を同期」を手動で実行すると、
  クロール由来のデータに戻る

**貸出日次レポート（旧システム）** — 利確した利息と、貸出数量を取り込む。

- 「利確数量」の各列を利息として記録する。「予定利息」は未受取なので記録しない
  （移行の時点で未受取だった分は、`lending_history` のシステム移行の行から入る）
- 旧システムでは入金＝貸出開始だったので、「貸出数量」を入金として記録する。
  ただし**入出金の記録（入出金履歴・クローラー画面への手動インポート・手動追加）に
  同じ入金があれば、実際の入金日を持つそちらを残す**。貸出日の 7 日前〜翌日にある入金と
  金額で対応付ける（1 日に複数の入金があれば合計でも照らす）。近くに入金の記録があるのに
  金額が合わないときは足さず、`deposit_amount_mismatch` として件数を出す
- 返還数量からは出金を推測しない（`old_system_return` として件数を出す）。
  旧システムからの出金は入出金履歴で取り込む
- 新システムの期間（2026-03-03〜）を含むレポートでは、貸出数量は内部移動なので計上せず、
  利息は毎日の利息を持つ他のデータがあればそちらを使う

**入出金履歴** — 入庫→DEPOSIT / 出庫→WITHDRAW、利息・返還利息・プレミアム満期→REWARD。
貸出・返還は貸出準備ウォレットとの内部移動なので計上しない。

同じ出来事（日付・種類・通貨）が複数のデータにあるときの優先順位:

| | 旧システム（〜2026-03-02） | 新システム（2026-03-03〜） |
|---|---|---|
| 利息 | 日次レポート ＞ その他 | 取引履歴 ＞ その他 ＞ 日次レポート |
| 入出金 | 入出金の記録 ＞ 日次レポートの貸出数量 | 取引履歴 ＞ その他 |

日次の利息を残高・エクスポートに含めるかは、Web の「管理者設定」ページ（管理者以外の
利用者には「設定」と表示）にある「集計の設定」で切り替えられる（取り込み自体は常に行われる）。

#### 当年分をクローラーから取り込む（PBRLending-History-Check 連携）

当年分は上の取引履歴 CSV で取り込めるので、クローラーは必須ではない。書き出しの手間なく
こまめに反映したいときに使う。ローカルのクローラー
[PBRLending-History-Check](https://github.com/) が取得した正規化 JSON
（`outputs/pbrlending_crawled.latest.json`）を直接読み込んで取り込む。
取引履歴 CSV と併用でき、両方に同じ出来事があれば CSV を正とする。

連携を使うには 2 つの条件が要る。

**1. サーバー側**: `.env` にクローラーの出力ディレクトリを設定する。

```bash
PBR_CRAWL_DIR=C:/path/to/PBRLending-History-Check/outputs
PBR_VIEWER_URL=http://127.0.0.1:4173   # 省略可。書くと PBR パネルにクローラー画面へのリンクが出る
```

**2. 利用者側**: 「管理者設定」（管理者以外は「設定」）ページの「集計の設定」で
「PBR Lending クローラー連携を使う」をオンにする。

**既定では連携の UI を出さない。** 全員が PBR Lending の口座を持つわけではなく、
口座があっても年次の公式 CSV を取り込むだけならクローラーは要らないため。

| 利用者の状況 | 連携の UI |
|---|---|
| PBR を使っていない | 出ない |
| 年次の公式 CSV を取り込むだけ | 出ない |
| クローラー連携を使ったことがある | 出る（設定不要） |
| 明示的にオンにした | 出る |

オフにしても取り込み済みのデータは残る（表示の切り替えだけ）。年次パージで
`pbr_crawl` が空になっても、同期の記録があるので出続ける。

- 画面を開いたときに**新しいクロール結果があれば自動で取り込む**
- インポート画面の「PBR Lending クローラー同期」カードから手動実行もできる
- `PBR_VIEWER_URL` を書くと、取り込みフォルダカードの PBR パネルにクローラー画面
  （クロールの実行・公式 CSV の手動インポート）を新しいタブで開くリンクが出る
  （クローラー側のビューア起動が必要: `npm run viewer`）。
  書かなければリンクは出ない — クラウド運用ではクロールは手元の役目なので不要
- CLI: `crypto-summary sync-pbr`

取り込みは**対象期間の洗い替え**で行う（追記ではない）。クローラーは同じ期間を何度でも
取り直すため、毎回その期間のデータを入れ替えることで、何度実行しても結果が同じになり、
再クロールでの訂正もそのまま反映される。他ソースのデータには触れない。

##### クローラー画面へ手動インポートした分（過年度の公式 CSV など）

クロール結果は当年分しか持たない。公式 CSV をクローラー画面に手動インポートしていれば、
その内容（`viewer_ledger.json` / `viewer_transfers.json`）も同期で取り込む。
**クロールしていなくても取り込める**ので、PBR のデータをクローラー側で一元管理できる。

二重計上を防ぐため、取り込む範囲を 2 つの条件で絞っている:

- **クロールがカバーする期間は読まない**。その期間はクロール結果を正とする
  （クローラー画面の表示はクロール分と手動分が混ざった状態なので、そのまま全部
  取り込むと重複する）。期間の外側は前も後ろも取り込み、クロール結果が無ければ
  全期間を取り込む
- **Crypto-Summary に直接取り込み済みの出来事は読まない**。同じ日・種類・通貨の取引が
  `pbr` にあれば、ビューア側のその行だけを飛ばす。無い行は補うので、`pbr` に一部の
  ファイルしか入れていない年でも欠けない

そのため公式 CSV は「クローラー画面に読ませる」「Crypto-Summary に直接取り込む」の
どちらでもよく、両方に読ませても重複しない。

自動取り込みは、クロール結果と `viewer_*.json` の更新をまとめて見ている。
クローラー画面に CSV を読ませるだけでも、次に Crypto-Summary を開いたときに反映される。

**年が明けたら**（旧形式の年間履歴 CSV が公開されたら。取引履歴 CSV を取り込んでいれば不要）:

1. その年のクロール由来データを削除する
   （同期カードの「年次パージ」または `crypto-summary sync-pbr --purge-year 2026`）
2. 公式 CSV を取り込む。クローラー画面に読ませても、Crypto-Summary に `pbr` として
   直接取り込んでも、どちらでもよい
3. 翌年の同期は前年に触れない（クロールの JSON は当年分のみを持つため）

クロール由来データはソース `pbr_crawl`、公式 CSV を直接取り込んだものは `pbr` と
分かれているので、パージは公式データに影響しない。

> 当年の同期では、手作りの CSV で取り込んでいたクロール期間の `pbr` 行も
> 一緒に洗い替えられる（同じデータの重複を避けるため）。その結果、当時の
> インポート履歴バッチは残るが取引数が減る。
> **クロールがカバーしない期間を含むバッチを消すと、その分は同期では戻らない**
> （削除ダイアログで警告が出る）。過年度データはクローラー画面に手動インポート
> しておくと、同期で復元できる。

クローラー画面は iframe で埋め込まず新しいタブで開くので、Crypto-Summary を HTTPS で
公開していても `http://` のビューアをそのまま指せる。

### 取り込みフォルダ（置くだけで取り込む）

`IMPORT_DIR`（Docker では `/data/inbox`）の下に **取引所名のフォルダ** を作り、
そこへ取引所からダウンロードした CSV / JSON を置くと、サーバーが 30 秒ごとに
走査して台帳へ取り込みます。置く手段は問いません（Syncthing / rsync / Dropbox /
手コピー / 自作スクリプトの書き出し先）。

```
/data/inbox/
  bybit/        2025-01.csv …       ← source_id = bybit
  gmo/          取引履歴.csv
  nexo_auto/    main/  *.csv        ← 1 段下は別口座。source_id = main
```

- フォルダ名は Web のアップロード画面で選ぶ取引所キーと同じ（`bybit` `gmo` `pbr`
  `nexo_auto` `bitflyer` `summ` `universal` …）。使える名前は画面の「置き方」か
  `crypto-summary inbox status` で確認できる
- **1 ファイル = 1 インポートバッチ。** 同じファイルを置き直しても二重にならず、
  内容が変わっていれば旧バッチを消して入れ直す（取引所の訂正版をそのまま反映）。
  フォルダから消したファイルのデータは残る（消すのは画面の「データを削除」か
  `crypto-summary inbox forget`）
- 置いてから 30 秒ほどは読まない（同期ツールが書き終わるのを待つ）
- マルチユーザー（`DATA_DIR` 運用）では `IMPORT_DIR/<入口名>/<取引所>/` が利用者ごとの
  入口。入口名はインポート画面に表示され、変更できる
- 取り込みの状態（ファイルごとの取り込み済み / エラー / 消失）はインポート画面の
  「取り込みフォルダ」カードに出る。管理者は同じカードから Syncthing の受信フォルダを
  設定できる（送る側はフォルダ構成のまま送る）
- CLI: `crypto-summary inbox status` / `inbox sync [--dry-run] [--watch]` / `inbox forget PATH`
- 設計: [`docs/inbox-design.md`](./docs/inbox-design.md)

> PBR Lending クローラーの出力は **フォルダ単位** で取り込みます（4 ファイルをまとめて
> 1 回で評価する必要があるため）。`IMPORT_DIR/pbr_crawl/` に置くか、従来の
> `PBR_CRAWL_DIR` をそのまま使えます。従来の設定は「入口の外にあるフォルダ単位」として
> 同じ仕組みで走査され、`sync-pbr` と「PBR Lending クローラー同期」パネル（取り込み
> フォルダカードの中に移動）は互換経路として残ります。

### 取引所（API 直接取得）

- **bitFlyer** / **Bybit** — `crypto-summary fetch` で取得（読み取り専用キー）。
  Bybit は直近分しか取れないため、過去分は CSV（`bybit`）で取り込む

### ブロックチェーン（API 直接取得）

- **EVM 5チェーン**（Ethereum / Arbitrum / Polygon / Base / Optimism）— Etherscan V2 API
- **Solana** — Helius API
- **Aptos** — Aptos Indexer GraphQL（APT / Aptos ネイティブ USDC など Coin・Fungible Asset 両対応）
- **Bitcoin** — Esplora 互換 API（既定 mempool.space、障害・レート制限時は blockstream.info へ自動切替、API キー不要。
  自前ノードは `BITCOIN_ESPLORA_URL` で指定）。
  単一アドレス（1… / 3… / bc1q… / bc1p…）のほか、Self-custody ウォレットの
  **拡張公開鍵（xpub / ypub / zpub）** を登録すると受取・おつりの全アドレスを
  gap limit 20 で追跡する。Sparrow / Bitcoin Core のディスクリプタ
  （`wpkh([…]zpub…/<0;1>/*)` 等）もそのまま貼れる（単一鍵のみ。マルチシグは未対応）

```bash
crypto-summary fetch-wallet --chain arbitrum --wallet 0xABC...123
crypto-summary fetch-wallet --chain solana --wallet YOURWALLET...
crypto-summary fetch-wallet --chain aptos --wallet 0xABC...（64桁）
crypto-summary fetch-wallet --chain bitcoin --wallet zpub6r...   # or bc1q...
```

> API 直接取得には各サービスの API キーが必要です（Aptos は任意、Bitcoin は不要）。取得・設定方法は [`docs/api-keys.md`](./docs/api-keys.md) を参照してください。
>
> **Bitcoin の Self-custody ウォレットは xpub で登録してください。** ハードウェアウォレット等は送金のおつりを新しいアドレスへ戻すため、1 つのアドレスだけ見ていると「送金したら全額なくなった」ように見えます。xpub は公開鍵であり送金はできませんが、全アドレスが分かるためプライバシー情報として扱ってください。**xprv（秘密鍵）は絶対に入力しないこと**（登録時に拒否します）。

---

## エクスポート形式

各形式は対応サービスへのインポート用 CSV です。Cryptact・Koinly・SUMM はいずれも海外資産の損益計算と国内確定申告の資料作成に対応しています。

| 形式 | 対応サービス |
|---|---|
| **Cryptact** | [Cryptact](https://www.cryptact.com/)（カスタムファイル） |
| **Koinly** | [Koinly](https://koinly.io/)（Universal CSV） |
| **SUMM** | [SUMM](https://summ.com/)（旧 Crypto Tax Calculator・カスタム CSV） |

Web UI の「取引履歴」ページから、年・口座・形式を指定してワンクリックでダウンロードできます。CLI では `crypto-summary export --sink koinly` を使用します。

---

## Docker での運用（マルチユーザー）

Google アカウントでログインし、ユーザーごとにデータを分離して運用できます。

### 1. 環境変数を設定

```bash
cp .env.example .env
# .env を編集して各種キーを設定
```

主な環境変数（詳細は `.env.example` 参照）:

| 変数 | 用途 |
|---|---|
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google OAuth 認証 |
| `SECRET_KEY` | セッション署名キー。未設定なら `DATA_DIR/_session_key` に自動生成される（明示する場合は `python -c "import secrets; print(secrets.token_hex(32))"`） |
| `CS_SECRET_KEY` | API キー暗号化マスター鍵（`crypto-summary account gen-key` で生成）。Web 画面からのキー登録に必要 |
| `BASE_URL` | アプリの公開 URL（カンマ区切りで複数可） |
| `COINGECKO_API_KEY` | CoinGecko Demo キー（任意・レート制限緩和） |

> 取引所・ウォレットの API キーは Web の「インポート」画面から登録でき（暗号化保存）、テキスト編集は不要です。詳細は [`docs/api-keys.md`](./docs/api-keys.md) を参照。

### 2. 起動

```bash
docker compose up -d --build
```

> ⚠️ `.env` の変更を反映するには `docker compose down && docker compose up -d` が必要です（`restart` では再読み込みされません）。

### リバースプロキシの配下に置く（Nginx Proxy Manager 等）

サブドメインでもサブパス（`https://example.com/crypto/`）でも公開できます。
`BASE_URL` はカンマ区切りで複数書け、ログイン時のリダイレクト URI は開いた
入口から自動で選ばれます（挙げた各入口の `/auth/callback` を Google に登録）。
**サブパスの場合はプロキシで接頭辞を落とさない**こと
（nginx なら `proxy_pass http://crypto-summary:8000;` — 末尾スラッシュなし）。
詳細は [`docs/deploy.md`](./docs/deploy.md) の同名の節を参照。

```bash
BASE_URL=https://example.com/crypto,http://localhost:8000
```

---

## クラウドで動かす

アプリだけをクラウドのコンテナサービスへ置き、PBR Lending のクローラーは手元に
残して、取得データ（`outputs`）をファイル同期で運ぶ構成にできます。

- **起動までの手順（構成別）: [`docs/pbr-setup.md`](./docs/pbr-setup.md)**
- 配備先の選び方・バックアップ: [`docs/deploy.md`](./docs/deploy.md)
- 構成例: [`docker-compose.cloud.yml`](./docker-compose.cloud.yml)
- 同期相手の登録（Syncthing）の仕様: [`docs/syncthing-pairing.md`](./docs/syncthing-pairing.md)

Syncthing を使う場合、`SYNCTHING_URL` と `SYNCTHING_API_KEY` を設定すると、
インポート画面から相手のデバイス ID を貼るだけで同期を設定できます
（フォルダのパス・種別・除外設定はアプリが自動で入れます）。

台帳が SQLite なので、**永続ブロックボリュームが付くサービス**（Fly.io / Render /
Railway / 小さな VM）を選び、インスタンスは 1 台に固定します。ファイルシステムが
揮発する Cloud Run や App Runner はそのままでは使えません。

クローラーをクラウドに置かないのは、クロールが PBR Lending への手動ログインを
伴う対話作業であり、noVNC が口座にログイン済みブラウザの全操作権限を与えるためです。

---

## CoinGecko API キー（任意・高速化）

無料の **CoinGecko Demo API キー**を設定すると、レート制限が 30 req/分に緩和され、価格・推移グラフの取得が安定・高速化します。

1. [CoinGecko の料金ページ](https://www.coingecko.com/en/api/pricing) で「Demo」プランに登録 → キー発行
2. `.env` に `COINGECKO_API_KEY=CG-xxxx` を設定

未設定でもキーなしで動作します（429 が出やすくなります）。

---

## セキュリティについて

- 取引所・ウォレットの **API キーは読み取り専用権限のみ**を付与してください。**出金・送付・注文の権限は絶対に付与しないこと**。
  - 例：bitFlyer は「資産残高を見る」「取引履歴を見る」のみ
- シークレットは `.env` / 環境変数 に保存し、**リポジトリには絶対に含めないこと**（`.env` は `.gitignore` 済み）。
- API キーを暗号化保存する場合は `crypto-summary account gen-key` でマスター鍵を生成して `.env` の `CS_SECRET_KEY` に設定します。
- AI エージェント用の MCP 接続トークンは、エージェントごとに発行し、使わなくなったら Web 画面で失効させてください。台帳を変えられるのは「書き込みも許可する」を選んで発行したトークンだけで、売買・送金や API キー・ウォレットの登録は MCP からはできません。エージェントによる変更は設定ページに記録が残ります。

---

## 開発

```bash
# テスト実行
pytest

# テスト（カバレッジ付き）
pytest --cov=crypto_summary
```

- プロジェクト設計: [`DESIGN.md`](./DESIGN.md)
- 読み取り専用 API（Asset Summary 連携）: [`docs/api.md`](./docs/api.md)
- AI エージェント連携（MCP）: [`docs/mcp.md`](./docs/mcp.md)
- コマンドリファレンス: [`docs/commands.md`](./docs/commands.md)
- API キーのセットアップ: [`docs/api-keys.md`](./docs/api-keys.md)
- PBR Lending 連携のセットアップ: [`docs/pbr-setup.md`](./docs/pbr-setup.md)
