# API キーのセットアップ

Crypto-Summary は外部サービスからデータを取得するために、いくつかの API キーを使います。すべて **読み取り専用** で動作し、出金・送付の権限は一切不要です。

API キーの登録方法は2通りあります。

| 方法 | 保存先 | 向いている用途 |
|---|---|---|
| **Web の設定画面から登録**（推奨） | 暗号化してユーザーごとに保存 | Web 利用・マルチユーザー |
| `.env` ファイルに記載 | 全体共通の環境変数 | CLI 利用・シングルユーザー |

> 取引所・ウォレットの API キーは利用者ごとに異なるため、**Web 画面からの登録を推奨**します。`.env` への記載は CLI 利用時やシングルユーザーでの全体共通キーとしてのフォールバックです。

---

## Web の設定画面から登録する（推奨）

サイドバーの **「インポート」** ページに、キーを登録するタブがあります。入力したキーは**暗号化**されてユーザーごとに保存され、テキストファイルの編集は不要です。

- **「API連携」タブ** — 取引所（Bybit / GMOコイン）のキーを登録（bitFlyer は CLI のみ）
  1. 取引所・ソースID（口座の表示名）・API キー・シークレットを入力
  2. 「登録して暗号化保存」を押す
  3. 登録済み一覧の「同期」ボタンでいつでも取得できる
- **「ウォレットアドレス」タブ** — EVM / Solana / Aptos / Bitcoin ウォレットを登録
  1. （管理者のみ）「システム設定」で Etherscan / Helius / Aptos のスキャン用キーを登録（Bitcoin は不要）
  2. ウォレットアドレスを入力（秘密鍵は不要・絶対に入力しないこと）して「登録」
  3. 一覧の「同期」ボタンで取得

  > チェーンはアドレスの形式（EVM は 0x + 16進40桁、Aptos は 0x + 16進64桁、
  > Solana は base58 32〜44文字、Bitcoin は 1… / 3… / bc1… のアドレスまたは
  > xpub / ypub / zpub）から自動判定します。どれにも当てはまらない
  > アドレスは登録時に弾くので、コピー漏れはその場で気づけます。
  > 形式が特殊で判定できないアドレスは「チェーン」欄で明示指定してください。

  > **Bitcoin の Self-custody ウォレット**（Ledger / Trezor / Coldcard / Sparrow / BlueWallet 等）は、
  > 単一アドレスではなく **拡張公開鍵（xpub / ypub / zpub）** を登録してください。
  > おつりが新しいアドレスへ戻るため、1 アドレスだけでは残高が合いません。
  > 書き出し方はウォレットごとに「アカウントの xpub をエクスポート」「Export extended public key」
  > などのメニューにあります。xpub の種類（zpub = Native SegWit、ypub = Nested SegWit、
  > xpub = Legacy または Taproot）は自動判定し、xpub は 4 種類すべてのアドレスを走査します。
  > **xprv / yprv / zprv（秘密鍵）は絶対に入力しないでください**（登録時に拒否します）。

### スキャン用キー（Etherscan / Helius / Aptos）はシステム共通設定

Etherscan / Helius / Aptos のキーは「どのウォレットアドレスを調べるかに関係なく同じキーを使う」インフラキーなので、ユーザーごとではなく**システム全体で1つ**を共有します。設定方法は2通り：

| 方法 | 設定者 | 備考 |
|---|---|---|
| `.env` の `ETHERSCAN_API_KEY` / `HELIUS_API_KEY` / `APTOS_API_KEY` | サーバー管理者 | デプロイ時に設定。`CS_SECRET_KEY` 不要。 |
| Web の「システム設定」（ウォレットタブ内） | 管理者ユーザーのみ | 暗号化保存。`CS_SECRET_KEY` 必須。env より優先。 |

- **シングルユーザー**（`crypto-summary web` / 認証なし）: 所有者がそのまま管理者。Web の「システム設定」から登録できます。
- **マルチユーザー**（`DATA_DIR` 指定・Google ログイン）: `.env` の `ADMIN_EMAILS` に列挙した Google アカウントだけが「システム設定」を編集できます。

