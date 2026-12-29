"""GMOコイン: 取引レポート CSV と API が同じ取引を二重に入れないための突き合わせ。

同じ口座に CSV（sources/jp/gmo.py）と API（sources/api/gmo.py）の両方を入れる前提。
**CSV を正とする**（販売所やステーキングも載り、過去まで揃っているため）。

  売買         注文ID・日時の分・銘柄・売買区分から同じ取引 ID になる（trade_key）。
               分の境目の扱いがずれても残らないよう、注文ID でも照合する。
  入出金・返金  CSV には API と共通の番号が無いので、種類・銘柄・数量と、Tx ID または
               時刻の近さで 1 対 1 に対応付ける。

  API の同期時   … CSV にある取引は入れない（drop_known）
  CSV の取り込み時 … API から入れてあった同じ取引を CSV の行に置き換える（supersede_api）

集計から外した取引（excluded_transactions）も照合の相手に含める。片方の経路で外した
取引が、もう片方の経路から戻らないようにするため。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable

from ...core.ledger import Ledger
from ...core.models import CanonicalTx, TxType

#: API 由来の取引の raw に付ける印。CSV 由来の raw は列名（日本語）がキーなので重ならない。
API_MARK = "api"
API_KIND = "api_kind"

# Tx ID が無いときに同じ取引とみなす時刻差。CSV の日時は分単位。
# 出金は CSV が受付・API が完了の時刻でずれうるので広く取る（端数まで一致する金額が
# 同じ日に 2 回出ることは少ない）。返金は営業日 × 銘柄で 1 行なので半日まで見る。
_WINDOW: dict[TxType, timedelta] = {
    TxType.DEPOSIT: timedelta(minutes=30),
    TxType.WITHDRAW: timedelta(hours=24),
    TxType.REWARD: timedelta(hours=12),
}

SKIP_EXCLUDED = "集計から外した取引（API で取り込んだものと同じ）"


def trade_key(settlement: str, minute: str, order_id: str, asset: str, side: str) -> str:
    """売買の取引 ID の元。minute は日本時間の "YYYY/MM/DD HH:MM"、side は 買 / 売。"""
    return f"{settlement}|{minute}|{order_id}|{asset}|{side}"


def is_api_tx(tx: CanonicalTx) -> bool:
    return (tx.raw or {}).get(API_MARK) == "gmo"


def _flow(tx: CanonicalTx) -> tuple[str | None, Decimal | None]:
    if tx.type in (TxType.DEPOSIT, TxType.REWARD):
        return tx.received_asset, tx.received_amount
    return tx.sent_asset, tx.sent_amount


def _order(tx: CanonicalTx) -> tuple[str, str, str] | None:
    """取引所の注文 (注文ID, 銘柄, 買/売)。注文ID の無い売買（販売所）は None。"""
    if tx.type != TxType.TRADE:
        return None
    raw = tx.raw or {}
    order_id = raw.get("order_id") if is_api_tx(tx) else (raw.get("first_row") or {}).get("注文ID")
    if not order_id:
        return None
    if tx.sent_asset == "JPY":
        return str(order_id).strip(), tx.received_asset or "", "買"
    return str(order_id).strip(), tx.sent_asset or "", "売"


def _qty(tx: CanonicalTx) -> Decimal:
    """売買で動いた暗号資産の数量。"""
    amount = tx.received_amount if tx.sent_asset == "JPY" else tx.sent_amount
    return amount or Decimal(0)


def _norm_hash(value: str | None) -> str:
    v = (value or "").strip().lower()
    return v[2:] if v.startswith("0x") else v


def _gap(a: CanonicalTx, b: CanonicalTx) -> timedelta | None:
    """同じ入出金・返金とみなせるなら時刻差を返す。"""
    if a.type != b.type or a.type not in _WINDOW or _flow(a) != _flow(b):
        return None
    if a.type == TxType.REWARD and a.label != b.label:
        return None  # 返金はラベルに銘柄が入る
    gap = abs(a.timestamp - b.timestamp)
    ha, hb = _norm_hash(a.tx_hash), _norm_hash(b.tx_hash)
    if ha and hb:
        return gap if ha == hb else None
    return gap if gap <= _WINDOW[a.type] else None


def _pair(
    left: Iterable[CanonicalTx], right: Iterable[CanonicalTx],
) -> list[tuple[CanonicalTx, CanonicalTx]]:
    """時刻の近い順に 1 対 1 で対応付ける。"""
    right = list(right)
    scored = [
        (gap, i, j, a, b)
        for i, a in enumerate(left) for j, b in enumerate(right)
        if (gap := _gap(a, b)) is not None
    ]
    scored.sort(key=lambda s: s[:3])
    used_a: set[int] = set()
    used_b: set[int] = set()
    pairs = []
    for _, i, j, a, b in scored:
        if i not in used_a and j not in used_b:
            used_a.add(i)
            used_b.add(j)
            pairs.append((a, b))
    return pairs


def _excluded(ledger: Ledger, source_id: str) -> list[CanonicalTx]:
    return [e["tx"] for e in ledger.excluded_transactions() if e["source"] == source_id]


def drop_known(
    txs: list[CanonicalTx], ledger: Ledger, source_id: str,
) -> list[CanonicalTx]:
    """API から取った取引のうち、台帳にまだ無いもの（と約定が増えた売買）を返す。"""
    stored = {t.id: t for t in ledger.all(source=source_id, limit=None)}
    excluded = _excluded(ledger, source_id)
    excluded_ids = {t.id for t in excluded}

    # 売買: CSV にある注文は、CSV に載ったところまでを CSV に任せる
    csv_orders: dict[tuple[str, str, str], tuple[Decimal, datetime]] = {}
    for t in [*stored.values(), *excluded]:
        order = None if is_api_tx(t) else _order(t)
        if order:
            qty, last = csv_orders.get(order, (Decimal(0), t.timestamp))
            csv_orders[order] = (qty + _qty(t), max(last, t.timestamp))
    api_qty: dict[tuple[str, str, str], Decimal] = {}
    for t in txs:
        if order := _order(t):
            api_qty[order] = api_qty.get(order, Decimal(0)) + _qty(t)

    out: list[CanonicalTx] = []
    rest: list[CanonicalTx] = []
    for t in txs:
        if t.id in excluded_ids:
            continue
        old = stored.get(t.id)
        if old is not None:
            # 前回は約定の途中だった、または 1 日の境目で一部しか取れなかった注文。
            # 数量が増えたときだけ書き直す（減る方向には直さない）
            if t.type == TxType.TRADE and _qty(t) > _qty(old):
                out.append(t)
            continue
        order = _order(t)
        if order is None:
            rest.append(t)
        elif order not in csv_orders:
            out.append(t)
        else:
            csv_qty, csv_last = csv_orders[order]
            if api_qty[order] > csv_qty and t.timestamp > csv_last:
                out.append(t)  # CSV を落とした後に約定した分

    # 入出金・返金: CSV 側（手で足した取引も含む）と対応付いたものは入れない
    others = [t for t in [*stored.values(), *excluded] if not is_api_tx(t)]
    matched = {a.id for a, _ in _pair(rest, others)}
    return out + [t for t in rest if t.id not in matched]


def supersede_api(
    txs: list[CanonicalTx], ledger: Ledger, source_id: str,
) -> tuple[list[CanonicalTx], int, int]:
    """CSV の取引を入れる前に、API から入れてあった同じ取引を台帳から消す。

    (入れる CSV の取引, 置き換えた件数, 外した取引と同じなので落とした件数) を返す。
    """
    stored = {t.id: t for t in ledger.all(source=source_id, limit=None)}
    api_rows = [t for t in stored.values() if is_api_tx(t)]
    api_excluded = [t for t in _excluded(ledger, source_id) if is_api_tx(t)]
    if not txs or not (api_rows or api_excluded):
        return txs, 0, 0

    csv_end = max(t.timestamp for t in txs)
    by_id = {t.id: t for t in txs}
    orders = {o for t in txs if (o := _order(t))}
    remove: set[str] = set()
    keep_api: set[str] = set()
    for a in api_rows:
        order = _order(a)
        if order is None:
            continue
        same = by_id.get(a.id)
        if same is not None:
            if _qty(a) > _qty(same):
                keep_api.add(a.id)  # 約定の途中で落とした CSV。API の方が揃っている
        elif order in orders and a.timestamp <= csv_end:
            remove.add(a.id)        # 分の区切り方が違っていた注文

    # 既に台帳にある CSV の行は対応付けを済ませているので、相手探しに出さない
    fresh = [t for t in txs if t.id not in stored and t.type in _WINDOW]
    dropped: set[str] = set()
    excluded_ids = {t.id for t in api_excluded}
    for c, a in _pair(fresh, [t for t in api_rows + api_excluded if t.type in _WINDOW]):
        if a.id in excluded_ids:
            dropped.add(c.id)
        else:
            remove.add(a.id)

    for tx_id in remove:
        ledger.delete_by_id(tx_id)
    kept = [t for t in txs if t.id not in dropped and t.id not in keep_api]
    return kept, len(remove), len(dropped)
