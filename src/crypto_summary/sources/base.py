from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ..core.models import CanonicalTx

if TYPE_CHECKING:
    from ..core.ledger import Ledger


@dataclass(frozen=True)
class RejectedRow:
    """取引所が却下した（実行されていない）原本の行。

    id   : この行を記録していたら付いていた取引 ID（台帳の照合に使う）
    key  : 取引所側の取引 ID（Nexo の Transaction など）
    status: 原本に書かれていた状態（rejected など）
    row  : 原本の行そのもの
    """
    id: str
    key: str
    status: str
    row: dict[str, str]


def require_columns(
    fieldnames: list[str] | None,
    required: tuple[str, ...],
    format_hint: str,
) -> None:
    """CSV ヘッダーに必要な列が揃っているか検証する。

    別形式のファイル（他サービスのエクスポートや集計CSVなど）を選んで
    しまったとき、KeyError('列名') という手掛かりのないエラーではなく、
    どの列が無いか・実際のヘッダーが何か・どのファイルを選ぶべきかが
    ひと目で分かるメッセージで落とすためのもの。
    """
    fields = [f.strip() for f in (fieldnames or [])]
    missing = [c for c in required if c not in fields]
    if not missing:
        return
    found = "、".join(fields[:12]) + ("…" if len(fields) > 12 else "")
    raise ValueError(
        f"{format_hint}ではないようです。"
        f"必要な列が見つかりません: {'、'.join(missing)}"
        f" / このファイルの列: {found if found else '(ヘッダーなし)'}"
    )


def read_csv_text(path: Path, encodings: tuple[str, ...] = ("utf-8-sig", "cp932")) -> str:
    """CSV をエンコーディング自動判定で読み込む。

    UTF-8（BOM 付き含む）と Shift_JIS(cp932) の両方に対応する。
    ``encodings`` を先頭から順に試し、最初に成功したものを採用する。
    SJIS のバイト列は UTF-8 として解釈すると大半が UnicodeDecodeError に
    なるため、utf-8-sig → cp932 の順で安全に判定できる。
    """
    raw = path.read_bytes()
    last_err: UnicodeDecodeError | None = None
    for enc in encodings:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError as e:
            last_err = e
    # すべて失敗した場合は最後の cp932 を置換付きで読む（取り込み継続を優先）
    if last_err is not None:
        return raw.decode(encodings[-1], errors="replace")
    return raw.decode(encodings[-1])


class CsvSourceAdapter(ABC):
    """CSV アダプタの基底クラス。

    スキップ件数の計上（任意）:
      アダプタが「読めたが記録対象外」として落とした行を ``_skip(reason)`` で
      数えておくと、``load()`` 後に ``skipped`` / ``skip_reasons`` から取得できる。
      Web の取り込み結果に表示され、「入れたのに反映されない」の原因が見える。

      計上するのは *実データを持つ行を意図的に落とした場合のみ*。
      構造上ほぼ全行が対象外になるような形式（日次レポートの予定利息行など）は
      数えない。数えると意味のない巨大な件数になり、本当に見てほしい
      「未知の区分がある」というシグナルが埋もれるため。
    """

    def __init__(self, source_id: str):
        self.source_id = source_id
        self.skipped: int = 0
        self.skip_reasons: dict[str, int] = {}
        # 取引所が「却下」と明示した行（実行されていない取引）。記録はしないが、
        # 以前のバージョンで取り込み済みの行を台帳から外すとき
        # （crypto-summary exclude-rejected）に原本として使う。
        self.rejected: list[RejectedRow] = []
        # reconcile() で置き換えた（台帳から消した）既存の取引の件数
        self.replaced: int = 0

    def _reset_skips(self) -> None:
        """load() の冒頭で呼ぶ。同一インスタンスの再利用でも件数が累積しない。"""
        self.skipped = 0
        self.skip_reasons = {}
        self.rejected = []

    def _skip(self, reason: str) -> None:
        """記録対象外として落とした行を理由別に計上する。"""
        self.skipped += 1
        self.skip_reasons[reason] = self.skip_reasons.get(reason, 0) + 1

    def _reject(self, row: RejectedRow, reason: str) -> None:
        """取引所が却下した行として落とす（スキップとして数え、原本の行も控える）。"""
        self.rejected.append(row)
        self._skip(reason)

    @abstractmethod
    def load(self, path: Path) -> list[CanonicalTx]:
        ...

    def reconcile(self, txs: list[CanonicalTx], ledger: Ledger) -> list[CanonicalTx]:
        """台帳へ入れる直前に、既に入っている取引と突き合わせる。

        load() と違って台帳を読むので、取り込み処理からのみ呼ぶ。

        既定では、取り込み先の口座に SUMM の取引レポートを取り込んであれば、
        レポートが覆う期間の行を飛ばす（その期間は SUMM を正とする。同じ出来事を
        二重に入れないため）。同じ出来事が別の CSV にも載る取引所（Bybit の
        入出金など）は、これを呼んだうえで既存の取引にまとめる処理を足す。
        """
        # summ_report はこのモジュールを読み込むため、ここで遅延 import する
        from .summ_report import summ_coverage

        coverage = summ_coverage(ledger, self.source_id)
        if coverage is None:
            return txs
        start, end = coverage
        reason = f"SUMM の取引レポートがある期間（{start:%Y-%m-%d}〜{end:%Y-%m-%d}）"
        kept: list[CanonicalTx] = []
        for t in txs:
            ts = t.timestamp if t.timestamp.tzinfo else t.timestamp.replace(tzinfo=timezone.utc)
            if start <= ts <= end:
                self._skip(reason)
            else:
                kept.append(t)
        return kept
