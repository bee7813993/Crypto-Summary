"""PbrLendingCsvSource のテスト

重点検証:
- 旧システム（〜2026-03-02）の貸出数量は入金として読むこと。入金の記録が別に
  あるときに落とす処理は test_pbr_events.py で確かめる
- 新システムの貸出数量は内部移動なので計上しないこと。返還数量はどちらでも計上しない
- 予定利息(未受取)はスキップし、利確数量のみ REWARD として計上すること
- cp932 / UTF-8(BOM) いずれのエンコーディングでも読めること
"""
from decimal import Decimal
from pathlib import Path

import pytest

from crypto_summary.sources.jp.pbr_lending import PbrLendingCsvSource
from crypto_summary.core.models import TxType

_HEADER = (
    "日付,通貨種別,貸出数量,総単日受取予定利息,総累計受取予定利息,"
    "返還数量,返還受取利息（利確数量）,手数料（送金・解約）,"
    "プレミアム移行数量,プレミアム移行受取利息（利確数量）,"
    "プレミアム満期数量,プレミアム満期受取利息（利確数量）,"
    "運営からの付与数量（利確数量）,総貸出元本残高,総受取数量,ご参考レート,備考"
)


def _write_csv(tmp_path: Path, *rows: str) -> Path:
    p = tmp_path / "pbr.csv"
    p.write_text(_HEADER + "\n" + "\n".join(rows) + "\n", encoding="cp932")
    return p


def _load(tmp_path: Path, *rows: str):
    src = PbrLendingCsvSource("pbr_lending")
    return src.load(_write_csv(tmp_path, *rows))


def test_wrong_format_transfers_rejected(tmp_path):
    """入出金履歴形式（「貸出数量」「返還数量」列なし）を渡すと明示エラーになる。"""
    p = tmp_path / "transfers.csv"
    p.write_text(
        "日付,通貨種別,区分,数量,備考\n2026-03-31,BTC,入庫,0.1,入出金履歴\n",
        encoding="cp932",
    )
    with pytest.raises(ValueError, match="貸出日次レポートの形式ではありません"):
        PbrLendingCsvSource("pbr_lending").load(p)


@pytest.mark.parametrize("day", ["2025-09-30", "2026-03-02"])
def test_old_system_lending_is_deposit(tmp_path, day):
    """旧システムでは入金＝貸出開始なので、貸出数量を入金として読む。"""
    txs = _load(tmp_path,
        f"{day},BTC,0.1000000000,0,0,0,0,0,0,0,0,0,0,0,0,16877648.58,")
    assert [(t.type, t.received_asset, t.received_amount, t.label) for t in txs] == [
        (TxType.DEPOSIT, "BTC", Decimal("0.1"), "pbr_deposit")]


def test_corrected_lending_amount_keeps_id(tmp_path):
    """書き出し直しで金額が変わっても ID は同じ（別の入金として増えない）。"""
    first, second = (_load(tmp_path,
        f"2025-09-30,BTC,{qty},0,0,0,0,0,0,0,0,0,0,0,0,16877648.58,")[0]
        for qty in ("0.1", "0.2"))
    assert first.id == second.id


def test_planned_interest_skipped(tmp_path):
    """予定利息(未受取)の行は何も生成しない。"""
    txs = _load(tmp_path,
        "2025-10-01,BTC,0,0.0000274000,0.0000274000,0,0,0,0,0,0,0,0,0.1,0,17450607.57,")
    assert txs == []


def test_realized_interest_is_reward(tmp_path):
    """利確数量 >0 (プレミアム移行受取利息) は REWARD。"""
    txs = _load(tmp_path,
        "2025-11-04,BTC,0,0.0000274000,0.0009590000,0,0,0,0.0040000000,0.0009590000,0,0,0,0.1,0.0009590000,15597040.51,")
    assert len(txs) == 1
    tx = txs[0]
    assert tx.type == TxType.REWARD
    assert tx.received_asset == "BTC"
    assert tx.received_amount == Decimal("0.0009590000")
    assert tx.label == "premium_migration_interest"


