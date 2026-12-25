"""PBR Lending 公式取引履歴 CSV（新システムの当年分エクスポート）アダプタ

対象ファイル（UTF-8 BOM 付き。どちらもヘッダーから判定する）:

  lending_history_<開始>_<終了>.csv   貸出ごとの履歴
      取引日時, レンディングID, レンディングプラン, 取引区分, 通貨名, 元本数量,
      予定利息数量, 獲得利息数量, 参考レート (円), 参考円換算額 (…), 備考
  wallet_history_<開始>_<終了>.csv    貸出準備ウォレットの履歴
      取引日時, レンディングID, 取引区分, 通貨名, 残高差分数量,
      運営からの付与等損益数量, 参考レート (円), 参考円換算額 (…), 備考

2 つで 1 組。利息は貸出の履歴、入出金と手数料はウォレットの履歴から取る。

貸出の履歴 (lending_history):
  利息          : 契約ごとに毎日 1 行。日付×資産で合算し REWARD(daily_interest)
  システム移行  : 旧システムから引き継いだ契約。未受取の利息（予定利息数量）だけを
                  REWARD(daily_interest) として記録する。旧システムのデータは
                  利確した利息しか持たないので、ここで入れないと欠落する。
                  元本は旧システムの日次レポート・入出金履歴から入るので入れない。
  貸出 / 返還   : 貸出準備ウォレット ⇔ 貸出 の内部移動。記録しない。

獲得利息数量を記録しない理由:
  返還時の「獲得利息数量」は、それまでに積み上がった「予定利息数量」の合計そのもの。
  （移行時の未受取利息 + 日次の利息の累計。実データの返還はすべて一致した。）
  日次の利息を記録しているので、両方を入れると二重計上になる。
  合計が合わない返還（中途解約で利息が減る等）は実例が無く、推測で処理せずに
  return_interest_mismatch として件数を出す。

ウォレットの履歴 (wallet_history):
  入庫          : DEPOSIT
  出庫          : WITHDRAW。同時刻・同じ資産の「出庫手数料」行は手数料としてまとめる
  貸出 / 返還   : 内部移動。記録しない（返還額には利息が含まれるが、上記のとおり
                  利息は貸出の履歴から入れる）
  運営からの付与等: 残高差分がすべて損益で正のものは REWARD(admin_grant)
  その他        : 推測で分類せず、理由付きでスキップ計上する

日時は日本時間なので UTC へ変換して保持する。

他の PBR データとの関係:
  この CSV は公式の確定データなので、同じ出来事が別の経路
  （クローラー同期 pbr_crawl、旧形式・手作りの CSV）にもあれば、こちらを正とする。
  - 取り込み時に、同じ「日付・種類・資産」の別経路の取引を置き換える（reconcile）
  - 後からのクローラー同期・旧形式 CSV は、その「日付・種類・資産」を飛ばす
  突き合わせを期間ではなく出来事の単位にしているのは、2 ファイルを別々に
  取り込むため（片方だけの時点で、もう片方が担う取引まで消さない）と、
  期間の途切れたエクスポートがあっても間のデータを失わないため。
  旧システムの期間も含めた優先順位は pbr_events にまとめてある。
"""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING

from ...core.models import CanonicalTx, TxType
from ..base import CsvSourceAdapter, read_csv_text
from .pbr_events import HISTORY_ID_PREFIX, asset_name, event_key, is_history, linked_txs

if TYPE_CHECKING:
    from ...core.ledger import Ledger

_LENDING_COLUMNS = frozenset(
    {"取引日時", "レンディングID", "取引区分", "通貨名", "予定利息数量", "獲得利息数量"})
_WALLET_COLUMNS = frozenset(
    {"取引日時", "レンディングID", "取引区分", "通貨名", "残高差分数量"})

_DATE_FMT = "%Y/%m/%d %H:%M:%S"
_JST = timezone(timedelta(hours=9))
_ZERO = Decimal("0")

_MIGRATION = "システム移行"
_INTEREST = "利息"


def is_lending_history(headers: list[str]) -> bool:
    return _LENDING_COLUMNS <= set(headers)


def is_wallet_history(headers: list[str]) -> bool:
    return _WALLET_COLUMNS <= set(headers)


