"""bitFlyer TradeHistory アダプタのテスト

特に「通貨1数量の符号で増減を判定する」ロジック（外部送付の返金など）を検証する。
"""
from decimal import Decimal
from pathlib import Path

import pytest

from crypto_summary.sources.jp.bitflyer import BitflyerTradeCsvSource
from crypto_summary.core.models import TxType

_HEADER = (
    '"取引日時","通貨","取引種別","取引価格","通貨1","通貨1数量","手数料",'
    '"通貨1の対円レート","通貨2","通貨2数量","手数料(JPY)","課税区分","自己・媒介","注文 ID","備考"'
)


def _write_csv(tmp_path: Path, *rows: str) -> Path:
    p = tmp_path / "TradeHistory.csv"
    p.write_text("﻿" + _HEADER + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return p


def _load(tmp_path: Path, *rows: str):
    src = BitflyerTradeCsvSource("bitflyer")
    return src.load(_write_csv(tmp_path, *rows))


def test_buy_trade(tmp_path):
    txs = _load(tmp_path,
        '"2021/09/15 22:28:41","BTC/JPY","買い","410624","BTC","0.0486977","0",'
        '"410624","JPY","-20,000","0","","媒介","JOR1",""')
    assert len(txs) == 1
    tx = txs[0]
    assert tx.type == TxType.TRADE
    assert tx.received_asset == "BTC"
    assert tx.received_amount == Decimal("0.0486977")
    assert tx.sent_asset == "JPY"
    assert tx.sent_amount == Decimal("20000")


def test_external_withdraw_negative_is_withdraw(tmp_path):
    txs = _load(tmp_path,
        '"2025/09/29 16:18:53","BTC","外部送付","0","BTC","-0.1","0",'
        '"0","","0","0","","","CWD1",""')
    tx = txs[0]
    assert tx.type == TxType.WITHDRAW
    assert tx.sent_asset == "BTC"
    assert tx.sent_amount == Decimal("0.1")


def test_external_withdraw_positive_is_deposit(tmp_path):
    """正値の外部送付（キャンセル/返金）は残高が増えるので DEPOSIT 扱い。"""
    txs = _load(tmp_path,
        '"2025/09/29 16:13:40","BTC","外部送付","0","BTC","0.1","0",'
        '"0","","0","0","","","CWD2",""')
    tx = txs[0]
    assert tx.type == TxType.DEPOSIT
    assert tx.received_asset == "BTC"
    assert tx.received_amount == Decimal("0.1")


def test_fee_negative_is_fee(tmp_path):
    txs = _load(tmp_path,
        '"2025/09/29 16:18:53","BTC","送付手数料","0","BTC","-0.0004","0",'
        '"0","","0","0","","","CWD1",""')
    tx = txs[0]
    assert tx.type == TxType.FEE
    assert tx.fee_asset == "BTC"
    assert tx.fee_amount == Decimal("0.0004")


def test_fee_positive_is_refund(tmp_path):
    """正値の送付手数料は返金なので増加扱い。"""
    txs = _load(tmp_path,
        '"2025/09/29 16:13:40","BTC","送付手数料","0","BTC","0.0004","0",'
        '"0","","0","0","","","CWD2",""')
    tx = txs[0]
    assert tx.type == TxType.DEPOSIT
    assert tx.received_asset == "BTC"
    assert tx.received_amount == Decimal("0.0004")


def test_deposit_and_receive(tmp_path):
    txs = _load(tmp_path,
        '"2018/02/27 20:17:18","BTC","預入","0","BTC","0.0499","0",'
        '"0","","0","0","","","MDP1",""',
        '"2021/06/17 06:02:30","BTC","受取","0","BTC","0.00000116","0",'
        '"0","","0","0","","","RCV1",""')
    assert all(t.type == TxType.DEPOSIT for t in txs)
    assert txs[0].received_amount == Decimal("0.0499")


def test_collateral_transfer(tmp_path):
    """証拠金預入(負)=出, 引出(正)=入 の内部振替。"""
    txs = _load(tmp_path,
        '"2018/07/17 13:40:38","BTC","証拠金預入","0","BTC","-0.19069494","0",'
        '"0","","0","0","","","COL1",""',
        '"2024/02/22 12:59:52","BTC","証拠金引出","0","BTC","0.08820782","0",'
        '"0","","0","0","","","COL2",""')
    dep = next(t for t in txs if t.raw["注文 ID"] == "COL1")
    wd  = next(t for t in txs if t.raw["注文 ID"] == "COL2")
    assert dep.type == TxType.TRANSFER and dep.sent_asset == "BTC"
    assert wd.type == TxType.TRANSFER and wd.received_asset == "BTC"


# ---------------------------------------------------------------------------
# 日時: CSV は日本時間（JST）で書かれているので UTC に変換して保持する
# ---------------------------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402

from crypto_summary.sources.jp.bitflyer import (  # noqa: E402
    BitflyerCollateralCsvSource,
    BitflyerConversionCsvSource,
)


def test_trade_history_timestamp_is_jst(tmp_path):
    """「取引日時」は JST。UTC では 9 時間前になる。"""
    txs = _load(tmp_path,
        '"2021/09/15 22:28:41","BTC/JPY","買い","410624","BTC","0.0486977","0",'
        '"410624","JPY","-20,000","0","","媒介","JOR1",""')
    assert txs[0].timestamp == datetime(2021, 9, 15, 13, 28, 41, tzinfo=timezone.utc)


def test_trade_history_timestamp_crosses_date_boundary(tmp_path):
    """JST の朝 9 時前は UTC では前日になる（年またぎも同様）。"""
    txs = _load(tmp_path,
        '"2022/01/01 06:02:30","BTC","受取","0","BTC","0.00000116","0",'
        '"0","","0","0","","","RCV1",""')
    assert txs[0].timestamp == datetime(2021, 12, 31, 21, 2, 30, tzinfo=timezone.utc)


def test_trade_history_id_does_not_depend_on_timezone(tmp_path):
    """id は CSV の文字列から作るので、日時の解釈を直しても既存行と同じ id になる。"""
    from crypto_summary.core.models import CanonicalTx
    row = ('"2021/09/15 22:28:41","BTC/JPY","買い","410624","BTC","0.0486977","0",'
           '"410624","JPY","-20,000","0","","媒介","JOR1",""')
    tx = _load(tmp_path, row)[0]
    raw_key = "2021/09/15 22:28:41|買い|BTC|0.0486977|JOR1"
    assert tx.id == CanonicalTx.make_id("bitflyer", raw_key)


def test_collateral_history_timestamp_is_jst(tmp_path):
    p = tmp_path / "CollateralHistory.csv"
    p.write_text(
        "\ufeff日時,通貨等,操作,ペア,取引損益,ファンディングレート,手数料\n"
        "2024/02/22 08:59:52,JPY,決済,FX_BTC_JPY,1200,0,0\n",
        encoding="utf-8",
    )
    txs = BitflyerCollateralCsvSource("bitflyer_collateral").load(p)
    assert txs[0].timestamp == datetime(2024, 2, 21, 23, 59, 52, tzinfo=timezone.utc)


def test_conversion_history_timestamp_is_jst(tmp_path):
    p = tmp_path / "ConversionHistory.csv"
    p.write_text(
        "\ufeff日時,通貨等,変動量\n"
        "2017/08/18 14:51:57,JPY,\"-10,000\"\n"
        "2017/08/18 14:51:57,BTC,0.0218\n",
        encoding="utf-8",
    )
    txs = BitflyerConversionCsvSource("bitflyer_conversion").load(p)
    assert txs[0].timestamp == datetime(2017, 8, 18, 5, 51, 57, tzinfo=timezone.utc)
