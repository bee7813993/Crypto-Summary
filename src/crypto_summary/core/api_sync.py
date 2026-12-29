"""取引所 API の同期のうち、直近の履歴しか返さない取引所（GMOコイン）の処理。

画面の同期ボタン・全同期・MCP・CLI・自動同期のすべてが sync_gmo() を通る。

GMOコインの約定 API は直近 1 日分しか返さない。1 日以上空くとその間の売買は API では
取り戻せないので、次の 2 つで取りこぼしに備える（入出金と手数料返金は過去の期間を指定
できるので、空いた分も次の同期でさかのぼって取る）。
  - ApiSyncPoller … サーバーが数時間おきに自動で同期する（API_SYNC_INTERVAL_HOURS）
  - 取得漏れの期間（gaps）… 空いた期間を台帳に記録し、その期間より後に取引レポート
    CSV が取り込まれるか、利用者が確認済みにするまで警告を出す
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .importer import import_lock
from .ledger import Ledger
from .models import CanonicalTx
from .poller import BackgroundPoller
from .secrets import SecretStore

log = logging.getLogger("crypto_summary.api_sync")

INTERVAL_ENV = "API_SYNC_INTERVAL_HOURS"
DEFAULT_INTERVAL = timedelta(hours=6)
#: 失敗した（一部でも取れなかった）口座を試し直すまでの時間
RETRY_INTERVAL = timedelta(minutes=30)
#: 期限の来た口座が無いかを見に行く間隔（秒）
_TICK_SECONDS = 300
#: 入出金は前回の同期より少し前から取り直す（完了の反映が遅れたものを拾う）
_OVERLAP = timedelta(hours=1)
#: 取引レポート CSV は、取り込んだ時刻のこれだけ前までは揃っているとみなす
#: （落としてから取り込むまでの時間を見込む。重なった分は突き合わせで二重にならない）
_CSV_MARGIN = timedelta(days=1)
#: 入出金を 1 回の同期でさかのぼる幅。30 分刻みでしか引けず 1 日分に 1 分ほどかかるので、
#: 長く空いたときは何回かに分ける（続きは RETRY_INTERVAL 後の自動同期が取る）
_TRANSFER_SPAN = timedelta(days=2)
_DAY = timedelta(days=1)

_JST = timezone(timedelta(hours=9))


class ApiSyncBusy(RuntimeError):
    """同じ口座の同期が動いている。"""


def auto_interval() -> timedelta | None:
    """自動同期の間隔。0 なら None（自動では同期しない）。"""
    raw = (os.environ.get(INTERVAL_ENV) or "").strip()
    if not raw:
        return DEFAULT_INTERVAL
    try:
        hours = float(raw)
    except ValueError:
        return DEFAULT_INTERVAL
    return timedelta(hours=hours) if hours > 0 else None


# ---------------------------------------------------------------------------
# 取得漏れの期間
# ---------------------------------------------------------------------------

def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _add_gap(gaps: list[dict], start: datetime, end: datetime) -> list[dict]:
    """期間を足す。重なる・隣り合う期間は 1 つにまとめる。"""
    spans = sorted(
        [(_dt(g["from"]), _dt(g["to"])) for g in gaps] + [(start, end)])
    merged = [spans[0]]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return [{"from": s.isoformat(), "to": e.isoformat()} for s, e in merged]


def _open_gaps(gaps: list[dict], csv_at: datetime | None) -> list[dict]:
    """まだ埋まっていない期間。後から取引レポート CSV が入った期間は埋まったとみなす。"""
    return [g for g in gaps if csv_at is None or csv_at < _dt(g["to"])]


def _gap_message(gap: dict) -> str:
    start, end = (f"{_dt(gap[k]).astimezone(_JST):%Y-%m-%d %H:%M}" for k in ("from", "to"))
    return (f"{start}〜{end}（日本時間）の売買は API で取得できていません"
            "（GMOコインの約定 API は直近1日分のみ）。取引レポート CSV を取り込むと補えます")


def sync_status(ledger: Ledger, source_id: str) -> dict[str, Any]:
    """画面に出す同期の状態。一度も同期していなければ値は空。"""
    state = ledger.api_sync_state(source_id) or {}
    gaps = _open_gaps(state.get("gaps") or [], ledger.last_import_at(source_id, "gmo"))
    return {
        "last_attempt_at": state.get("attempted_at"),
        "last_sync_at": state.get("trades_at"),
        "last_error": state.get("error"),
        "warnings": [*(state.get("notes") or []), *map(_gap_message, gaps)],
        "gaps": [{"to": g["to"], "message": _gap_message(g)} for g in gaps],
    }


def dismiss_gaps(db_path: str | Path, source_id: str, until: datetime) -> int:
    """until までに終わる取得漏れの期間を確認済みにし、警告を出さないようにする。

    その期間に取引が無かったときのため。後から新しく空いた期間は、また警告する。
    """
    ledger = Ledger(db_path)
    try:
        gaps = (ledger.api_sync_state(source_id) or {}).get("gaps") or []
        rest = [g for g in gaps if _dt(g["to"]) > until]
        if len(rest) < len(gaps):
            ledger.save_api_sync_state(source_id, gaps=rest)
        return len(gaps) - len(rest)
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# GMOコイン
# ---------------------------------------------------------------------------

def _resume_from(
    done: datetime | None, csv_at: datetime | None, horizon: datetime,
) -> datetime:
    """入出金・手数料返金を取り始める時刻。前回の続きか、最後の CSV のところから。"""
    known = [d for d in (done and done - _OVERLAP,
                         csv_at and min(csv_at - _CSV_MARGIN, horizon)) if d]
    return max(known) if known else horizon


_running: set[tuple[str, str]] = set()
_running_guard = threading.Lock()


def sync_gmo(
    db_path: str | Path, source_id: str, api_key: str, api_secret: str,
    *, now: datetime | None = None,
) -> dict[str, Any]:
    """GMOコインの直近の取引を台帳へ入れる。

    売買を取れなければ例外（GmoApiError など）。入出金・手数料返金だけが取れなかった
    ときは、売買は保存したうえで warnings に書く（次の同期で続きから取り直す）。
    """
    key = (str(Path(db_path).resolve()), source_id)
    with _running_guard:
        if key in _running:
            raise ApiSyncBusy("この口座は同期中です。終わってからもう一度試してください")
        _running.add(key)
    try:
        return _sync_gmo(db_path, source_id, api_key, api_secret,
                         now or datetime.now(timezone.utc))
    finally:
        with _running_guard:
            _running.discard(key)


def _sync_gmo(
    db_path: str | Path, source_id: str, api_key: str, api_secret: str, now: datetime,
) -> dict[str, Any]:
    # sources は core を読むのでここで遅延 import
    from ..sources.api import gmo

    horizon = now - gmo.EXECUTION_WINDOW   # これより前の売買は API では取れない

    ledger = Ledger(db_path)
    try:
        state = ledger.api_sync_state(source_id) or {}
        csv_at = ledger.last_import_at(source_id, "gmo")
        seen = {a for t in ledger.all(source=source_id, limit=None)
                for a in (t.received_asset, t.sent_asset) if a}
        ledger.save_api_sync_state(
            source_id, exchange="gmo", attempted_at=now.isoformat(), ok=0)
    finally:
        ledger.close()

    known = [d for d in (_dt(state.get("trades_at")), csv_at) if d]
    notes: list[str] = []
    fetched = imported = 0

    src = gmo.GmoApiSource(source_id, api_key, api_secret)
    try:
        # 取り戻せない売買を最優先にし、取れたらすぐ保存する
        try:
            trades = src.fetch_trades()
        except Exception as e:
            _save_state(db_path, source_id, error=str(e))
            raise
        fetched += len(trades)
        imported += _store(db_path, source_id, trades)
        # 前回の同期（または CSV）から 1 日以上空いていれば、その間の売買は取れていない。
        # 売買を取っている間に確認済みにされた期間が戻らないよう、記録は読み直す
        gaps = _open_gaps(_saved_gaps(db_path, source_id), csv_at)
        if known and max(known) < horizon:
            gaps = _add_gap(gaps, max(known), horizon)

        # 入出金と返金はどこまで取れたかを別に持ち、空いた分もさかのぼって取る
        start = _resume_from(_dt(state.get("transfers_at")), csv_at, horizon)
        refunds_from = _resume_from(_dt(state.get("refunds_at")), csv_at, horizon)
        _save_state(
            db_path, source_id, trades_at=now.isoformat(), gaps=gaps,
            transfers_at=state.get("transfers_at") or start.isoformat(),
            refunds_at=state.get("refunds_at") or refunds_from.isoformat())

        until = min(now, start + _TRANSFER_SPAN)
        try:
            symbols = src.transfer_symbols(
                seen | {a for t in trades for a in (t.received_asset, t.sent_asset) if a})
            while start < until:
                end = min(start + _DAY, until)
                transfers = src.fetch_transfers(start, end, symbols)
                fetched += len(transfers)
                imported += _store(db_path, source_id, transfers)
                start = end
                _save_state(db_path, source_id, transfers_at=start.isoformat())
            if until < now:
                notes.append(f"入出金は {until.astimezone(_JST):%Y-%m-%d %H:%M}（日本時間）まで"
                             "取得しました。残りは次の同期で続きから取得します")
        except gmo.GmoApiError as e:
            notes.append(f"入出金の履歴を取得できませんでした（次の同期で取り直します）: {e}")

        try:
            refunds = src.fetch_fee_refunds(refunds_from, now)
            fetched += len(refunds)
            imported += _store(db_path, source_id, refunds)
            _save_state(db_path, source_id, refunds_at=now.isoformat())
        except gmo.GmoApiError as e:
            notes.append(f"取引手数料の返金を取得できませんでした（次の同期で取り直します）: {e}")
    finally:
        src.close()

    complete = not notes
    notes = [*src.warnings, *notes]
    _save_state(db_path, source_id, ok=int(complete), error=None, notes=notes)

    warnings = [*notes, *map(_gap_message, gaps)]
    if not known:
        warnings.append(
            f"API で取れる売買は直近1日分です。{horizon.astimezone(_JST):%Y-%m-%d %H:%M}"
            "（日本時間）より前の取引は、取引レポート CSV を取り込んでください")
    return {"ok": True, "fetched": fetched, "imported": imported,
            "source_id": source_id, "warnings": warnings}


def _saved_gaps(db_path: str | Path, source_id: str) -> list[dict]:
    ledger = Ledger(db_path)
    try:
        return (ledger.api_sync_state(source_id) or {}).get("gaps") or []
    finally:
        ledger.close()


def _save_state(db_path: str | Path, source_id: str, **fields: Any) -> None:
    ledger = Ledger(db_path)
    try:
        ledger.save_api_sync_state(source_id, **fields)
    finally:
        ledger.close()


def _store(db_path: str | Path, source_id: str, txs: list[CanonicalTx]) -> int:
    """CSV などで入っている取引を除いて保存し、新規の件数を返す。"""
    from ..sources.jp.gmo_match import drop_known

    if not txs:
        return 0
    with import_lock(db_path):
        ledger = Ledger(db_path)
        try:
            new = drop_known(txs, ledger, source_id)
            if not new:
                return 0
            before = ledger.count(source_id)
            ledger.upsert_many(new)
            latest = max(t.timestamp for t in new)
            cursor = ledger.get_cursor(source_id)
            if cursor is None or latest > cursor:
                ledger.set_cursor(source_id, latest)
            return ledger.count(source_id) - before
        finally:
            ledger.close()


# ---------------------------------------------------------------------------
# 自動同期
# ---------------------------------------------------------------------------

#: 自動で同期する取引所。直近分しか返さず、手動だけだと取りこぼすものに限る。
AUTO_SYNC: dict[str, Callable[..., dict[str, Any]]] = {"gmo": sync_gmo}


class ApiSyncPoller(BackgroundPoller):
    """AUTO_SYNC の取引所の口座を、前回から every 経ったら同期する。

    期限は台帳の記録（api_sync_state）で判断するので、サーバーを起動し直しても
    呼び過ぎない。手動で同期した口座は、そこから数え直す。
    """

    thread_name = "api-sync-poller"

    def __init__(self, databases: Callable[[], list[str]], every: timedelta,
                 lock_path: Path | None = None) -> None:
        super().__init__(_TICK_SECONDS, lock_path)
        self.databases = databases
        self.every = every

    def _due(self, db_path: str, source_id: str, now: datetime) -> bool:
        ledger = Ledger(db_path)
        try:
            state = ledger.api_sync_state(source_id)
        finally:
            ledger.close()
        last = _dt((state or {}).get("attempted_at"))
        if last is None:
            return True
        return now - last >= (self.every if state["ok"] else min(self.every, RETRY_INTERVAL))

    def run_once(self) -> dict[str, dict[str, Any]]:
        """期限の来た口座を同期する。{source_id: 結果} を返す（失敗しても他は続ける）。"""
        results: dict[str, dict[str, Any]] = {}
        try:
            databases = self.databases()
        except Exception:  # noqa: BLE001
            log.exception("api-sync: 台帳の一覧を取れません")
            databases = []
        for db_path in databases:
            store = SecretStore(db_path)
            for acct in store.list_accounts():
                sync, sid = AUTO_SYNC.get(acct["exchange"]), acct["source_id"]
                if self._stop.is_set() or sync is None:
                    continue
                try:
                    if not self._due(db_path, sid, datetime.now(timezone.utc)):
                        continue
                    creds = store.get_account_api(sid)
                    if creds is None:
                        continue
                    results[sid] = sync(db_path, sid, creds["api_key"], creds["api_secret"])
                    log.info("api-sync: %s: %d 件を追加", acct["exchange"], results[sid]["imported"])
                except ApiSyncBusy:
                    continue
                except Exception as e:  # noqa: BLE001 - 1 口座の失敗で止めない
                    log.warning("api-sync: %s の同期に失敗: %s", acct["exchange"], e)
                    results[sid] = {"ok": False, "error": str(e)}
        self._mark_run()
        return results