def test_old_system_return_is_reported_not_recorded(tmp_path):
    """返還数量は出金と推測しないが、黙って落とさず件数を出す。"""
    src = PbrLendingCsvSource("pbr_lending")
    txs = src.load(_write_csv(tmp_path,
        "2026-01-15,BTC,0,0,0,0.1018889500,0,0,0,0,0,0,0,0,0,14000000,"))
    assert txs == []
    assert src.skip_reasons == {"old_system_return": 1}


@pytest.mark.parametrize("encoding", ["cp932", "utf-8-sig", "utf-8"])
def test_reads_multiple_encodings(tmp_path, encoding):
    """Shift_JIS / UTF-8(BOM付き・なし) のいずれでも同じ結果になる。"""
    row = "2025-11-04,BTC,0,0.0000274000,0.0009590000,0,0,0,0.0040000000,0.0009590000,0,0,0,0.1,0.0009590000,15597040.51,"
    p = tmp_path / "pbr.csv"
    p.write_text(_HEADER + "\n" + row + "\n", encoding=encoding)
    txs = PbrLendingCsvSource("pbr_lending").load(p)
    assert len(txs) == 1
    assert txs[0].type == TxType.REWARD
    assert txs[0].received_asset == "BTC"
    assert txs[0].received_amount == Decimal("0.0009590000")


# ---- 新システムの貸出・返還は内部移動 ----

@pytest.mark.parametrize("day", ["2026-03-03", "2026-03-31"])
def test_new_system_lending_qty_not_recorded(tmp_path, day):
    """新システムの貸出は貸出準備ウォレットからの内部移動で、入金ではない。"""
    txs = _load(tmp_path,
        f"{day},BTC,0.1000000000,0,0,0,0,0,0,0,0,0,0,0,0,16877648.58,")
    assert txs == []


@pytest.mark.parametrize("day", ["2026-01-15", "2026-04-15"])
def test_return_qty_never_recorded(tmp_path, day):
    """返還数量も日付によらず計上しない。"""
    txs = _load(tmp_path,
        f"{day},BTC,0,0,0,0.1018889500,0,0,0,0,0,0,0,0,0,14000000,")
    assert txs == []


def test_new_system_reward_still_recorded(tmp_path):
    """新システムでも利確 (REWARD) は引き続き記録される。"""
    txs = _load(tmp_path,
        "2026-04-20,BTC,0,0.0000274,0.0009590000,0,0,0,0.004,0.0009590000,0,0,0,0.1,0.0009590000,15597040.51,")
    assert len(txs) == 1
    assert txs[0].type == TxType.REWARD
    assert txs[0].label == "premium_migration_interest"


def test_balance_matches_reported_principal(tmp_path):
    """レポート単体の残高が、総貸出元本残高（元本 + 利確した利息）と一致する。"""
    txs = _load(tmp_path,
        "2025-09-30,BTC,0.1000000000,0,0,0,0,0,0,0,0,0,0,0,0,16877648.58,",
        "2025-11-04,BTC,0,0.0000274,0.0009590000,0,0,0,0.004,0.0009590000,0,0,0,0.1,0.0009590000,15597040.51,",
        "2025-12-09,BTC,0,0.0000278,0.0009299500,0,0,0,0.004,0.0009299500,0,0,0,0.1009590000,0.0009299500,14537141.73,")
    balance = Decimal("0")
    for tx in txs:
        if tx.received_amount:
            balance += tx.received_amount
        if tx.sent_amount:
            balance -= tx.sent_amount
    assert balance == Decimal("0.1018889500")


def test_no_skip_counting(tmp_path):
    """予定利息のみの行は構造上の埋め草なので skipped に数えない。"""
    src = PbrLendingCsvSource("pbr_lending")
    src.load(_write_csv(tmp_path,
        "2025-10-01,BTC,0,0.0000274000,0.0000274000,0,0,0,0,0,0,0,0,0.1,0,17450607.57,",
        "2025-10-02,BTC,0,0.0000274000,0.0000548000,0,0,0,0,0,0,0,0,0.1,0,17450607.57,"))
    assert src.skipped == 0
    assert src.skip_reasons == {}
