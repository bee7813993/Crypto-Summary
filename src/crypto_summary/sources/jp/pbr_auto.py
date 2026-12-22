"""PBR Lending CSV 自動判定アダプタ

取引履歴（新システムの公式エクスポート）・日次レポート・入出金履歴を自動識別して
処理する。ヘッダー列を読んで振り分けるため、形式を意識せずアップロードできる。

  レンディングID / 取引区分 列あり → PbrHistoryCsvSource（取引履歴 lending / wallet）
  貸出数量 / 返還数量 列あり → PbrLendingCsvSource（日次レポート）
  区分 / 数量 列あり         → PbrTransfersCsvSource（入出金履歴）
"""
from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import TYPE_CHECKING

from ...core.models import CanonicalTx
from ..base import CsvSourceAdapter, read_csv_text
from .pbr_history import PbrHistoryCsvSource, is_pbr_history
from .pbr_lending import PbrLendingCsvSource
from .pbr_transfers import PbrTransfersCsvSource

if TYPE_CHECKING:
    from ...core.ledger import Ledger


class PbrAutoCsvSource(CsvSourceAdapter):
    """PBR Lending CSV（取引履歴／日次レポート／入出金履歴）自動判定パーサー"""

    #: 直近の load() で選ばれた形式のアダプタ
    _sub: CsvSourceAdapter | None = None

    def load(self, path: Path) -> list[CanonicalTx]:
        self._reset_skips()
        text = read_csv_text(path)
        first_row = next(csv.reader(io.StringIO(text)), [])
        headers = [h.strip() for h in first_row]

        sub: CsvSourceAdapter
        if is_pbr_history(headers):
            sub = PbrHistoryCsvSource(self.source_id)
        elif "貸出数量" in headers or "返還数量" in headers:
            sub = PbrLendingCsvSource(self.source_id)
        elif "区分" in headers and "数量" in headers:
            sub = PbrTransfersCsvSource(self.source_id)
        else:
            raise ValueError(
                "PBR Lending のCSV形式を識別できませんでした。"
                f"検出されたヘッダー: {', '.join(headers) or '（空）'}"
            )

        txs = sub.load(path)
        self._sub = sub
        self._forward_counts(sub)
        return txs

    def reconcile(self, txs: list[CanonicalTx], ledger: Ledger) -> list[CanonicalTx]:
        # 既存データとの突き合わせ方は形式ごとに違う
        if self._sub is None:
            return super().reconcile(txs, ledger)
        txs = self._sub.reconcile(txs, ledger)
        self._forward_counts(self._sub)
        return txs

    def _forward_counts(self, sub: CsvSourceAdapter) -> None:
        # Web UI は常に「自動判定」で取り込むため、転送しないとスキップ件数が消える
        self.skipped = sub.skipped
        self.skip_reasons = dict(sub.skip_reasons)
        self.replaced = sub.replaced
