# クラウドへの配備

アプリ (Crypto-Summary) をクラウドのコンテナサービスで動かし、手元でダウンロードした
取引履歴をファイル同期で取り込みフォルダへ運ぶ構成の手順。

## 手元の Linux サーバーで試す

クラウドへ出す前に、同じ構成を手元の Linux サーバーで確かめられる。

### ログインをどうするか

`DATA_DIR` の有無でモードが決まる。

| 設定 | モード | 向き |
|---|---|---|
| `DATA_DIR=/data` | マルチユーザー（Google ログイン） | 本番 |
| `DATA_DIR=`（空） | シングルユーザー（ログイン無し） | LAN でのお試し |

**LAN の http では Google ログインは使えない。** Google は localhost 以外の
リダイレクト URI に http を認めないため、`http://192.168.x.x:8000` を登録できない。
お試しはシングルユーザーで行う。その場合アプリは **LAN 上の誰でも開ける**ので、
信頼できるネットワークに限ること。

### 手順

リポジトリを Linux サーバーへ置き（git clone なり rsync なり）、`.env` を作る。

```bash
BASE_URL=http://192.168.1.50:8000        # サーバーの LAN アドレス
DATA_DIR=                                 # 空 = ログイン無し
SYNCTHING_API_KEY=<openssl rand -hex 24 で生成>
```

起動:

```bash
docker compose -f docker-compose.cloud.yml up -d --build
```

