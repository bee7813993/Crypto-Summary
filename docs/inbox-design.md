# 取り込みフォルダ（inbox）設計

> 状態: 実装済み。§9 の論点はすべて推奨案で決定した。
>
> もとは PBR Lending クローラー専用だった「フォルダに置かれたファイルを取り込む」
> 仕組みを、任意の取引所の取引履歴ファイルに使える形へ一般化したもの。クローラー連携
> そのもの（フォルダ単位の取り込み、`PBR_CRAWL_DIR`、`sync-pbr`）は、PBR Lending が
> 公式の取引履歴を書き出せるようになったため廃止した。
>
> 実装の対応: `core/inbox.py`（走査・意味論・ポーラ・入口名）、`core/importer.py`
> （アップロードと共通の取り込み本体）、`web/app.py` の `/api/inbox/*`、
> CLI `crypto-summary inbox`、インポート画面の「取り込みフォルダ」カード。

## 1. 目的

**特定のフォルダに取引履歴ファイルが置かれると、対応する取引所として台帳に反映される**
ようにする。置く手段は問わない（Syncthing / rsync / Dropbox / SMB / 手コピー /
自作スクリプトの書き出し先）。Web のアップロード画面でできることは、ファイルを
置くだけで同じ結果になる。

## 2. 全体像

```
  手元の機械                         サーバー（Crypto-Summary）
 ┌─────────────────┐   Syncthing    ┌──────────────────────────────────────┐
 │ 取引所からDL    │   rsync など   │ IMPORT_DIR（例 /data/inbox）          │
 │ 自作スクリプト  │ ─────────────▶ │   bybit/        2025-01.csv …        │
 └─────────────────┘                │   gmo/          取引履歴.csv         │
                                    │   pbr/          lending_history….csv │
                                    │   nexo_auto/    main/  *.csv         │
                                    └──────────────┬───────────────────────┘
                                                   │ 30 秒ごとに走査（stat のみ）
                                                   ▼
                                    ┌──────────────────────────────────────┐
                                    │ inbox スキャナ                         │
                                    │  新規 → 取り込み（1 ファイル = 1 バッチ）│
                                    │  更新 → 旧バッチ削除 → 取り込み直し     │
                                    │  同一 → 何もしない                      │
                                    │  消失 → データは残す（画面で知らせる）   │
                                    └──────────────┬───────────────────────┘
                                                   ▼
                                       台帳（ledger.db）＋ inbox_files 表
```

## 3. フォルダの規約

### 3.1 配置

```
IMPORT_DIR/
  <exchange>/                 ← EXCHANGE_SOURCES のキー（bybit, gmo, pbr, nexo_auto, universal …）
    *.csv / *.json            ← source_id = <exchange>
    <account>/                ← 同じ取引所の別口座。source_id = <account>
      *.csv
```

- `<exchange>` は Web のアップロード画面で選ぶ取引所と同じキー。未知の名前の
  フォルダは取り込まず、画面に「対応するキー一覧」と一緒に表示する
- 1 段下の `<account>/` は任意。Web のアップロードで「ソース ID」に入れる名前と
  同じ意味（省略時は取引所名）。既存の運用で `bybit_sub` のように付けている
  利用者はその名前のフォルダを切ればよい
- ルート直下のファイルは取り込まない（どの取引所か決められないため）。
  将来、ヘッダーから形式を推定する `_auto/` を足す余地は残す（§10）

### 3.2 マルチユーザー

`DATA_DIR` 運用（Google ログイン）では台帳が利用者ごとに分かれるので、
フォルダも利用者ごとに分ける。

```
IMPORT_DIR/
  <inbox-name>/               ← 利用者ごとの入口
    <exchange>/ …
```

- `<inbox-name>` は利用者が設定画面で決める短い名前（英数字と `-_`）。
  既定値はメールのローカル部から生成する。`google_sub` は数字の羅列で
  フォルダ名に向かない
- 名前 → 利用者（db ファイル）の対応は `_system.db` に保存する（管理者が一覧できる）
- シングルユーザー運用（`DB_PATH`）では `IMPORT_DIR/<exchange>/` を直接使う

### 3.3 無視するもの