> ⚠️ **一度 Web に保存すると、以降 `.env` の値は使われません**（Web 保存が優先）。
> `.env` を直しても反映されないときは、Web に古い値が残っていないか
> 管理者設定のステータス表示（`✓ 設定済み` = Web 保存あり / `✓ 環境変数で設定済み` = env 使用中）で確認してください。
> Web の値を直すには、正しいキーを入力して保存し直します（上書きされます）。
> どのキーが実際に使われたかは、認証エラー時のメッセージに先頭・末尾・桁数がマスク表示されます。

```ini
# マルチユーザーで Web からシステムキーを編集できる管理者（カンマ区切り）
ADMIN_EMAILS=admin@example.com,ops@example.com
```

> キーの解決順は「（あれば）ウォレット個別キー → システム保存キー（Web登録）→ 環境変数」です。
> `CS_SECRET_KEY`（暗号化マスター鍵）はマスター鍵自体のため Web からは設定できません。サーバーの環境変数で設定してください（「システム設定」画面では設定状況のみ表示されます）。

### 前提：暗号化マスター鍵 `CS_SECRET_KEY`

Web 画面から登録したキーは `CS_SECRET_KEY`（暗号化マスター鍵）で暗号化されます。サーバー側で一度だけ設定してください。

```bash
# マスター鍵を生成
crypto-summary account gen-key
```

表示された鍵を `.env` の `CS_SECRET_KEY` に設定します（Docker の場合は `docker compose down && docker compose up -d` で反映）。

> ⚠️ `CS_SECRET_KEY` を紛失すると、登録済みのキーを復号できなくなり再登録が必要です。`CS_SECRET_KEY` が未設定だと Web からの登録時に「マスター鍵が未設定です」エラーになります。

---

## `.env` ファイルに記載する（CLI / シングルユーザー）

`.env` をコピーして使ってください。

```bash
cp .env.example .env
# .env を編集して各キーを設定
```

> ⚠️ `.env` は `.gitignore` 済みです。**API キーをリポジトリにコミットしないでください**。
> Docker 運用時は `.env` 変更後に `docker compose down && docker compose up -d` で再読み込みが必要です。

> 💡 `.env.example` に入っているサンプル値（`your_api_key_here` / `your_api_secret_here` / `your_etherscan_api_key_here` / `your_helius_api_key_here` / `your_aptos_api_key_here` など）は、**未設定として扱われます**。値を書き換えずに残しても「設定済み」とは判定されず、実際のキーで上書きするまでは未設定動作になります（CLI の取得・管理者設定画面のステータス表示ともに）。

---

## キー一覧（どれが必要か）

| 用途 | 環境変数 | 必須？ | 発行元 |
|---|---|---|---|
| Web からのキー暗号化 | `CS_SECRET_KEY` | Web からキー登録するなら必須 | `account gen-key` で生成 |
| EVM ウォレット取得 | `ETHERSCAN_API_KEY` | EVM ウォレットを使うなら（Web 登録なら不要） | Etherscan |
| Solana ウォレット取得 | `HELIUS_API_KEY` | Solana ウォレットを使うなら（Web 登録なら不要） | Helius |
| Aptos ウォレット取得 | `APTOS_API_KEY` | 任意（未設定でも同期できるがレート制限が厳しい） | Aptos Build |
| Bitcoin ウォレット取得 | `BITCOIN_ESPLORA_URL` | 不要（既定 mempool.space → blockstream.info の順。自前ノードに向けるときだけ、カンマ区切りで複数可） | — |
| bitFlyer API 取得 | `BITFLYER_API_KEY` / `BITFLYER_API_SECRET` | bitFlyer を使うなら（Web 登録なら不要） | bitFlyer |
| Bybit API 取得 | `BYBIT_API_KEY` / `BYBIT_API_SECRET` | Bybit を使うなら（Web 登録なら不要） | Bybit |
| GMOコイン API 取得 | `GMO_API_KEY` / `GMO_API_SECRET` | CLI で GMOコインを使うなら（Web 登録なら不要。自動同期には Web か `account add-api` での登録が必要） | GMOコイン |
| 価格取得の高速化 | `COINGECKO_API_KEY` | 任意（推奨） | CoinGecko |

> CSV インポートだけを使う場合は、API キーは不要です（CoinGecko キーも任意）。
> 取引所・ウォレットキーを Web 画面から登録する場合、`.env` に必要なのは `CS_SECRET_KEY` だけです。