`http://192.168.1.50:8000` を開き、インポート画面の「取り込みフォルダ」カードにある
「ファイル同期の相手を登録（Syncthing）」でこのサーバーのデバイス ID を確認する。
送る側の Syncthing に登録すると、この画面に承認待ちが出る
（[ファイル同期](#ファイル同期syncthing)）。

### 開けておくポート

| ポート | 用途 |
|---|---|
| 8000/tcp | アプリの画面 |
| 22000/tcp・22000/udp | Syncthing の同期 |
| 21027/udp | Syncthing のローカル探索（同一 LAN なら相手を自動で見つける） |

同一 LAN なら 21027 のおかげで相手を自動発見するので、外部リレーを経由しない。

### 既存の台帳を持っていく場合

シングルユーザーモードの DB は `/data/ledger.db`。手元の台帳を使いたいなら
ボリュームへコピーする。

```bash
docker compose -f docker-compose.cloud.yml cp <手元の.db> app:/data/ledger.db
docker compose -f docker-compose.cloud.yml restart app
```

空のまま始めて、同期で届いたファイルが取り込まれるかを見るだけでも、
経路の確認としては十分。

## 配備先の選び方

台帳は SQLite (WAL) なので、**永続ブロックボリュームが付くサービス**を選ぶ。

| 種別 | 例 | 可否 |
|---|---|---|
| ブロックボリュームが付く | Fly.io / Render / Railway / 小さな VM | そのまま動く |
| ファイルシステムが揮発 | Cloud Run / App Runner | 不可（外部 DB への移行が必要） |
| ネットワークストレージ | EFS / Azure Files | 非推奨（SQLite のロックが不安定） |

**インスタンスは 1 台に固定する。** SQLite は複数プロセスからの同時書き込みを
前提にしていない。水平スケールさせない設定にすること。

## 環境変数

```bash
BASE_URL=https://cs.example.com        # 必須。カンマ区切りで複数可（下記「リバースプロキシ」参照）
CS_ROOT_PATH=                          # 任意。サブパス配信の接頭辞。通常は BASE_URL のパスから自動決定
DATA_DIR=/data                         # 必須。ボリュームのマウント先
GOOGLE_CLIENT_ID=...                   # ログインに必要
GOOGLE_CLIENT_SECRET=...
ADMIN_EMAILS=you@example.com
CS_SECRET_KEY=...                      # API キーの暗号化マスター鍵
IMPORT_DIR=/data/inbox                 # 取り込みフォルダ（ファイル同期の宛先）
COINGECKO_API_KEY=                     # 任意
SECRET_KEY=                            # 任意（未設定なら自動生成して永続化）
```

Google Cloud Console 側で、`BASE_URL` に挙げた**各入口**の `/auth/callback` を
リダイレクト URI として登録しておくこと。

秘密情報 (`GOOGLE_CLIENT_SECRET` / `CS_SECRET_KEY`) は配備先のシークレット管理へ。
`.env` をイメージやリポジトリに含めないこと。

## 起動

```bash
docker compose -f docker-compose.cloud.yml up -d --build
```

ヘルスチェックは `GET /api/health`（認証不要、`{"status":"ok"}` を返す）。

## リバースプロキシの配下に置く（Nginx Proxy Manager 等）

サブドメイン（`https://cs.example.com`）でもサブパス
（`https://example.com/crypto/`）でも動く。TLS はプロキシ側で終端して構わない。

- 公開 URL を `BASE_URL` に書く。**カンマ区切りで複数書ける**ので、ループバックと
  公開 URL を並べておけば、設定を変えずにどちらの入口からもログインできる:

  ```bash
  BASE_URL=https://example.com/crypto,http://localhost:8000
  ```

- リダイレクト URI は「今開いている入口」から組み立てられる。`BASE_URL` に
  挙げた各入口の `/auth/callback` を Google に登録しておけばそれだけで足りる。
  一覧に無い Host で来たリクエストは先頭エントリへ倒す（Host ヘッダ詐称対策）。
- TLS 終端の内側ではリクエストが平文 http に見えるが、ホスト:ポートが一致する
  エントリが https で登録してあればそちらのスキームが使われる。
  登録 URL に既定ポート（`:443` / `:80`）は書かないこと（文字列で照合するため）。
- **サブパスで公開する場合は、プロキシで接頭辞を落とさずそのまま転送すること。**
  nginx なら `proxy_pass http://crypto-summary:8000;`（末尾スラッシュなし）。
  Nginx Proxy Manager なら Custom Location に `/crypto` を作り、Forward
  Hostname/IP とポートだけを書く（Forward 先にパスを書かない）。接頭辞を
  落とすと StaticFiles のマウントが一致せず、静的ファイルが 404 になる
  （Starlette 1.3 で実測）。Host ヘッダもそのまま転送すること（NPM は既定で転送）。
- 接頭辞は `BASE_URL` 先頭エントリのパス部分から自動で決まる。`CS_ROOT_PATH` で
  明示もできる（空は「自動」、`/` は「ルート配信を強制」）。
- 反映タイミング: `BASE_URL` の変更はリダイレクト URI には即時反映されるが、
  接頭辞（root_path）と Cookie の Secure は起動時に固定されるため**要再起動**。
- `BASE_URL` は 1 か所で管理する（env か初回セットアップ画面のどちらか）。
  env で渡していると、管理画面から変更しても再起動時に env の値へ戻る。
- http のエントリが 1 つでもあるとセッション Cookie の Secure は付かない
  （そのエントリでログインできなくなるため）。全入口を https にすれば付く。
- セッション Cookie 名は `cs_session`。同一ドメインのサブパスに
  Asset Summary（`session`…既定名）と並べても取り合いにならない。

## ファイル同期（Syncthing）

手元の機械でダウンロードした取引履歴を、取り込みフォルダ（`IMPORT_DIR`）へ届ける。
同期の手段は問わない（Syncthing / rsync / rclone など）。画面からアップロードする
だけなら不要。

| | 場所 | 種別 |
|---|---|---|
| 送信側 | 手元の任意のフォルダ。中に `<取引所>/` を切ってファイルを置く | 送信のみ |
| 受信側 | `<IMPORT_DIR>`（マルチユーザーでは `<IMPORT_DIR>/<入口名>`） | 受信のみ |

フォルダの規約と取り込みの動作は [`inbox-design.md`](./inbox-design.md) を参照。

### 画面から相手を登録する

`SYNCTHING_URL` と `SYNCTHING_API_KEY` を設定すると、インポート画面の
「取り込みフォルダ」カードに「ファイル同期の相手を登録」が出る（サーバー全体の設定なので
管理者のみ）。

1. 送る側の Syncthing で、送信するフォルダを作る。フォルダ ID は受信側と同じ値にする
   （シングルユーザーは `crypto-summary-inbox`、マルチユーザーは `cs-inbox-<入口名>`）
2. 送る側にこのサーバーのデバイス ID を登録し、そのフォルダを共有する
3. アプリの画面に「承認待ち」として出るので「承認」を押す

受信側のフォルダのパスと種別はアプリが自動で設定する。詳細は
[`syncthing-pairing.md`](./syncthing-pairing.md) を参照。

`docker-compose.cloud.yml` には同じボリュームを見る Syncthing サイドカーを
入れてある。`SYNCTHING_API_KEY` を `.env` で渡すこと（このキーは Syncthing
全体を操作できるので、手元の個人 Syncthing のものは使わず、サイドカー専用に
生成する）。同期の待受は 22000/tcp・22000/udp。GUI(8384) は公開しない。

コンテナ内へ直接同期できない配備先（Fly.io / Render など）では、
同期クライアントをサイドカーとして同じボリュームに載せるか、ホスト側の
ボリューム実体へ同期する。ボリュームの実体に触れない配備先では、
rclone などでオブジェクトストレージ経由にするか、手元から
`docker cp` / `fly ssh sftp` 相当で置く。

### 動作

**片方向で十分。** アプリはこのディレクトリを読むだけで、書き込まない。

**書き込み途中は読まない。** 更新から 30 秒間は取り込みを見送る。サーバーは
`INBOX_POLL_SECONDS`（既定 30 秒）ごとに確認するので、画面を開かなくても取り込まれる。
到着と取り込みの状態は「取り込みフォルダ」カードの一覧に出る。

## バックアップ

`/data` ボリュームだけ取ればよい。中身は台帳 (`*.db`)、口座グループ・表示設定・
暗号化された API キー (`*.json`)、セッション鍵 (`_session_key`)。

`CS_SECRET_KEY` を失うと登録済み API キーを復号できなくなる。ボリュームとは
別に控えておくこと。