- 先頭が `.` のファイル・ディレクトリ（`.stfolder` `.stversions` `.syncthing.*.tmp` `.DS_Store`）
- `*.tmp` `*.part` `*.crdownload`
- シンボリックリンク（ルートの外を指せるため）
- 既定で 50 MB を超えるファイル（取引所 CSV の常識的な上限。超過は「大きすぎる」として表示）
- 更新から 30 秒以内のファイル（書き込み途中・同期途中。`SETTLE_SECONDS`）

## 4. 取り込みの意味論

### 4.1 ファイル単位

**1 ファイル = 1 インポートバッチ。** ファイルの同一性は
「相対パス」+「内容の SHA-256」で見る。

| 状況 | 動作 |
|---|---|
| 新しいパス | 取り込み。`import_batches` に `filename = 相対パス` で記録 |
| 同じパス・同じハッシュ | 何もしない（毎回の走査はコストゼロに近い） |
| 同じパス・違うハッシュ | **そのファイルの旧バッチを削除してから取り込み直す**（ファイル粒度の洗い替え）。取引所が同じ期間を再出力して訂正した場合に、置き換えるだけで反映される |
| パスが消えた | **台帳のデータは残す**（既定）。画面に「ファイルは無くなったが取引は残っている」と出し、バッチ削除ボタンを添える |
| 別名にリネーム | 旧パスは「消えた」扱い、新パスは新規取り込み。取引 ID は内容から決まるので二重にはならず、1 つの取引が 2 バッチに紐付くだけ（既存の `batch_txs` の仕組み） |

「消えたら消す」（ミラー）モードは意図せぬ削除の事故が大きいので既定にしない。
必要なら取引所フォルダ単位の設定として後から足す。

取り込み処理そのものは Web のアップロード（`_import_csv`）と **同じ関数** を通す。
`load()` → `reconcile()` → `upsert_many()` → `record_import_batch()`。
エラーメッセージ（列が足りない、形式を識別できない等）もそのまま流用する。

### 4.2 順序と同時実行

- 1 回の走査で複数ファイルを取り込むときは「取引所 → 更新時刻 → 名前」の順。
  `summ`（取引レポートで他の期間を置き換える）は最後に回す
- 同じ台帳に対する取り込みはプロセス内ロックで直列化する。Web アップロードと
  走査が重なっても順に処理される
- CLI とサーバーが同時に走った場合は SQLite のロック待ち（busy_timeout）に任せる

## 5. 起動のさせ方

| 経路 | 役割 |
|---|---|
| **サーバー内のポーラ**（既定 30 秒間隔） | 「置けば反映される」の本体。`stat` だけで変化を見るので軽い。`INBOX_POLL_SECONDS=0` で無効化 |
| 画面の「今すぐ確認」 | 待たずに走査する。結果はその場で表示 |
| CLI `crypto-summary inbox sync` | cron や手動用。`--watch` で常駐、`--dry-run` で予定だけ表示 |
| 画面を開いたとき | ポーラ無効の構成（`INBOX_POLL_SECONDS=0`）のための保険として 1 回だけ走査を蹴る |

inotify / watchdog は使わない。Docker のボリュームや同期ツールの書き込みでは
イベントが届かないことがあり、ポーリングの方が確実で、コストも十分小さい。

uvicorn を複数ワーカーで動かす構成に備え、ポーラは `.inbox.lock` のファイルロックで
1 プロセスだけが走るようにする（置き場所は §9）。

## 6. 状態の持ち方

利用者の台帳 DB に表を 1 つ足す。

```sql
CREATE TABLE IF NOT EXISTS inbox_files (
    path         TEXT PRIMARY KEY,   -- IMPORT_DIR（利用者の入口）からの相対パス
    exchange     TEXT NOT NULL,
    source       TEXT NOT NULL,      -- source_id
    sha256       TEXT,
    size         INTEGER,
    mtime        TEXT,
    status       TEXT NOT NULL,      -- imported | error | unsupported | too_large | missing | pending
    message      TEXT,               -- エラー理由（利用者向けの文）
    batch_id     TEXT,               -- import_batches.id（取り込めたとき）
    first_seen   TEXT NOT NULL,
    imported_at  TEXT,
    result_json  TEXT                -- parsed / imported / skipped / skip_reasons / warnings
);
```

- `import_batches` に `origin TEXT`（`upload` / `inbox`）を足す。既存 DB には
  起動時に `ALTER TABLE` で補う（値が無ければ `upload`）