---

## Etherscan V2 API キー（EVM ウォレット）

Ethereum / Arbitrum / Polygon / Base / Optimism などの EVM チェーンのウォレット取引履歴を、**1つのキー**で取得できます。

### 取得手順

1. [https://etherscan.io/register](https://etherscan.io/register) でアカウント登録（無料）
2. [https://etherscan.io/myapikey](https://etherscan.io/myapikey) で「Add」→ API キーを発行
3. `.env` に設定：

```ini
ETHERSCAN_API_KEY=ここに発行されたキー
```

### ⚠️ 無料プランの対応チェーン

Etherscan V2 の **無料プランでは一部チェーンが非対応**です。

| チェーン | 無料プラン |
|---|---|
| Ethereum | ✅ 対応 |
| Arbitrum | ✅ 対応 |
| Polygon | ✅ 対応 |
| Base | ❌ 有料プランが必要 |
| Optimism | ❌ 有料プランが必要 |

無料プランで Base / Optimism を含むウォレットを同期すると、この2チェーンは
`Free API access is not supported for this chain` を返します。キーが正しくても
必ず起きる制限なので、**対象外扱いとして同期結果には出しません**（毎回エラーが
出続けるのを避けるため）。対応チェーンのデータは通常どおり取得されます。
1件も取得できなかったときだけ、対象外のチェーンがあったことを結果に添えます。

一度「このプランでは読めない」と分かったチェーンは記録され、以降の同期では
呼び出しません（ウォレットの数だけ無駄な往復が積み上がるのを避けるため）。

**プランをアップグレードしたら**、管理者設定の「スキャン用 API キー」にある
**「対応チェーンを再確認」**を押してください。記録を捨てて、次の同期で全チェーンを
確認し直します（キーを保存し直した場合とアプリ再起動時も自動で捨てられます）。

> EVM ウォレットの同期は全 EVM チェーンを横断スキャンします。`Invalid API Key` が出る場合はキーの値が間違っているか未設定です。

### 同期に時間がかかる場合

Etherscan は初回（キャッシュ未ヒット）の応答が重く、Polygon で 30 秒近く
かかることがあります。タイムアウトしても最大3回まで自動で再試行します。

それでも一部のチェーンだけ失敗した場合は、他チェーンのデータを取り込んだ上で
同期結果に「⚠ 注意」として表示します。**そのチェーンの取引は欠けている**ため、
時間を置いて同期し直してください。

---

## Helius API キー（Solana ウォレット）

Solana ウォレットの取引履歴取得に使います。

### 取得手順

1. [https://dev.helius.xyz](https://dev.helius.xyz) でアカウント登録（無料枠あり）
2. ダッシュボードで API キーを発行
3. `.env` に設定：

```ini
HELIUS_API_KEY=ここに発行されたキー
```

> Solscan の無料プランは取引履歴 API が使えないため Helius を採用しています。

---

## Aptos API キー（Aptos ウォレット・任意）

Aptos ウォレットの取引履歴取得に使います。**このキーだけは任意**で、未設定でも Aptos Indexer は読めます。
ただし匿名アクセスは IP 単位のレート制限（40,000 CU / 300 秒）がかかり、履歴が多いウォレットは
同期の途中で 429 になります。日常的に使うなら設定してください。

### 取得手順

1. [https://geomi.dev](https://geomi.dev)（Aptos Build）でアカウント登録（無料）
2. アプリケーションを作成して API キーを発行
3. `.env` に設定：

```ini
APTOS_API_KEY=ここに発行されたキー
```

> Aptos の残高変動は Indexer の `fungible_asset_activities` から取得します。
> 旧 Coin (v1) と Fungible Asset (v2) が同じテーブルに統合されているため、
> APT も Aptos ネイティブ USDC も同じ経路で取得できます。
> フルノードの `/accounts/{addr}/transactions` は「送信した」取引しか返さず受取が漏れるため使いません。

### 同期がタイムアウトする場合

Indexer は 1 回の問い合わせを 10 秒で打ち切ります。取引が少ないウォレットでも応答が遅れることが
あるため、タイムアウト・接続断・サーバーエラーは最大3回まで自動で再試行します。それでも
失敗したときは台帳を変更せずにエラーを表示するので、時間をおいて同期し直してください。

---

## 取引所 API キー（bitFlyer / Bybit / GMOコイン）

取引所の残高・取引履歴を API で自動取得します。**必ず読み取り専用権限のみ**を付与してください。

### 🔐 セキュリティ要件（厳守）

- **出金・送付・注文の権限は絶対に付与しないこと**
- bitFlyer：「資産残高を見る」「取引履歴を見る」**のみ**を付与
- Bybit：Wallet（参照）/ Trade（参照）のみ。Withdraw / Transfer は付与しない
- GMOコイン：下に挙げる参照系の機能のみ。注文・口座振替・暗号資産の送付依頼は付与しない

### bitFlyer

1. bitFlyer の [API キー発行ページ](https://lightning.bitflyer.com/developer) でキーを発行（権限は参照系のみ）
2. `.env` に設定：

```ini
BITFLYER_API_KEY=your_api_key
BITFLYER_API_SECRET=your_api_secret
```

### Bybit

1. Bybit の API 管理画面で読み取り専用キーを発行
2. `.env` に設定：

```ini
BYBIT_API_KEY=your_api_key
BYBIT_API_SECRET=your_api_secret
```

> Bybit の API は直近の履歴しか返さない（約定は 7 日、入出金は 30 日）。
> 過去の取引は CSV（取引所 `bybit`）で取り込む。手順は README の「Bybit の取り込み方」を参照。

### GMOコイン

1. GMOコインの会員ページで API キーを作成し、次の機能だけを許可する
   （名前は [API ドキュメント](https://api.coin.z.com/docs/)の見出し）
   - 資産残高を取得
   - 最新の約定一覧 / 約定情報取得
   - 日本円の入金履歴の取得 / 日本円の出金履歴の取得
   - 暗号資産の預入履歴の取得 / 暗号資産の送付履歴の取得
   - 取引所のレバレッジ手数料・取引手数料返金履歴の取得
2. Web の「インポート」→「取引所 API」で、取引レポート CSV と同じソースIDを付けて登録する

IP 制限を使う場合は、サーバーが外へ出るときの IP アドレスを登録する。
CLI で 1 回だけ取るなら `.env` に設定してもよい（この場合は自動同期の対象にならない）：

```ini
GMO_API_KEY=your_api_key
GMO_API_SECRET=your_api_secret
```

> GMOコインの約定（売買）の API は直近 1 日分しか返さない。過去の取引は CSV（取引所 `gmo`）で取り込む。
> 手順は README の「GMOコインの取り込み方」を参照。

### キーを暗号化保存する場合（任意）

`.env` に平文で置く代わりに、口座ごとに暗号化して保存できます。

```bash
# マスター鍵を生成して .env の CS_SECRET_KEY に設定
crypto-summary account gen-key

# 口座を登録（キーは暗号化されて <db名>.secrets.json に保存される）
crypto-summary account add-api --exchange bybit --source-id mybybit \
    --api-key xxx --api-secret yyy

# 取得
crypto-summary fetch --source-id mybybit
```

---

## CoinGecko Demo API キー（任意・高速化）

価格・推移グラフの取得に使う CoinGecko のレート制限を緩和します（30 req/分）。**未設定でも動作します**が、設定すると 429 エラーが出にくくなり高速化します。読み取り専用です。

### 取得手順

1. [https://www.coingecko.com/en/api/pricing](https://www.coingecko.com/en/api/pricing) で「Demo」プランに登録（無料）
2. API キーを発行
3. `.env` に設定：

```ini
COINGECKO_API_KEY=CG-xxxxxxxxxxxx
```

---

## 設定後の確認

```bash
# EVM ウォレットを取得してみる（CLI）
crypto-summary fetch-wallet --chain arbitrum --wallet 0xABC...123

# 取引所を取得してみる（CLI）
crypto-summary fetch --exchange bitflyer
```

Web UI の場合は、各口座・ウォレットの「同期」ボタンから取得できます。
`Invalid API Key` が出る場合は、対応する環境変数が `.env` に正しく設定されているか、
Docker なら `down → up` で再読み込みしたかを確認してください。
