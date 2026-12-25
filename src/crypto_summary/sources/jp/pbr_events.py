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

              旧システム（〜2026-03-02）         新システム（2026-03-03〜）
  利息・付与   日次レポート ＞ その他             取引履歴 ＞ その他 ＞ 日次レポート
  入出金       入出金の記録 ＞ 日次レポートの貸出   取引履歴 ＞ その他

利息:
  旧システムは利確（プレミアム移行・返還）した時に、新システムは毎日記録する。
  移行の時点で未受取だった利息は、取引履歴の「システム移行」の行から 1 回だけ入る。
  日次レポートの新システム期間には利確した分しか載らないので、毎日の利息を持つ
  他の経路があればそちらを使う。

入出金:
  旧システムでは入金＝貸出開始だったので、日次レポートの「貸出数量」は入金を表す。
  ただし入金から貸出まで数日空くことがあり（実例: 年末の入金が 4 日後に貸出）、
  日付だけでは同じ入金か判断できない。入出金の記録（入出金履歴・クローラー画面・
  手動追加）に金額の合う入金があればそちらを残し、無いものだけを貸出数量で補う
  （match_lendings）。新システムの「貸出」は内部移動なので入金とはみなさない。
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

#: 日次レポートの「貸出数量」から補った入金の ID に付ける接頭辞。
#: 入出金の記録が後から届いたら、そちらに譲って取り除く。
LENDING_DEPOSIT_ID_PREFIX = "pbrd:"

#: クローラー同期が書き込むソース
CRAWL_SOURCE = "pbr_crawl"

#: 同じ PBR 口座のデータが入るソース（取り込み時の既定のソース ID）。
#: 別名のソースは別の口座かもしれないので、そのソースの中だけで突き合わせる。
LINKED_SOURCES = ("pbr", "pbr_lending", "pbr_transfers", CRAWL_SOURCE)

# 取り込み経路のデータではない（＝置き換えない）取引の ID の接頭辞
_FOREIGN_ID_PREFIXES = ("manual:", "summ:")

# 入金から貸出までの日数の幅。1 日ぶんの後ろは、日付の取り方のずれを許すため。
_LENT_WITHIN = timedelta(days=7)
_LENT_BEFORE = timedelta(days=1)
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
        # 実際の入金日ではないので、日付では突き合わせない（match_lendings を使う）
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
# 日次レポートの貸出数量と、入金の記録との対応付け
# ---------------------------------------------------------------------------

def match_lendings(
    lendings: Iterable[CanonicalTx], transactions: Iterable[CanonicalTx],
) -> dict[str, bool]:
    """入金の記録で説明できる貸出を {貸出の ID: 金額が一致したか} で返す。

    transactions には入金以外が混ざっていてよい（旧システムの入金だけを見る）。
    1 日の貸出数量は合算値なので、複数の入金の合計とも照らし合わせる。
    金額が合わなくても、対応の付かない入金が近くにあれば説明済みとみなす。
    入金の記録がある期間なので、足すと二重計上になるおそれの方が大きい。
    """
    pool: dict[str, list[tuple[date, Decimal]]] = {}
    for tx in transactions:
        key = day_kind_asset(tx)
        if (key is None or key[1] != "deposit" or is_history(tx)
                or not is_old_system(key[0]) or tx.received_amount is None):
            continue
        pool.setdefault(key[2], []).append((key[0], tx.received_amount))
    for deposits in pool.values():
        deposits.sort()

    def nearby(lending: CanonicalTx) -> list[tuple[date, Decimal]]:
        day = tx_day(lending)
        return [d for d in pool.get(lending.received_asset or "", [])
                if day - _LENT_WITHIN <= d[0] <= day + _LENT_BEFORE]

    result: dict[str, bool] = {}
    pending: list[CanonicalTx] = []
    for lending in sorted(lendings, key=lambda t: (t.timestamp, t.id)):
        deposits = nearby(lending)
        # 件数の少ない組、同じ件数なら貸出日に近い（新しい）組から試す
        run = next((
            deposits[i:i + size]
            for size in range(1, len(deposits) + 1)
            for i in range(len(deposits) - size, -1, -1)
            if abs(sum(a for _, a in deposits[i:i + size]) - lending.received_amount)
            <= _AMOUNT_TOLERANCE
        ), None)
        if run is None:
            pending.append(lending)
            continue
        for deposit in run:
            pool[lending.received_asset].remove(deposit)
        result[lending.id] = True
    for lending in pending:
        if nearby(lending):
            result[lending.id] = False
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

    # 手作りの CSV や手動追加は、同じ入金でも日付が数日ずれていることがある
    viewer_keys = {event_key(t) for t in viewer_txs}
    same_deposit = match_lendings(
        [t for t in viewer_txs if t.type == TxType.DEPOSIT
         and t.id not in superseded and is_old_system(tx_day(t))],
        [t for t in imported if day_kind_asset(t) not in viewer_keys])
    superseded.update(
        (tx_id, "deposit_already_recorded") for tx_id, exact in same_deposit.items()
        if exact)

    kept = [t for t in (*crawl_txs, *viewer_txs) if t.id not in superseded]
    keys = {event_key(t) for t in kept} - {None}
    lendings = [t for t in imported if is_lending_deposit(t)]
    matched = match_lendings(lendings, [*imported, *kept])
    outranked = [t for t in partial if event_key(t) in keys]
    outranked.extend(t for t in lendings if t.id in matched)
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

    matched = match_lendings([t for t in txs if is_lending_deposit(t)], existing)
    for tx_id, exact in matched.items():
        drop[tx_id] = "deposit_already_recorded" if exact else "deposit_amount_mismatch"

    # 同じ貸出から補った入金が、別のソース ID で取り込み済みの場合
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
    stale.extend(match_lendings(
        [t for t in existing if is_lending_deposit(t)], [*existing, *txs]))
    _replace(adapter, ledger, stale)
    return txs