- `status = error` のファイルは **内容が変わるまで再試行しない**（毎回同じ失敗を
  繰り返してログを埋めない）。画面の「再試行」で明示的にやり直せる

## 7. 画面と API

### 7.1 画面（インポート画面）

- 冒頭に「あなたの取り込みフォルダ: `/data/inbox/<inbox-name>/`」と、
  取引所キーの一覧（フォルダ名として使える名前）
- ファイル一覧: パス / 取引所 / ソース ID / 状態 / 取引数 / 最終取り込み。
  状態ごとの操作: エラー → 再試行、消失 → このファイルのデータを削除、
  取り込み済み → バッチ（取り込み履歴）へのリンク
- 「今すぐ確認」ボタン
- Syncthing のペアリング欄（§8）

### 7.2 API

| | |
|---|---|
| `GET  /api/inbox/status` | 入口のパス、走査の最終時刻、ファイル一覧（`inbox_files`） |
| `POST /api/inbox/sync` | 今すぐ走査。`{"dry_run": true}` で予定だけ |
| `POST /api/inbox/files/retry` | `{"path": …}` エラーのファイルをやり直す |
| `POST /api/inbox/files/forget` | `{"path": …}` そのファイル由来の取引を削除する |
| `PUT  /api/inbox/name` | マルチユーザーの `<inbox-name>` を設定（重複チェック） |
| 管理者: `GET /api/admin/inbox` | 全利用者の入口名と最終走査 |

### 7.3 CLI

```
crypto-summary inbox status
crypto-summary inbox sync [--dir DIR] [--dry-run] [--retry PATH] [--watch]
crypto-summary inbox forget PATH        # 行とバッチを削除
```

## 8. ファイル同期（Syncthing）

| 項目 | 値 |
|---|---|
| 受信側フォルダ | `IMPORT_DIR`（マルチユーザーでは `IMPORT_DIR/<inbox-name>`） |
| フォルダ ID | `crypto-summary-inbox`（マルチユーザーは `cs-inbox-<inbox-name>`） |
| 種別 | 受信のみ |
| 除外設定 | 送信側が自分で決める。受信側は無指定 |

相手の登録の仕様は [`syncthing-pairing.md`](./syncthing-pairing.md)。

## 9. 決定事項

| 論点 | 決定 | 退けた案 |
|---|---|---|
| 別口座の表し方 | `<exchange>/<account>/` の入れ子 | `<exchange>.<account>/` のような 1 階層 |
| ファイル消失時 | データは残す。消すのは別操作（「データを削除」/ `inbox forget`） | ミラー（消す） |
| 起動 | サーバー内ポーラ 30 秒（`INBOX_POLL_SECONDS`、0 で無効） | 画面を開いたときだけ |
| マルチユーザーの入口名 | 利用者が決める短い名前（既定はメールのローカル部） | `google_sub` をそのまま |
| 更新ファイルの扱い | 旧バッチを消して入れ直す | 追記のみ |

実装で足した細則:

- 取り込み履歴からバッチを消された（利用者の削除）ファイルは、内容が同じ限り
  入れ直さない（`status = deleted`）。入れ直すのは「再取り込み」/ `--retry` のとき
- ポーラのロックファイルは受信専用の同期フォルダを汚さないよう `DATA_DIR`
  （シングルユーザーは台帳と同じディレクトリ）の `.inbox.lock` に置く

## 10. 今後の余地（任意）

- `_auto/` フォルダ: ヘッダーから形式を推定（`nexo_auto` / `pbr` / Bybit の
  `_detect_kind` に相当する判定を登録簿にまとめる）
- `.zip` の展開（取引所のエクスポートが zip で来る場合）
- ミラーモード（ファイル消失でバッチも消す）の取引所別設定

## 11. 安全性

- フォルダの中身は外部から届く **信頼できない入力** として扱う。パーサは既存どおり
  例外を捕まえて利用者向けの文にする。サイズ上限とシンボリックリンク不追従で
  メモリ枯渇とルート外読み出しを防ぐ
- 取り込みは「置かれたら入る」ので、**削除は自動で行わない**（§4.1）。消すのは
  常に利用者の操作（バッチ削除・`inbox forget`）
- 受信側 Syncthing のフォルダは受信のみ。アプリは `IMPORT_DIR` に書かない