def is_pbr_history(headers: list[str]) -> bool:
    """この形式（貸出の履歴 / ウォレットの履歴）のヘッダーか。"""
    return is_lending_history(headers) or is_wallet_history(headers)


# ---------------------------------------------------------------------------
# 値の解釈
# ---------------------------------------------------------------------------

def _parse_ts(value: str) -> datetime:
    return datetime.strptime(value, _DATE_FMT).replace(tzinfo=_JST).astimezone(timezone.utc)


def _amount(value: str | None) -> Decimal:
    """数量列。空欄は「該当なし」なので 0。"""
    text = (value or "").strip().replace(",", "")
    return Decimal(text) if text else _ZERO


def _plain(value: Decimal) -> str:
    """ID の材料に使う表記。桁数や指数表記の揺れを吸収する。"""
    return f"{value.normalize():f}"


class PbrHistoryCsvSource(CsvSourceAdapter):
    """PBR Lending 公式取引履歴 CSV（貸出の履歴 / ウォレットの履歴）パーサー"""

    def load(self, path: Path) -> list[CanonicalTx]:
        self._reset_skips()
        reader = csv.DictReader(io.StringIO(read_csv_text(path)))
        headers = [(h or "").strip() for h in (reader.fieldnames or [])]
        reader.fieldnames = headers
        if is_lending_history(headers):
            build = self._lending_txs
        elif is_wallet_history(headers):
            build = self._wallet_txs
        else:
            raise ValueError(
                "PBR Lending の取引履歴（lending_history / wallet_history）の"
                "形式ではありません。"
                f"検出されたヘッダー: {', '.join(headers) or '（空）'}"
            )
        rows: list[tuple[datetime, dict[str, str]]] = []
        for raw in reader:
            row = {k: (v or "").strip() for k, v in raw.items() if isinstance(k, str)}
            if not any(row.values()):
                continue
            try:
                rows.append((_parse_ts(row["取引日時"]), row))
            except ValueError as e:
                raise ValueError(
                    f"{reader.line_num} 行目の取引日時を読み取れません: "
                    f"{row['取引日時']!r}") from e
        try:
            txs = build(rows)
        except InvalidOperation as e:
            raise ValueError("数量の列に数値として読めない値があります") from e
        txs.sort(key=lambda t: (t.timestamp, t.id))
        return txs

    def reconcile(self, txs: list[CanonicalTx], ledger: Ledger) -> list[CanonicalTx]:
        """同じ出来事を別経路で取り込み済みなら、この CSV の内容に置き換える。"""
        txs = super().reconcile(txs, ledger)
        keys = {event_key(t) for t in txs} - {None}
        for old in linked_txs(ledger, self.source_id):
            if not is_history(old) and event_key(old) in keys:
                ledger.delete_by_id(old.id)
                self.replaced += 1
        return txs

    def _make_id(self, *parts: str) -> str:
        return HISTORY_ID_PREFIX + CanonicalTx.make_id(self.source_id, "|".join(parts))

    # ------------------------------------------------------------------
    # 貸出の履歴 → 利息
    # ------------------------------------------------------------------

    def _lending_txs(self, rows: list[tuple[datetime, dict[str, str]]]) -> list[CanonicalTx]:
        groups: dict[tuple[str, str, str], list[tuple[datetime, dict[str, str], Decimal]]] = {}
        for ts, row in rows:
            kind = row["取引区分"]
            planned = _amount(row["予定利息数量"])
            if kind in (_INTEREST, _MIGRATION):
                if kind == _MIGRATION and _amount(row.get("元本数量")) != _ZERO:
                    self._skip("migration_principal")
                if planned != _ZERO:
                    day = ts.astimezone(_JST).date().isoformat()
                    groups.setdefault((day, kind, asset_name(row["通貨名"])), []).append(
                        (ts, row, planned))
            elif kind == "貸出":
                self._skip("internal_move")
            elif kind.startswith("返還"):
                # 返還で取り崩す予定利息（負）と獲得利息（正）は打ち消し合うはず
                settled = planned + _amount(row["獲得利息数量"]) == _ZERO
                self._skip("internal_move" if settled else "return_interest_mismatch")
            else:
                self._skip(f"unknown_kubun:{kind}")

        txs: list[CanonicalTx] = []
        for (day, kind, asset), entries in groups.items():
            total = sum((amount for *_, amount in entries), _ZERO)
            if total <= _ZERO:
                self._skip("negative_interest")
                continue
            ts, first, _ = min(entries, key=lambda e: e[0])
            breakdown: dict[str, str] = {}
            for _, row, amount in entries:
                contract = row["レンディングID"]
                breakdown[contract] = str(Decimal(breakdown.get(contract, "0")) + amount)
            txs.append(CanonicalTx(
                # ID に金額を含めない。書き出し直した CSV で金額が訂正されていたら、
                # 別の取引として増やさずに上書きする。
                id=self._make_id("lending", day, kind, asset),
                source=self.source_id,
                timestamp=ts,
                type=TxType.REWARD,
                received_asset=asset,
                received_amount=total,
                label="daily_interest",
                raw={
                    "取引日時": first["取引日時"],
                    "取引区分": kind,
                    "通貨名": first["通貨名"],
                    "予定利息数量": str(total),
                    "レンディングID別": breakdown,
                    "参考レート (円)": first.get("参考レート (円)", ""),
                    "由来": "lending_history",
                },
            ))
        return txs

    # ------------------------------------------------------------------
    # ウォレットの履歴 → 入出金・手数料・付与
    # ------------------------------------------------------------------

    def _wallet_txs(self, rows: list[tuple[datetime, dict[str, str]]]) -> list[CanonicalTx]:
        # 出庫手数料は出庫と別の行（同時刻・同じ資産）で出る
        fees: dict[tuple[datetime, str], list[tuple[dict[str, str], Decimal]]] = {}
        others: list[tuple[datetime, dict[str, str], str, Decimal]] = []
        for ts, row in rows:
            asset = asset_name(row["通貨名"])
            amount = _amount(row["残高差分数量"])
            if amount == _ZERO:
                continue
            if row["取引区分"].endswith("手数料") and amount < _ZERO:
                fees.setdefault((ts, asset), []).append((row, -amount))
            else:
                others.append((ts, row, asset, amount))

        seen: dict[str, int] = {}
        txs: list[CanonicalTx] = []

        def add(ts: datetime, row: dict[str, str], asset: str, amount: Decimal,
                tx_type: TxType, label: str, **fields) -> None:
            base = "|".join((row["取引日時"], row["取引区分"], asset, _plain(amount)))
            seen[base] = seen.get(base, 0) + 1
            # 同じ秒・同じ額の行が複数あっても潰れないよう、2 件目から連番を付ける
            suffix = () if seen[base] == 1 else (f"#{seen[base]}",)
            txs.append(CanonicalTx(
                id=self._make_id("wallet", base, *suffix), source=self.source_id,
                timestamp=ts, type=tx_type, label=label,
                raw={**row, **fields.pop("extra", {}), "由来": "wallet_history"},
                **fields,
            ))

        for ts, row, asset, amount in others:
            kind = row["取引区分"]
            if kind in ("貸出", "返還"):
                self._skip("internal_move")
            elif kind in ("入庫", "出庫") and amount > _ZERO:
                add(ts, row, asset, amount, TxType.DEPOSIT, "pbr_deposit",
                    received_asset=asset, received_amount=amount)
            elif kind in ("入庫", "出庫"):
                fee: dict = {}
                pending = fees.get((ts, asset))
                if pending:
                    fee_row, fee_amount = pending.pop(0)
                    fee = {"fee_asset": asset, "fee_amount": fee_amount,
                           "extra": {fee_row["取引区分"]: fee_row["残高差分数量"]}}
                add(ts, row, asset, amount, TxType.WITHDRAW, "pbr_withdrawal",
                    sent_asset=asset, sent_amount=-amount, **fee)
            elif amount > _ZERO and _amount(row.get("運営からの付与等損益数量")) == amount:
                add(ts, row, asset, amount, TxType.REWARD, "admin_grant",
                    received_asset=asset, received_amount=amount)
            else:
                self._skip(f"unknown_kubun:{kind}")

        # 出庫と組にならなかった手数料
        for (ts, asset), pending in fees.items():
            for row, amount in pending:
                add(ts, row, asset, amount, TxType.FEE, "pbr_fee",
                    fee_asset=asset, fee_amount=amount)
        return txs
