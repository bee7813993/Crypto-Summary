from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .models import CanonicalTx, TxType

_SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    id             TEXT PRIMARY KEY,
    source         TEXT NOT NULL,
    timestamp      TEXT NOT NULL,
    type           TEXT NOT NULL,
    received_asset TEXT,
    received_amount TEXT,
    sent_asset     TEXT,
    sent_amount    TEXT,
    fee_asset      TEXT,
    fee_amount     TEXT,
    label          TEXT,
    tx_hash        TEXT,
    raw            TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cursors (
    source   TEXT PRIMARY KEY,
    last_ts  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exports (
    tx_id       TEXT NOT NULL,
    sink        TEXT NOT NULL,
    exported_at TEXT NOT NULL,
    PRIMARY KEY (tx_id, sink)
);
CREATE TABLE IF NOT EXISTS import_batches (
    id          TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    exchange    TEXT NOT NULL,
    filename    TEXT,
    imported_at TEXT NOT NULL,
    tx_count    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS batch_txs (
    batch_id TEXT NOT NULL,
    tx_id    TEXT NOT NULL,
    PRIMARY KEY (batch_id, tx_id)
);
CREATE TABLE IF NOT EXISTS inbox_files (
    path         TEXT PRIMARY KEY,
    exchange     TEXT NOT NULL,
    source       TEXT NOT NULL,
    sha256       TEXT,
    size         INTEGER,
    mtime        TEXT,
    status       TEXT NOT NULL,
    message      TEXT,
    batch_id     TEXT,
    first_seen   TEXT NOT NULL,
    imported_at  TEXT,
    result_json  TEXT
);
-- 集計から外した取引（取引所が却下した出金など）。transactions からは消し、
-- 元の行（tx: transactions の列を JSON で）と、外した理由・照合に使った原本の
-- 情報（evidence: JSON）をここに残す。ここにある id は upsert / replace_windows
-- で台帳に戻らない。
CREATE TABLE IF NOT EXISTS excluded_transactions (
    id          TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    excluded_at TEXT NOT NULL,
    reason      TEXT NOT NULL,
    evidence    TEXT NOT NULL,
    tx          TEXT NOT NULL
);
-- AI エージェント（MCP）が台帳を変えた記録。いつ（at）・誰が（actor_id: "mcp:<トークン
-- ID>"、actor: そのときのトークンの名前）・何を（action, tx_id）・どう変えたか
-- （detail: JSON。変更前後の取引、外した理由、同期の結果など）を残す。
CREATE TABLE IF NOT EXISTS change_log (
    seq      INTEGER PRIMARY KEY AUTOINCREMENT,
    at       TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    actor    TEXT NOT NULL,
    action   TEXT NOT NULL,
    tx_id    TEXT,
    detail   TEXT NOT NULL
);
"""

# 後から足した列。既存の DB には CREATE TABLE IF NOT EXISTS では入らないので、
# 起動時に無ければ ALTER TABLE で補う（列名 → 追加 SQL）。
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    # import_batches.origin: どこから来た取り込みか（upload = 画面のアップロード /
    # inbox = 取り込みフォルダ / sync = クローラー同期など）。既存行は upload とみなす。
    ("import_batches", "origin",
     "ALTER TABLE import_batches ADD COLUMN origin TEXT NOT NULL DEFAULT 'upload'"),
)

# UI から残高・集計への算入を切り替えられるラベル。
# 取引自体は常に台帳へ記録し、表示側で含める／含めないを選ぶ。
TOGGLEABLE_LABELS: dict[str, str] = {
    # PBR Lending 新システムの日次利息付与。受取時点で所得とみなすかは
    # 利用者の判断に委ねるため、残高・エクスポートから外せるようにしている。
    "daily_interest": "PBR Lending 日次利息",
}

_COLS = [
    "id", "source", "timestamp", "type",
    "received_asset", "received_amount",
    "sent_asset", "sent_amount",
    "fee_asset", "fee_amount",
    "label", "tx_hash", "raw", "created_at",
]


class Ledger:
    def __init__(self, db_path: str | Path = "ledger.db"):
        self.db_path = Path(db_path)
        # timeout: 書き込みロック待ちの最大秒数（既定 5s では大きなCSV取込中の
        # 読み取りが "database is locked" になりやすい）。
        self._conn = sqlite3.connect(str(self.db_path), timeout=30)
        # WAL: 書き込み中でも読み取りを並行可能にする。Web UI で取込中に
        # 別画面へ移動しても読み取りクエリが 500 にならないようにする。
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """後から足した列を既存 DB に補う（冪等）。"""
        for table, column, sql in _MIGRATIONS:
            cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self._conn.execute(sql)

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def upsert(self, tx: CanonicalTx) -> bool:
        """取引を書き込む。集計から外した取引（excluded_transactions）なら書かずに False。"""
        # 外した取引は、同じ CSV の取り込み直しや再同期でも戻さない
        if self._conn.execute(
            "SELECT 1 FROM excluded_transactions WHERE id=?", (tx.id,)
        ).fetchone():
            return False
        # 衝突時は timestamp / label / tx_hash も上書きする。ソース側の分類変更や
        # 日時の解釈の修正（例: bitFlyer CSV の JST→UTC）は id を変えないため、
        # ここで上書きしないと再取り込み・再同期しても既存行に反映されない。
        # timestamp や label を UI から編集する経路は無いので利用者の編集を壊す
        # 心配は無い（手動追加行は id の manual: 接頭辞で識別しており label には
        # 依存しない）。
        self._conn.execute(
            """
            INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                timestamp       = excluded.timestamp,
                type            = excluded.type,
                received_asset  = excluded.received_asset,
                received_amount = excluded.received_amount,
                sent_asset      = excluded.sent_asset,
                sent_amount     = excluded.sent_amount,
                fee_asset       = excluded.fee_asset,
                fee_amount      = excluded.fee_amount,
                label           = excluded.label,
                tx_hash         = excluded.tx_hash,
                raw             = excluded.raw
            """,
            (
                tx.id, tx.source, tx.timestamp.isoformat(), tx.type.value,
                tx.received_asset,
                str(tx.received_amount) if tx.received_amount is not None else None,
                tx.sent_asset,
                str(tx.sent_amount) if tx.sent_amount is not None else None,
                tx.fee_asset,
                str(tx.fee_amount) if tx.fee_amount is not None else None,
                tx.label, tx.tx_hash,
                json.dumps(tx.raw, default=str),
                datetime.utcnow().isoformat(),
            ),
        )
        self._conn.commit()
        return True

    def upsert_many(self, txs: list[CanonicalTx]) -> int:
        """書き込んだ件数を返す（集計から外した取引は書かないので数えない）。"""
        return sum(1 for tx in txs if self.upsert(tx))

    def set_cursor(self, source: str, ts: datetime) -> None:
        self._conn.execute(
            "INSERT INTO cursors VALUES (?,?) ON CONFLICT(source) DO UPDATE SET last_ts=excluded.last_ts",
            (source, ts.isoformat()),
        )
        self._conn.commit()

    def clear(self, source: str | None = None) -> int:
        """トランザクションを削除する。source指定時はそのソースのみ。

        削除した件数を返す。cursors / exports / import_batches も併せて削除する。
        """
        if source:
            n = self.count(source)
            # exports は transactions を参照するサブクエリで消すため先に実行する
            self._conn.execute(
                "DELETE FROM exports WHERE tx_id IN "
                "(SELECT id FROM transactions WHERE source=?)", (source,)
            )
            self._conn.execute("DELETE FROM transactions WHERE source=?", (source,))
            self._conn.execute("DELETE FROM cursors WHERE source=?", (source,))
            # このソースのバッチに含まれる tx_id 紐付けを削除し、
            # 孤立した import_batches レコードも合わせて消す
            self._conn.execute(
                "DELETE FROM batch_txs WHERE batch_id IN "
                "(SELECT id FROM import_batches WHERE source=?)", (source,)
            )
            self._conn.execute(
                "DELETE FROM import_batches WHERE source=?", (source,)
            )
        else:
            n = self.count()
            self._conn.execute("DELETE FROM exports")
            self._conn.execute("DELETE FROM transactions")
            self._conn.execute("DELETE FROM cursors")
            self._conn.execute("DELETE FROM batch_txs")
            self._conn.execute("DELETE FROM import_batches")
        self._conn.commit()
        return n

    def delete_by_id(self, tx_id: str) -> bool:
        """指定したIDのトランザクションを1件削除する。削除できた場合 True を返す。"""
        cur = self._conn.execute(
            "DELETE FROM transactions WHERE id=?", (tx_id,)
        )
        self._conn.execute(
            "DELETE FROM exports WHERE tx_id=?", (tx_id,)
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # 集計から外す（照合記録つき）
    # ------------------------------------------------------------------

    def exclude_transaction(
        self, tx_id: str, reason: str, evidence: dict,
    ) -> dict | None:
        """取引を集計から外し、照合記録を残す。対象が台帳に無ければ None。

        transactions から行を消すので、残高・資産推移・エクスポートなど台帳を読む
        すべての集計から外れる。元の行は外した理由・照合に使った原本の情報
        （evidence）と一緒に excluded_transactions に移す。以後、同じ id の取引は
        upsert / replace_windows で台帳に戻らない。restore_excluded() で戻せる。
        """
        row = self._conn.execute(
            "SELECT * FROM transactions WHERE id=?", (tx_id,)
        ).fetchone()
        if row is None:
            return None
        record = {
            "id": tx_id,
            "source": row[_COLS.index("source")],
            "excluded_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
            "evidence": evidence,
            "tx": dict(zip(_COLS, row)),
        }
        try:
            self._conn.execute(
                "INSERT INTO excluded_transactions "
                "(id, source, excluded_at, reason, evidence, tx) VALUES (?,?,?,?,?,?)",
                (
                    record["id"], record["source"], record["excluded_at"], reason,
                    json.dumps(evidence, ensure_ascii=False, default=str),
                    json.dumps(record["tx"], ensure_ascii=False),
                ),
            )
            self._conn.execute("DELETE FROM transactions WHERE id=?", (tx_id,))
            self._conn.execute("DELETE FROM exports WHERE tx_id=?", (tx_id,))
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return record

    def record_excluded(self, tx: CanonicalTx, reason: str, evidence: dict) -> str:
        """取引を「集計から外した取引」として記録する。結果を文字列で返す。

        - "moved": 台帳にあった行を exclude_transaction() と同じく照合記録つきで外した
          （外す前の記録として残るのは台帳にあった行）
        - "recorded": 台帳に無かったので、照合記録だけを残した（tx の内容を外す前の
          記録として残す）
        - "already": 既に外してあるので何もしない（理由・照合の情報も書き換えない）

        どの場合も、以後同じ id の取引は upsert / replace_windows で台帳に戻らない。
        取り込み時点で集計に入れないと分かっている取引（別のアドレスが負担した
        ガス代など）を、照合できる形で残すのに使う。
        """
        if self._conn.execute(
            "SELECT 1 FROM excluded_transactions WHERE id=?", (tx.id,)
        ).fetchone():
            return "already"
        if self.exclude_transaction(tx.id, reason, evidence) is not None:
            return "moved"
        now = datetime.now(timezone.utc)
        row = {
            "id": tx.id, "source": tx.source,
            "timestamp": tx.timestamp.isoformat(), "type": tx.type.value,
            "received_asset": tx.received_asset,
            "received_amount": (
                str(tx.received_amount) if tx.received_amount is not None else None),
            "sent_asset": tx.sent_asset,
            "sent_amount": str(tx.sent_amount) if tx.sent_amount is not None else None,
            "fee_asset": tx.fee_asset,
            "fee_amount": str(tx.fee_amount) if tx.fee_amount is not None else None,
            "label": tx.label, "tx_hash": tx.tx_hash,
            "raw": json.dumps(tx.raw, default=str),
            "created_at": now.replace(tzinfo=None).isoformat(),
        }
        self._conn.execute(
            "INSERT INTO excluded_transactions "
            "(id, source, excluded_at, reason, evidence, tx) VALUES (?,?,?,?,?,?)",
            (
                tx.id, tx.source, now.isoformat(), reason,
                json.dumps(evidence, ensure_ascii=False, default=str),
                json.dumps(row, ensure_ascii=False),
            ),
        )
        self._conn.commit()
        return "recorded"

    def excluded_ids(self) -> set[str]:
        """集計から外した取引の id。"""
        return {
            r[0] for r in self._conn.execute("SELECT id FROM excluded_transactions")
        }

    def excluded_transactions(self) -> list[dict]:
        """集計から外した取引の照合記録（外した順）。

        各要素: id, source, excluded_at, reason, evidence（dict）,
        tx（外す前の取引。CanonicalTx）。
        """
        rows = self._conn.execute(
            "SELECT id, source, excluded_at, reason, evidence, tx "
            "FROM excluded_transactions ORDER BY excluded_at, id"
        ).fetchall()
        return [
            {
                "id": tid, "source": source, "excluded_at": excluded_at,
                "reason": reason, "evidence": json.loads(evidence),
                "tx": self._dict_to_tx(json.loads(tx)),
            }
            for tid, source, excluded_at, reason, evidence, tx in rows
        ]

    def restore_excluded(self, tx_id: str) -> bool:
        """集計から外した取引を元の行のまま台帳に戻す。戻せたら True。"""
        row = self._conn.execute(
            "SELECT tx FROM excluded_transactions WHERE id=?", (tx_id,)
        ).fetchone()
        if row is None:
            return False
        tx = json.loads(row[0])
        try:
            self._conn.execute(
                f"INSERT OR IGNORE INTO transactions ({', '.join(_COLS)}) "
                f"VALUES ({', '.join('?' for _ in _COLS)})",
                tuple(tx[c] for c in _COLS),
            )
            self._conn.execute(
                "DELETE FROM excluded_transactions WHERE id=?", (tx_id,)
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return True

    # ------------------------------------------------------------------
    # 変更の記録（AI エージェントが MCP で台帳を変えたとき）
    # ------------------------------------------------------------------

    def record_change(
        self, actor_id: str, actor: str, action: str, tx_id: str | None, detail: dict,
    ) -> int:
        """台帳を変えた記録を 1 件残し、その通し番号を返す。"""
        cur = self._conn.execute(
            "INSERT INTO change_log (at, actor_id, actor, action, tx_id, detail) "
            "VALUES (?,?,?,?,?,?)",
            (
                datetime.now(timezone.utc).isoformat(), actor_id, actor, action, tx_id,
                json.dumps(detail, ensure_ascii=False, default=str),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def changes(self, limit: int = 50) -> list[dict]:
        """変更の記録（新しい順）。各要素: seq, at, actor_id, actor, action, tx_id, detail（dict）。"""
        rows = self._conn.execute(
            "SELECT seq, at, actor_id, actor, action, tx_id, detail FROM change_log "
            "ORDER BY seq DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [
            {
                "seq": seq, "at": at, "actor_id": actor_id, "actor": actor,
                "action": action, "tx_id": tx_id, "detail": json.loads(detail),
            }
            for seq, at, actor_id, actor, action, tx_id, detail in rows
        ]

    # ------------------------------------------------------------------
    # 期間洗い替え（外部ツールの再取得結果で一定期間を置き換える用途）
    # ------------------------------------------------------------------

    @staticmethod
    def _window_clause(
        sources: list[str], keep_manual: bool, keep_prefixes: tuple[str, ...] = (),
    ) -> tuple[str, list]:
        """期間 + ソース指定の WHERE 句と、その前段のパラメータを返す。

        timestamp は ISO 文字列で保存されているため、同じ書式のパラメータとの
        文字列比較で範囲指定できる（同一オフセット表記の行が対象）。
        keep_prefixes に挙げた接頭辞で始まる id の行は対象から外す。
        """
        placeholders = ",".join("?" for _ in sources)
        clause = f"source IN ({placeholders})"
        params = list(sources)
        if keep_manual:
            # Web の手動入力は任意のタイムゾーンを持ちうる（文字列比較が効かない）。
            # 外部ツール由来の洗い替えで巻き込まないよう常に残す。
            clause += " AND id NOT LIKE 'manual:%'"
        for prefix in keep_prefixes:
            clause += " AND id NOT LIKE ?"
            params.append(prefix + "%")
        # 期間の 2 つは呼び出し側がパラメータの末尾に足すので、句も最後に置く
        clause += " AND timestamp >= ? AND timestamp < ?"
        return clause, params

    def count_in_window(
        self, sources: list[str], start: datetime, end_exclusive: datetime,
        *, keep_manual: bool = True, keep_prefixes: tuple[str, ...] = (),
    ) -> dict[str, int]:
        """指定期間・指定ソースの件数をソース別に返す（0 件のソースは含まない）。"""
        if not sources:
            return {}
        clause, params = self._window_clause(sources, keep_manual, keep_prefixes)
        rows = self._conn.execute(
            f"SELECT source, COUNT(*) FROM transactions WHERE {clause} "
            f"GROUP BY source",
            params + [start.isoformat(), end_exclusive.isoformat()],
        ).fetchall()
        return {src: cnt for src, cnt in rows}

    def id_prefix_time_range(
        self, source: str, prefix: str
    ) -> tuple[datetime, datetime] | None:
        """id が prefix で始まる取引の (最古, 最新) の時刻。無ければ None。

        特定の取り込み経路の取引（id に接頭辞を付けて区別しているもの）が
        どの期間を覆っているかを調べるのに使う。
        """
        lo, hi = self._conn.execute(
            "SELECT MIN(timestamp), MAX(timestamp) FROM transactions "
            "WHERE source=? AND id LIKE ?",
            (source, prefix + "%"),
        ).fetchone()
        if lo is None:
            return None
        return datetime.fromisoformat(lo), datetime.fromisoformat(hi)

    def years_with_source(
        self, sources: list[str], *, ignore_prefixes: tuple[str, ...] = (),
    ) -> set[int]:
        """指定ソースの取引が存在する年の集合を返す。

        「この年はすでに取り込み済みか」を判定して、別経路からの二重取り込みを
        避けるために使う。ignore_prefixes に挙げた接頭辞で始まる id の取引は、
        あってもその年を取り込み済みとはみなさない（年の一部しか持たないデータ用）。
        """
        if not sources:
            return set()
        clause = f"source IN ({','.join('?' for _ in sources)})"
        params = list(sources)
        for prefix in ignore_prefixes:
            clause += " AND id NOT LIKE ?"
            params.append(prefix + "%")
        rows = self._conn.execute(
            f"SELECT DISTINCT substr(timestamp, 1, 4) FROM transactions "
            f"WHERE {clause}",
            params,
        ).fetchall()
        years: set[int] = set()
        for (year,) in rows:
            try:
                years.add(int(year))
            except (TypeError, ValueError):
                continue
        return years

    def delete_by_source_window(
        self, sources: list[str], start: datetime, end_exclusive: datetime,
        *, keep_manual: bool = True, keep_prefixes: tuple[str, ...] = (),
        commit: bool = True,
    ) -> int:
        """指定期間 [start, end_exclusive) の取引を削除する。削除件数を返す。

        exports / batch_txs の紐付けも併せて消す。import_batches のレコード自体は
        残す（他期間の取引を含むバッチの履歴を失わないため）。
        keep_prefixes に挙げた接頭辞で始まる id の取引は消さない。
        """
        if not sources:
            return 0
        clause, params = self._window_clause(sources, keep_manual, keep_prefixes)
        params = params + [start.isoformat(), end_exclusive.isoformat()]
        sel = f"SELECT id FROM transactions WHERE {clause}"
        self._conn.execute(f"DELETE FROM exports WHERE tx_id IN ({sel})", params)
        self._conn.execute(f"DELETE FROM batch_txs WHERE tx_id IN ({sel})", params)
        cur = self._conn.execute(
            f"DELETE FROM transactions WHERE {clause}", params
        )
        if commit:
            self._conn.commit()
        return cur.rowcount

    def replace_windows(
        self,
        delete_specs: list[tuple[list[str], datetime, datetime]],
        txs: list[CanonicalTx],
        *,
        batch_id: str,
        source: str,
        exchange: str,
        filename: str | None,
        prune_batch_source: str | None = None,
        keep_manual: bool = True,
        keep_prefixes: tuple[str, ...] = (),
    ) -> dict[str, int]:
        """期間削除 → 再投入を単一トランザクションで行う。

        delete_specs は (ソース一覧, 開始, 終了[排他]) の並び。ソースごとに
        削除範囲を変えられる（自前のデータは全期間、他ソースは一部だけ、など）。

        戻り値: {"deleted": 削除件数, "inserted": 新規追加件数, "parsed": 投入件数}

        upsert() はトランザクションごとに commit するため、ここでは同じ SQL を
        インラインで使う。途中で失敗した場合は削除も含めて全て巻き戻す。
        集計から外した取引（excluded_transactions）は upsert() と同じく入れない。
        keep_prefixes に挙げた接頭辞で始まる id の取引は期間内でも消さない。
        """
        excluded = self.excluded_ids()
        if excluded:
            txs = [t for t in txs if t.id not in excluded]
        try:
            deleted = 0
            for sources, start, end_exclusive in delete_specs:
                deleted += self.delete_by_source_window(
                    sources, start, end_exclusive,
                    keep_manual=keep_manual, keep_prefixes=keep_prefixes,
                    commit=False,
                )
            if prune_batch_source:
                # 洗い替えで無効になった過去バッチを消す（毎回1件に保つ）。
                self._conn.execute(
                    "DELETE FROM batch_txs WHERE batch_id IN "
                    "(SELECT id FROM import_batches WHERE source=?)",
                    (prune_batch_source,),
                )
                self._conn.execute(
                    "DELETE FROM import_batches WHERE source=?",
                    (prune_batch_source,),
                )
            before = self.count(source)
            now = datetime.utcnow().isoformat()
            self._conn.executemany(
                """
                INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    timestamp       = excluded.timestamp,
                    type            = excluded.type,
                    received_asset  = excluded.received_asset,
                    received_amount = excluded.received_amount,
                    sent_asset      = excluded.sent_asset,
                    sent_amount     = excluded.sent_amount,
                    fee_asset       = excluded.fee_asset,
                    fee_amount      = excluded.fee_amount,
                    label           = excluded.label,
                    tx_hash         = excluded.tx_hash,
                    raw             = excluded.raw
                """,
                [
                    (
                        tx.id, tx.source, tx.timestamp.isoformat(), tx.type.value,
                        tx.received_asset,
                        str(tx.received_amount) if tx.received_amount is not None else None,
                        tx.sent_asset,
                        str(tx.sent_amount) if tx.sent_amount is not None else None,
                        tx.fee_asset,
                        str(tx.fee_amount) if tx.fee_amount is not None else None,
                        tx.label, tx.tx_hash,
                        json.dumps(tx.raw, default=str),
                        now,
                    )
                    for tx in txs
                ],
            )
            inserted = self.count(source) - before
            self._conn.execute(
                "INSERT INTO import_batches "
                "(id, source, exchange, filename, imported_at, tx_count, origin) "
                "VALUES (?,?,?,?,?,?,?)",
                (batch_id, source, exchange, filename, now, len(txs), "sync"),
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO batch_txs VALUES (?,?)",
                [(batch_id, tx.id) for tx in txs],
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return {"deleted": deleted, "inserted": inserted, "parsed": len(txs)}

    def mark_exported(self, tx_ids: list[str], sink: str) -> None:
        now = datetime.utcnow().isoformat()
        self._conn.executemany(
            "INSERT OR REPLACE INTO exports VALUES (?,?,?)",
            [(tx_id, sink, now) for tx_id in tx_ids],
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Import batches（CSV単位の取り込み記録 / CSV単位削除に使う）
    # ------------------------------------------------------------------

    def record_import_batch(
        self, batch_id: str, source: str, exchange: str,
        filename: str | None, tx_ids: list[str], *, origin: str = "upload",
    ) -> None:
        """1回のCSV取り込みを1バッチとして記録する。

        tx_ids にはそのCSVから生成された全取引IDを渡す（既存・新規問わず）。
        後で delete_import_batch(batch_id) するとこのバッチ由来の取引を削除できる。
        origin は取り込みの経路（upload / inbox / sync）。
        """
        self._conn.execute(
            "INSERT INTO import_batches (id, source, exchange, filename, imported_at, tx_count, origin) "
            "VALUES (?,?,?,?,?,?,?)",
            (batch_id, source, exchange, filename,
             datetime.utcnow().isoformat(), len(tx_ids), origin),
        )
        self._conn.executemany(
            "INSERT OR IGNORE INTO batch_txs VALUES (?,?)",
            [(batch_id, tid) for tid in tx_ids],
        )
        self._conn.commit()

    def list_import_batches(self) -> list[dict]:
        """取り込みバッチ一覧を新しい順で返す。

        existing_count は ledger に現存する取引数（個別削除後の現状）。
        """
        rows = self._conn.execute(
            "SELECT id, source, exchange, filename, imported_at, tx_count, origin "
            "FROM import_batches ORDER BY imported_at DESC"
        ).fetchall()
        result: list[dict] = []
        for bid, source, exchange, filename, imported_at, tx_count, origin in rows:
            existing, first_ts, last_ts = self._conn.execute(
                "SELECT COUNT(*), MIN(t.timestamp), MAX(t.timestamp) FROM batch_txs bt "
                "JOIN transactions t ON bt.tx_id = t.id "
                "WHERE bt.batch_id = ?",
                (bid,),
            ).fetchone()
            result.append({
                "id": bid,
                "source": source,
                "exchange": exchange,
                "filename": filename,
                "imported_at": imported_at,
                "tx_count": tx_count,
                "existing_count": existing,
                "first_ts": first_ts,
                "last_ts": last_ts,
                "origin": origin or "upload",
            })
        return result

    def has_import_batch(self, batch_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM import_batches WHERE id=?", (batch_id,)
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # 取り込みフォルダ（inbox）のファイル状態
    # ------------------------------------------------------------------

    _INBOX_COLS = (
        "path", "exchange", "source", "sha256", "size", "mtime", "status",
        "message", "batch_id", "first_seen", "imported_at", "result_json",
    )

    def inbox_files(self) -> list[dict]:
        """取り込みフォルダで見たファイルの状態一覧（パス順）。"""
        rows = self._conn.execute(
            f"SELECT {', '.join(self._INBOX_COLS)} FROM inbox_files ORDER BY path"
        ).fetchall()
        return [dict(zip(self._INBOX_COLS, r)) for r in rows]

    def inbox_file(self, path: str) -> dict | None:
        row = self._conn.execute(
            f"SELECT {', '.join(self._INBOX_COLS)} FROM inbox_files WHERE path=?",
            (path,),
        ).fetchone()
        return dict(zip(self._INBOX_COLS, row)) if row else None

    def inbox_upsert_file(self, row: dict) -> None:
        """ファイル状態を保存する（path で上書き）。first_seen は初回の値を保つ。"""
        existing = self.inbox_file(row["path"])
        merged = {c: None for c in self._INBOX_COLS}
        if existing:
            merged.update(existing)
        merged.update({k: v for k, v in row.items() if k in self._INBOX_COLS})
        if not merged.get("first_seen"):
            merged["first_seen"] = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            f"INSERT OR REPLACE INTO inbox_files ({', '.join(self._INBOX_COLS)}) "
            f"VALUES ({', '.join('?' for _ in self._INBOX_COLS)})",
            tuple(merged[c] for c in self._INBOX_COLS),
        )
        self._conn.commit()

    def inbox_delete_file(self, path: str) -> bool:
        cur = self._conn.execute("DELETE FROM inbox_files WHERE path=?", (path,))
        self._conn.commit()
        return cur.rowcount > 0

    def delete_import_batch(self, batch_id: str) -> int:
        """バッチ由来の取引を削除する（他バッチと共有する取引は残す）。削除件数を返す。"""
        tx_ids = [
            r[0] for r in self._conn.execute(
                "SELECT tx_id FROM batch_txs WHERE batch_id=?", (batch_id,)
            ).fetchall()
        ]
        deleted = 0
        for tid in tx_ids:
            shared = self._conn.execute(
                "SELECT COUNT(*) FROM batch_txs WHERE tx_id=? AND batch_id<>?",
                (tid, batch_id),
            ).fetchone()[0]
            if shared == 0:
                cur = self._conn.execute(
                    "DELETE FROM transactions WHERE id=?", (tid,)
                )
                self._conn.execute("DELETE FROM exports WHERE tx_id=?", (tid,))
                deleted += cur.rowcount
        self._conn.execute("DELETE FROM batch_txs WHERE batch_id=?", (batch_id,))
        self._conn.execute("DELETE FROM import_batches WHERE id=?", (batch_id,))
        self._conn.commit()
        return deleted

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def count(self, source: str | None = None) -> int:
        if source:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE source=?", (source,)
            ).fetchone()
        else:
            row = self._conn.execute("SELECT COUNT(*) FROM transactions").fetchone()
        return row[0]

    def get(self, tx_id: str) -> CanonicalTx | None:
        """id で取引を 1 件取る。無ければ None。"""
        row = self._conn.execute(
            "SELECT * FROM transactions WHERE id=?", (tx_id,)
        ).fetchone()
        return self._row_to_tx(row) if row else None

    def get_cursor(self, source: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT last_ts FROM cursors WHERE source=?", (source,)
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def sources(self) -> list[tuple[str, int, str | None]]:
        """Returns (source, count, last_cursor_ts) per source."""
        rows = self._conn.execute(
            "SELECT source, COUNT(*) FROM transactions GROUP BY source ORDER BY source"
        ).fetchall()
        result = []
        for src, cnt in rows:
            cur = self.get_cursor(src)
            result.append((src, cnt, cur.isoformat() if cur else None))
        return result

    def date_ranges_by_source(self) -> dict[str, tuple[str, str]]:
        """ソースごとの取引期間 (最古, 最新) の timestamp を返す。

        返り値: {source: (min_iso, max_iso)}。取引が無いソースは含まれない。
        """
        rows = self._conn.execute(
            "SELECT source, MIN(timestamp), MAX(timestamp) "
            "FROM transactions GROUP BY source"
        ).fetchall()
        return {src: (lo, hi) for src, lo, hi in rows if lo and hi}

    @staticmethod
    def _source_clause(source: str | list[str] | None) -> tuple[str | None, list]:
        """source を単一/複数どちらでも受け取り WHERE 句の断片を返す。"""
        if not source:
            return None, []
        if isinstance(source, str):
            return "source=?", [source]
        placeholders = ",".join("?" for _ in source)
        return f"source IN ({placeholders})", list(source)

    @staticmethod
    def _label_exclude_clause(
        exclude_labels: set[str] | None,
    ) -> tuple[str | None, list]:
        """指定ラベルの取引を除外する WHERE 句の断片を返す（label NULL は残す）。"""
        if not exclude_labels:
            return None, []
        labels = sorted(exclude_labels)
        placeholders = ",".join("?" for _ in labels)
        return f"(label IS NULL OR label NOT IN ({placeholders}))", labels

    def balances(
        self,
        source: str | list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        exclude_labels: set[str] | None = None,
    ) -> dict[str, Decimal]:
        """資産ごとの純残高を返す (受取 - 送出 - 手数料)。

        source は単一文字列・複数リスト・None(全ソース合算) のいずれも可。
        exclude_labels に含まれる label の取引は集計から除外する。
        """
        clauses, params = [], []
        src_clause, src_params = self._source_clause(source)
        if src_clause:
            clauses.append(src_clause)
            params.extend(src_params)
        lbl_clause, lbl_params = self._label_exclude_clause(exclude_labels)
        if lbl_clause:
            clauses.append(lbl_clause)
            params.extend(lbl_params)
        if since:
            clauses.append("timestamp >= ?")
            params.append(since.isoformat())
        if until:
            clauses.append("timestamp <= ?")
            params.append(until.isoformat())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._conn.execute(
            f"SELECT received_asset, received_amount, sent_asset, sent_amount, fee_asset, fee_amount "
            f"FROM transactions {where}",
            params,
        ).fetchall()

        bal: dict[str, Decimal] = {}
        for ra, rv, sa, sv, fa, fv in rows:
            if ra and rv:
                bal[ra] = bal.get(ra, Decimal(0)) + Decimal(rv)
            if sa and sv:
                bal[sa] = bal.get(sa, Decimal(0)) - Decimal(sv)
            if fa and fv:
                bal[fa] = bal.get(fa, Decimal(0)) - Decimal(fv)
        return bal

    def balances_by_source(
        self,
        source: str | list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        exclude_labels: set[str] | None = None,
    ) -> dict[str, dict[str, Decimal]]:
        """ソースごとの資産別純残高を返す: {source: {asset: balance}}。"""
        clauses, params = [], []
        src_clause, src_params = self._source_clause(source)
        if src_clause:
            clauses.append(src_clause)
            params.extend(src_params)
        lbl_clause, lbl_params = self._label_exclude_clause(exclude_labels)
        if lbl_clause:
            clauses.append(lbl_clause)
            params.extend(lbl_params)
        if since:
            clauses.append("timestamp >= ?")
            params.append(since.isoformat())
        if until:
            clauses.append("timestamp <= ?")
            params.append(until.isoformat())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._conn.execute(
            f"SELECT source, received_asset, received_amount, sent_asset, sent_amount, fee_asset, fee_amount "
            f"FROM transactions {where}",
            params,
        ).fetchall()

        result: dict[str, dict[str, Decimal]] = {}
        for src, ra, rv, sa, sv, fa, fv in rows:
            bal = result.setdefault(src, {})
            if ra and rv:
                bal[ra] = bal.get(ra, Decimal(0)) + Decimal(rv)
            if sa and sv:
                bal[sa] = bal.get(sa, Decimal(0)) - Decimal(sv)
            if fa and fv:
                bal[fa] = bal.get(fa, Decimal(0)) - Decimal(fv)
        return result

    def all(
        self,
        source: str | None = None,
        tx_type: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = 50,
        exclude_labels: set[str] | None = None,
    ) -> list[CanonicalTx]:
        clauses, params = [], []
        if source:
            clauses.append("source=?")
            params.append(source)
        lbl_clause, lbl_params = self._label_exclude_clause(exclude_labels)
        if lbl_clause:
            clauses.append(lbl_clause)
            params.extend(lbl_params)
        if tx_type:
            clauses.append("type=?")
            params.append(tx_type)
        if since:
            clauses.append("timestamp >= ?")
            params.append(since.isoformat())
        if until:
            clauses.append("timestamp <= ?")
            params.append(until.isoformat())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        limit_clause = f"LIMIT {int(limit)}" if limit is not None else ""
        rows = self._conn.execute(
            f"SELECT * FROM transactions {where} ORDER BY timestamp ASC {limit_clause}",
            params,
        ).fetchall()
        return [self._row_to_tx(r) for r in rows]

    def _tx_where(
        self,
        source: str | list[str] | None,
        asset: str | None,
        since: datetime | None,
        until: datetime | None,
        exclude_labels: set[str] | None,
        before: datetime | None,
    ) -> tuple[str, list]:
        """transactions / timeline 共通の WHERE 句。"""
        clauses, params = [], []
        src_clause, src_params = self._source_clause(source)
        if src_clause:
            clauses.append(src_clause)
            params.extend(src_params)
        lbl_clause, lbl_params = self._label_exclude_clause(exclude_labels)
        if lbl_clause:
            clauses.append(lbl_clause)
            params.extend(lbl_params)
        if asset:
            clauses.append(
                "(received_asset=? OR sent_asset=? OR fee_asset=?)"
            )
            params.extend([asset, asset, asset])
        if since:
            clauses.append("timestamp >= ?")
            params.append(since.isoformat())
        if until:
            clauses.append("timestamp <= ?")
            params.append(until.isoformat())
        if before:
            clauses.append("timestamp < ?")
            params.append(before.isoformat())
        return (("WHERE " + " AND ".join(clauses)) if clauses else ""), params

    def transactions(
        self,
        source: str | list[str] | None = None,
        asset: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        exclude_labels: set[str] | None = None,
        before: datetime | None = None,
        descending: bool = True,
    ) -> tuple[list[CanonicalTx], int]:
        """取引履歴をフィルタ付きで返す。戻り値: (取引リスト, 総件数)。

        source: 単一文字列 / リスト / None(全ソース)
        asset:  received_asset / sent_asset / fee_asset のいずれかに一致
        exclude_labels: 指定 label の取引を除外する
        before: この時刻より前だけ（含まない）。月などの半開区間で切るとき用
        descending: 新しい順（既定）。False なら古い順。同じ時刻は取り込んだ順
          （rowid）で、新しい順ではそれも逆にする — 並びが一意に決まるので、
          ページ送りで行が重複・欠落しない
        """
        where, params = self._tx_where(source, asset, since, until, exclude_labels, before)

        total: int = self._conn.execute(
            f"SELECT COUNT(*) FROM transactions {where}", params
        ).fetchone()[0]

        direction = "DESC" if descending else "ASC"
        rows = self._conn.execute(
            f"SELECT * FROM transactions {where} "
            f"ORDER BY timestamp {direction}, rowid {direction} LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        return [self._row_to_tx(r) for r in rows], total

    def timeline(
        self,
        source: str | list[str] | None = None,
        asset: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[tuple]:
        """集計用に、絞り込んだ取引の軽い列だけを返す（取引オブジェクトを作らない）。

        各行: (timestamp, type, received_asset, received_amount, sent_asset,
        sent_amount, fee_asset, fee_amount)。金額は保存した文字列のまま。
        """
        where, params = self._tx_where(source, asset, since, until, None, None)
        return self._conn.execute(
            "SELECT timestamp, type, received_asset, received_amount, sent_asset, "
            f"sent_amount, fee_asset, fee_amount FROM transactions {where}",
            params,
        ).fetchall()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _row_to_tx(self, row: tuple) -> CanonicalTx:
        return self._dict_to_tx(dict(zip(_COLS, row)))

    @staticmethod
    def _dict_to_tx(d: dict) -> CanonicalTx:
        return CanonicalTx(
            id=d["id"],
            source=d["source"],
            timestamp=datetime.fromisoformat(d["timestamp"]),
            type=TxType(d["type"]),
            received_asset=d["received_asset"],
            received_amount=Decimal(d["received_amount"]) if d["received_amount"] else None,
            sent_asset=d["sent_asset"],
            sent_amount=Decimal(d["sent_amount"]) if d["sent_amount"] else None,
            fee_asset=d["fee_asset"],
            fee_amount=Decimal(d["fee_amount"]) if d["fee_amount"] else None,
            label=d["label"],
            tx_hash=d["tx_hash"],
            raw=json.loads(d["raw"]),
        )
