"""PBR Lending の複数の取り込み経路を突き合わせる共通処理

PBR のデータは次の経路から入る。同じ出来事が複数の経路にあっても 1 回だけ記録し、
どの順で取り込んでも同じ結果になるようにする。

  取引履歴    : 新システムの公式エクスポート lending / wallet (pbr_history)
  日次レポート : 旧システムの公式エクスポート (pbr_lending)
  入出金履歴   : 旧形式・手作りの CSV (pbr_transfers)
  クローラー   : 新システムの当年分 + クローラー画面への手動インポート分 (pbr_crawl)

2026-03-02 のシステム移行で「何がどこに載るか」が変わるので、どの経路を正と
するかも変わる。年やファイルの有無では決めず、出来事（日付・種類・資産）ごとに
この優先順位で決める:

              旧システム（〜2026-03-02）   新システム（2026-03-03〜）
  利息・付与   日次レポート ＞ その他       取引履歴 ＞ その他 ＞ 日次レポート
  入出金       日次レポート ＞ その他       取引履歴 ＞ その他

利息:
  旧システムは利確（プレミアム移行・返還）した時に、新システムは毎日記録する。
  移行の時点で未受取だった利息は、取引履歴の「システム移行」の行から 1 回だけ入る。
  日次レポートの新システム期間には利確した分しか載らないので、毎日の利息を持つ
  他の経路があればそちらを使う。

入出金:
  旧システムの入金は、日次レポートの「貸出数量」そのもの。手作りの CSV や
  クローラー画面にも同じ入金があれば、日次レポートの方に置き換える。日付が数日
  違うことがあるので（実例: 手作り CSV の年末の入金が、レポートでは 4 日後）、
  日付の近さと金額で対応付ける（match_deposits）。
  手動で追加した取引は消さない。同じ入金が手動で追加してあれば、二重にならない
  よう日次レポートの方を記録しない。
  新システムの「貸出」は内部移動なので入金とはみなさない。
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

from ...core.models import CanonicalTx, TxType
from ..base import CsvSourceAdapter

if TYPE_CHECKING:
    from ...core.ledger import Ledger

#: 旧システムの最後の日。この日にシステム移行があり、翌日から新システムの利息が付く。
OLD_SYSTEM_LAST_DAY = date(2026, 3, 2)

#: 取引履歴 (pbr_history) の取引の ID に付ける接頭辞。別経路のデータと見分け、
#: クローラー同期の洗い替えで消さないために使う（SUMM の "summ:" と同じ仕組み）。
HISTORY_ID_PREFIX = "pbrh:"

#: 日次レポートの「貸出数量」から作った入金の ID に付ける接頭辞。
LENDING_DEPOSIT_ID_PREFIX = "pbrd:"

#: クローラー同期が書き込むソース
CRAWL_SOURCE = "pbr_crawl"

#: 同じ PBR 口座のデータが入るソース（取り込み時の既定のソース ID）。
#: 別名のソースは別の口座かもしれないので、そのソースの中だけで突き合わせる。
LINKED_SOURCES = ("pbr", "pbr_lending", "pbr_transfers", CRAWL_SOURCE)

# 取り込み経路のデータではない（＝置き換えない）取引の ID の接頭辞
_FOREIGN_ID_PREFIXES = ("manual:", "summ:")

# 他の経路の入金の日付が、日次レポートの日付からずれてよい幅（前と後ろ）
_EARLIER_BY = timedelta(days=7)
_LATER_BY = timedelta(days=1)
# 手作りの CSV には 0.0499302699999999988 のような丸め誤差がある
_AMOUNT_TOLERANCE = Decimal("0.00000001")

_JST = timezone(timedelta(hours=9))

# "USDC(ERC20)" のように通貨名に付くネットワーク名。資産としては USDC。
_NETWORK_SUFFIX = re.compile(r"\s*[(（][^)）]*[)）]$")

#: 出来事を特定するキー: (日付, 種類, 資産)
EventKey = tuple[date, str, str]


def asset_name(name: str) -> str:
    return _NETWORK_SUFFIX.sub("", name.strip()).upper()


def tx_day(tx: CanonicalTx) -> date:
    """日本時間の日付。日付しか持たない経路は UTC の 0 時に置いてあり、同じ日になる。"""
    return tx.timestamp.astimezone(_JST).date()


def is_old_system(day: date) -> bool:
    return day <= OLD_SYSTEM_LAST_DAY


def linked_sources(source_id: str) -> tuple[str, ...]:
    return LINKED_SOURCES if source_id in LINKED_SOURCES else (source_id,)


def linked_txs(ledger: Ledger, source_id: str) -> list[CanonicalTx]:
    """台帳にある、同じ PBR 口座の取引。"""
    return [t for source in linked_sources(source_id)
            for t in ledger.all(source=source, limit=None)]


def is_history(tx: CanonicalTx) -> bool:
    return tx.id.startswith(HISTORY_ID_PREFIX)


def is_lending_deposit(tx: CanonicalTx) -> bool:
    return tx.id.startswith(LENDING_DEPOSIT_ID_PREFIX)


def _is_daily_report(tx: CanonicalTx) -> bool:
    return "貸出数量" in (tx.raw or {})


def day_kind_asset(tx: CanonicalTx) -> EventKey | None:
    """取引が表す出来事のキー。日付・種類・資産で特定できないものは None。"""
    if is_lending_deposit(tx):
        # 他の経路とは日付が数日ずれうるので、日付では突き合わせない
        # （match_deposits を使う）。移行日に新システムで入庫があっても別の入金。
        return None
    if is_history(tx) and (tx.raw or {}).get("取引区分") == "システム移行":
        # 移行時に引き継いだ利息は、他のどの経路にも無い。同じ日の旧システムの
        # 利確利息を、これと同じものとみなしてはいけない。
        return None
    if tx.type == TxType.DEPOSIT:
        kind, asset = "deposit", tx.received_asset
    elif tx.type == TxType.WITHDRAW:
        kind, asset = "withdraw", tx.sent_asset
    elif tx.type == TxType.REWARD:
        kind = "grant" if tx.label == "admin_grant" else "interest"
        asset = tx.received_asset
    else:
        return None
    return tx_day(tx), kind, asset_name(asset or "")


def event_key(tx: CanonicalTx) -> EventKey | None:
    """day_kind_asset のうち、経路どうしで置き換えてよい取引だけのキー。"""
    return None if tx.id.startswith(_FOREIGN_ID_PREFIXES) else day_kind_asset(tx)


# ---------------------------------------------------------------------------
# 旧システムの入金どうしの対応付け
# ---------------------------------------------------------------------------

def match_deposits(
    deposits: Iterable[CanonicalTx], others: Iterable[CanonicalTx],
) -> dict[str, list[CanonicalTx]]:
    """deposits と同じ入金を others から探し、{ID: 同じ入金を表す取引} で返す。

    others には入金以外が混ざっていてよい（旧システムの入金だけを見る）。
    日次レポートは 1 日の合算値なので、others の複数の入金の合計とも照らし合わせる。
    1 つの取引が複数の入金に対応することはない。
    """
    pool: dict[str, list[CanonicalTx]] = {}
    for tx in others:
        if (tx.type == TxType.DEPOSIT and tx.received_amount is not None
                and not is_history(tx) and is_old_system(tx_day(tx))):
            pool.setdefault(asset_name(tx.received_asset or ""), []).append(tx)
    for txs in pool.values():
        txs.sort(key=lambda t: (tx_day(t), t.id))

    result: dict[str, list[CanonicalTx]] = {}
    for deposit in sorted(deposits, key=lambda t: (t.timestamp, t.id)):
        day = tx_day(deposit)
        rest = pool.get(asset_name(deposit.received_asset or ""), [])
        nearby = [t for t in rest if day - _EARLIER_BY <= tx_day(t) <= day + _LATER_BY]
        # 件数の少ない組、同じ件数なら日付の新しい組から試す
        run = next((
            nearby[i:i + size]
            for size in range(1, len(nearby) + 1)
            for i in range(len(nearby) - size, -1, -1)
            if abs(sum(t.received_amount for t in nearby[i:i + size])
                   - deposit.received_amount) <= _AMOUNT_TOLERANCE
        ), None)
        if run is not None:
            result[deposit.id] = run
            for tx in run:
                rest.remove(tx)
    return result


# ---------------------------------------------------------------------------
# クローラー同期の突き合わせ
# ---------------------------------------------------------------------------

def reconcile_crawl(
    crawl_txs: list[CanonicalTx], viewer_txs: list[CanonicalTx],
    booked: list[CanonicalTx], *, legacy_replaced_from: datetime | None,
) -> tuple[dict[str, str], list[CanonicalTx]]:
    """これから同期する取引を、台帳にある他の経路のデータと突き合わせる。

    booked は台帳にある同じ口座の取引。legacy_replaced_from は、この時刻以降の
    クロール期間の旧形式データを呼び出し側が洗い替えるという指定（None なら
    洗い替えない）。洗い替える範囲ではクロール結果が、それ以外では直接取り込んだ
    データが優先する。

    戻り値: (記録しない取引の ID → 理由, 台帳から取り除く取引)。
    """
    history = {event_key(t) for t in booked if is_history(t)} - {None}
    imported = [t for t in booked if t.source != CRAWL_SOURCE and not is_history(t)]
    # 新システムの期間の日次レポートは利確した分しか持たず、クロール結果に譲る
    partial = [t for t in imported
               if _is_daily_report(t) and not is_old_system(tx_day(t))]
    partial_ids = {t.id for t in partial}
    direct = {day_kind_asset(t) for t in imported if t.id not in partial_ids} - {None}

    superseded: dict[str, str] = {}
    for txs, crawled in ((crawl_txs, True), (viewer_txs, False)):
        for tx in txs:
            key = event_key(tx)
            crawl_wins = (crawled and legacy_replaced_from is not None
                          and tx.timestamp >= legacy_replaced_from)
            if key in history:
                superseded[tx.id] = "official_history_exists"
            elif key in direct and not crawl_wins:
                superseded[tx.id] = f"official_import_exists:{tx_day(tx).year}"

    # 同じ入金でも日付が数日ずれていることがある
    def left() -> list[CanonicalTx]:
        return [t for t in viewer_txs if t.id not in superseded
                and t.type == TxType.DEPOSIT and is_old_system(tx_day(t))]

    def supersede(deposits: Iterable[CanonicalTx]) -> None:
        superseded.update(
            (t.id, f"official_import_exists:{tx_day(t).year}") for t in deposits)

    lendings = [t for t in imported if is_lending_deposit(t)]
    for run in match_deposits(lendings, left()).values():
        supersede(run)
    viewer_keys = {event_key(t) for t in viewer_txs}
    recorded = [t for t in imported if not is_lending_deposit(t)
                and day_kind_asset(t) not in viewer_keys]
    matched = match_deposits(left(), recorded)
    supersede([t for t in viewer_txs if t.id in matched])

    keys = {event_key(t) for t in (*crawl_txs, *viewer_txs)
            if t.id not in superseded} - {None}
    outranked = [t for t in partial if event_key(t) in keys]
    return superseded, outranked


# ---------------------------------------------------------------------------
# 旧形式の CSV を取り込むときの突き合わせ
# ---------------------------------------------------------------------------

def _drop(adapter: CsvSourceAdapter, ledger: Ledger, txs: list[CanonicalTx],
          reasons: dict[str, str]) -> list[CanonicalTx]:
    """reasons（ID → 理由）に載っている取引をスキップとして数えて除く。

    以前の取り込みで記録済みなら台帳からも取り除く。取り込んだ後に正確な入金を
    手動で追加した場合など、入れ直したときに初めて不要と分かることがある。
    """
    for tx in txs:
        if tx.id in reasons:
            adapter._skip(reasons[tx.id])
            if ledger.delete_by_id(tx.id):
                adapter.replaced += 1
    return [t for t in txs if t.id not in reasons]


def _replace(adapter: CsvSourceAdapter, ledger: Ledger, ids: Iterable[str]) -> None:
    """既存の取引を台帳から取り除き、置き換えた件数に数える。"""
    for tx_id in sorted(set(ids)):
        ledger.delete_by_id(tx_id)
        adapter.replaced += 1


def reconcile_daily_report(
    adapter: CsvSourceAdapter, txs: list[CanonicalTx], ledger: Ledger,
) -> list[CanonicalTx]:
    """日次レポートの取引を、台帳にある他の経路のデータと突き合わせる。"""
    new_ids = {t.id for t in txs}
    existing = [t for t in linked_txs(ledger, adapter.source_id) if t.id not in new_ids]
    recorded: dict[EventKey, list[CanonicalTx]] = {}
    for old in existing:
        key = event_key(old)
        if key is not None:
            recorded.setdefault(key, []).append(old)

    drop: dict[str, str] = {}
    stale: list[str] = []
    for tx in txs:
        same = recorded.get(event_key(tx), [])
        if not same:
            continue
        if any(is_history(t) for t in same):
            drop[tx.id] = "official_history_exists"
        elif is_old_system(tx_day(tx)):
            stale.extend(t.id for t in same)
        else:
            drop[tx.id] = "interest_already_recorded"

    lendings = [t for t in txs if is_lending_deposit(t)]
    manual = [t for t in existing if t.id.startswith(_FOREIGN_ID_PREFIXES)]
    for tx_id in match_deposits(lendings, manual):
        drop[tx_id] = "deposit_already_recorded"
    replaceable = [t for t in existing if not is_lending_deposit(t)
                   and not t.id.startswith(_FOREIGN_ID_PREFIXES)]
    for run in match_deposits(
            [t for t in lendings if t.id not in drop], replaceable).values():
        stale.extend(t.id for t in run)

    # 同じレポートを別のソース ID で取り込み済みの場合
    lent = {(tx_day(t), t.received_asset) for t in txs if is_lending_deposit(t)}
    stale.extend(t.id for t in existing
                 if is_lending_deposit(t) and (tx_day(t), t.received_asset) in lent)

    _replace(adapter, ledger, stale)
    return _drop(adapter, ledger, txs, drop)


def reconcile_transfers(
    adapter: CsvSourceAdapter, txs: list[CanonicalTx], ledger: Ledger,
) -> list[CanonicalTx]:
    """入出金履歴の取引を、台帳にある他の経路のデータと突き合わせる。"""
    new_ids = {t.id for t in txs}
    existing = [t for t in linked_txs(ledger, adapter.source_id) if t.id not in new_ids]
    history = {event_key(t) for t in existing if is_history(t)} - {None}
    daily = {event_key(t) for t in existing if _is_daily_report(t)} - {None}

    drop: dict[str, str] = {}
    for tx in txs:
        key = event_key(tx)
        if key in history:
            drop[tx.id] = "official_history_exists"
        elif key in daily and is_old_system(key[0]):
            drop[tx.id] = "daily_report_exists"
    lendings = [t for t in existing if is_lending_deposit(t)]
    for run in match_deposits(lendings, txs).values():
        drop.update((t.id, "daily_report_exists") for t in run)
    txs = _drop(adapter, ledger, txs, drop)

    keys = {event_key(t) for t in txs} - {None}
    stale = [
        old.id for old in existing
        if (key := event_key(old)) in keys and (
            # 直接取り込んだ方を残す（当年のクロール期間は次の同期で洗い替わる）
            old.source == CRAWL_SOURCE != adapter.source_id
            # 新システムの期間の日次レポートは利確した分しか持たない
            or (_is_daily_report(old) and not is_old_system(key[0])))
    ]
    _replace(adapter, ledger, stale)
    return txs
