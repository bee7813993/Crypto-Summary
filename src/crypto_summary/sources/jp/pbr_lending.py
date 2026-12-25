"""PBR Lending 日次レポート CSV アダプタ (Shift_JIS / UTF-8 自動判定)

列構成:
  日付, 通貨種別, 貸出数量, 総単日受取予定利息, 総累計受取予定利息,
  返還数量, 返還受取利息（利確数量）, 手数料（送金・解約）,
  プレミアム移行数量, プレミアム移行受取利息（利確数量）,
  プレミアム満期数量, プレミアム満期受取利息（利確数量）,
  運営からの付与数量（利確数量）, 総貸出元本残高, 総受取数量,
  ご参考レート, 備考

旧システム（～2026-03-02）の公式エクスポート。記録するのは次の 2 つ:

  利確した利息: 「利確数量」列が >0 の行を REWARD にする（実際の受取）。
                「予定利息」列は未受取なので記録しない。移行の時点で未受取だった分は、
                新システムの取引履歴 (pbr_history) の「システム移行」の行から入る。
  貸出数量    : 旧システムでは入金＝貸出開始だったので、入金として DEPOSIT にする。
                ただし入出金の記録（入出金履歴・クローラー画面への手動インポート・
                手動追加）に同じ入金があれば、実際の入金日を持つそちらを正とし、
                取り込み時に落とす。記録が後から届いた場合は入れ替わる (pbr_events)。

記録しないもの:
  - 新システム（2026-03-03～）の貸出数量。貸出準備ウォレットからの内部移動で、
    PBR 全体の保有残高は変わらない。
  - 返還数量・手数料。返還数量が利息や手数料を含むかを確かめられる実例が無いので、
    出金は推測せず入出金履歴に任せる。旧システムの行は old_system_return として
    件数を出す。

新システムの期間を含むレポートを取り込んでも、毎日の利息を持つ経路（取引履歴・
クローラー・入出金履歴）があればそちらを使うので、利息は二重にならない。
"""
from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING

from ...core.models import CanonicalTx, TxType
from ..base import CsvSourceAdapter, read_csv_text
from .pbr_events import LENDING_DEPOSIT_ID_PREFIX, is_old_system, reconcile_daily_report

if TYPE_CHECKING:
    from ...core.ledger import Ledger

_DATE_FMT = "%Y-%m-%d"

_ZERO = Decimal("0")


def _d(value: str) -> Decimal:
    v = value.strip()
    if not v:
        return _ZERO
    try:
        return Decimal(v)
    except InvalidOperation:
        return _ZERO


class PbrLendingCsvSource(CsvSourceAdapter):
    """PBR Lending 日次レポート CSV パーサー"""

    def load(self, path: Path) -> list[CanonicalTx]:
        self._reset_skips()
        txs: list[CanonicalTx] = []
        text = read_csv_text(path)  # Shift_JIS / UTF-8(BOM) 自動判定
        reader = csv.DictReader(io.StringIO(text))
        # フォーマット検証: 日次レポートは「貸出数量」「返還数量」列を持つ。
        # 入出金履歴 (pbr_transfers) を誤って選ぶと無言で0件になるため明示エラー。
        fieldnames = [f.strip() for f in (reader.fieldnames or [])]
        if "貸出数量" not in fieldnames and "返還数量" not in fieldnames:
            raise ValueError(
                "貸出日次レポートの形式ではありません（「貸出数量」「返還数量」列が見つかりません）。"
                "入出金履歴の場合は「PBR Lending（入出金履歴）」を選択してください。"
            )
        for i, row in enumerate(reader):
            txs.extend(self._parse_row(row, i))
        return txs

    def reconcile(self, txs: list[CanonicalTx], ledger: Ledger) -> list[CanonicalTx]:
        return reconcile_daily_report(self, super().reconcile(txs, ledger), ledger)

    def _parse_row(self, row: dict[str, str], idx: int) -> list[CanonicalTx]:
        # このレポートは全日付・全通貨の行を持ち、大半は利確が無い（予定利息のみ）。
        # 構造上の埋め草なので skip カウンタには計上しない。
        results: list[CanonicalTx] = []

        ts    = datetime.strptime(row["日付"].strip(), _DATE_FMT).replace(tzinfo=timezone.utc)
        asset = row["通貨種別"].strip().upper()

        # --- 旧システムの貸出＝入金（入金の記録があれば reconcile で落とす） ---
        if is_old_system(ts.date()):
            lent = _d(row.get("貸出数量") or "")
            if lent > _ZERO:
                results.append(CanonicalTx(
                    # 金額は ID に含めない。書き出し直しで訂正されたら上書きする。
                    id=LENDING_DEPOSIT_ID_PREFIX + CanonicalTx.make_id(
                        self.source_id, f"{ts.date().isoformat()}|貸出数量|{asset}"),
                    source=self.source_id,
                    timestamp=ts,
                    type=TxType.DEPOSIT,
                    received_asset=asset,
                    received_amount=lent,
                    label="pbr_deposit",
                    raw=dict(row),
                ))
            if any(_d(row.get(col) or "") > _ZERO
                   for col in ("返還数量", "手数料（送金・解約）")):
                self._skip("old_system_return")

        # --- 確定利息（利確）→ REWARD ---
        confirmed_cols = [
            ("返還受取利息（利確数量）",           "return_interest"),
            ("プレミアム移行受取利息（利確数量）",  "premium_migration_interest"),
            ("プレミアム満期受取利息（利確数量）",  "premium_maturity_interest"),
            ("運営からの付与数量（利確数量）",       "admin_grant"),
        ]
        for col, label in confirmed_cols:
            qty = _d(row.get(col, ""))
            if qty > _ZERO:
                raw_key = f"{row['日付']}|{col}|{asset}|{row.get(col,'')}"
                results.append(CanonicalTx(
                    id=CanonicalTx.make_id(self.source_id, raw_key),
                    source=self.source_id,
                    timestamp=ts,
                    type=TxType.REWARD,
                    received_asset=asset,
                    received_amount=qty,
                    label=label,
                    raw=dict(row),
                ))

        return results
