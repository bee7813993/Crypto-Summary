"""PbrHistoryCsvSource（公式の取引履歴 lending_history / wallet_history）のテスト

重点検証:
- 日次の利息を日付×資産で合算し、返還時の獲得利息とは二重計上しない
- 旧システムから引き継いだ未受取の利息を欠落させない（元本は記録しない）
- 出庫手数料を出庫にまとめる。通貨名のネットワーク名を落とす。JST → UTC
- 2 ファイルを取り込むと、貸出中の残高 + ウォレット残高が再現する
- クローラー同期・旧形式の CSV と、どの順で取り込んでも二重にも欠落もしない
"""
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from crypto_summary.core.importer import import_file
from crypto_summary.core.ledger import Ledger
from crypto_summary.core.models import CanonicalTx, TxType
from crypto_summary.sources.jp.pbr_auto import PbrAutoCsvSource
from crypto_summary.sources.jp.pbr_crawl import (
    ARTIFACT_NAME,
    MARKER_NAME,
    VIEWER_TRANSFERS_NAME,
    sync_pbr_crawl,
)
from crypto_summary.sources.jp.pbr_events import HISTORY_ID_PREFIX
from crypto_summary.sources.jp.pbr_history import PbrHistoryCsvSource

_LENDING_HEADER = (
    "取引日時,レンディングID,レンディングプラン,取引区分,通貨名,元本数量,予定利息数量,"
    "獲得利息数量,参考レート (円),参考円換算額 (元本),参考円換算額 (予定利息),"
    "参考円換算額 (獲得利息),備考"
)
_WALLET_HEADER = (
    "取引日時,レンディングID,取引区分,通貨名,残高差分数量,運営からの付与等損益数量,"
    "参考レート (円),参考円換算額 (数量),参考円換算額 (損益),備考"
)

# クローラー同期は「当年」だけ pbr を掃除するので、同期が見る今日も固定する
pytestmark = pytest.mark.usefixtures("pbr_today")
_Y = 2026


def _lend(when: str, contract: str, kind: str, asset: str,
          principal: str, planned: str, realized: str = "") -> str:
    return (f"{_Y}/{when},{contract},レギュラー,{kind},{asset},{principal},{planned},"
            f"{realized},100.0,0,0,,")


def _wallet(when: str, contract: str, kind: str, asset: str,
            amount: str, pnl: str = "") -> str:
    return f"{_Y}/{when},{contract},{kind},{asset},{amount},{pnl},100.0,0,,"


# 契約 1: 移行（元本 1、未受取利息 0.5）→ 3 日分の利息 → 一部返還（獲得利息を先に充当）
# 契約 2: 途中から貸出。3/05 の利息は契約 1 と合算される
_LENDING = [
    _lend("03/02 11:31:03", "1", "システム移行", "BTC", "1.00000000", "0.50000000"),
    _lend("03/03 00:00:00", "1", "利息", "BTC", "0.00000000", "0.01000000"),
    _lend("03/04 00:00:01", "1", "利息", "BTC", "0.00000000", "0.01000000"),
    _lend("03/04 09:00:00", "2", "貸出", "BTC", "2.00000000", "0.00000000"),
    _lend("03/05 00:00:01", "1", "利息", "BTC", "0.00000000", "0.01000000"),
    _lend("03/05 00:00:02", "2", "利息", "BTC", "0.00000000", "0.02000000"),
    _lend("03/05 08:00:00", "1", "返還(一部)", "BTC",
          "-0.07000000", "-0.53000000", "0.53000000"),
]
_WALLET = [
    _wallet("03/04 08:00:00", "-", "入庫", "BTC", "2.00000000"),
    _wallet("03/04 09:00:00", "2", "貸出", "BTC", "-2.00000000"),
    _wallet("03/05 08:00:00", "1", "返還", "BTC", "0.60000000"),
    _wallet("03/05 08:30:00", "-", "出庫", "BTC", "-0.49000000"),
    _wallet("03/05 08:30:00", "-", "出庫手数料", "BTC", "-0.01000000", "-0.01000000"),
]
#: 移行時の元本。旧システムの入出金履歴で入っているはずの分
_OPENING = Decimal("1")
#: 最終残高: 貸出中（元本 2.93 + 未受取利息 0.02）+ ウォレット 0.10
_FINAL = Decimal("3.05")


def _write(path: Path, header: str, rows: list[str]) -> Path:
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8-sig")
    return path


@pytest.fixture
def lending_csv(tmp_path: Path) -> Path:
    return _write(tmp_path / "lending_history.csv", _LENDING_HEADER, _LENDING)


@pytest.fixture
def wallet_csv(tmp_path: Path) -> Path:
    return _write(tmp_path / "wallet_history.csv", _WALLET_HEADER, _WALLET)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "ledger.db"


def _load(tmp_path: Path, header: str, *rows: str):
    src = PbrHistoryCsvSource("pbr")
    return src, src.load(_write(tmp_path / "h.csv", header, list(rows)))


def _all(db_path: Path) -> list[CanonicalTx]:
    ledger = Ledger(db_path)
    try:
        return ledger.all(limit=None)
    finally:
        ledger.close()


def _balance(db_path: Path, asset: str = "BTC") -> Decimal:
    ledger = Ledger(db_path)
    try:
        return ledger.balances(source=["pbr", "pbr_crawl"]).get(asset, Decimal(0))
    finally:
        ledger.close()


# ---- 貸出の履歴 ----

def test_daily_interest_is_summed_per_day_and_asset(lending_csv):
    txs = PbrHistoryCsvSource("pbr").load(lending_csv)
    daily = [t for t in txs if t.raw["取引区分"] == "利息"]
    assert [t.received_amount for t in daily] == [
        Decimal("0.01"), Decimal("0.01"), Decimal("0.03")]
    assert all(t.type == TxType.REWARD and t.label == "daily_interest" for t in txs)
    assert daily[-1].raw["レンディングID別"] == {"1": "0.01000000", "2": "0.02000000"}


def test_times_are_japan_time(lending_csv):
    daily = [t for t in PbrHistoryCsvSource("pbr").load(lending_csv)
             if t.raw["取引区分"] == "利息"]
    assert daily[0].timestamp == datetime(_Y, 3, 2, 15, 0, tzinfo=timezone.utc)


def test_realized_interest_is_not_counted_twice(lending_csv):
    """返還時の獲得利息 0.53 は、移行時 0.5 + 日次 0.01 × 3 の累計と同じもの。"""
    src = PbrHistoryCsvSource("pbr")
    txs = src.load(lending_csv)
    assert sum(t.received_amount for t in txs) == Decimal("0.55")  # 契約 2 の 0.02 を含む
    assert src.skip_reasons == {"migration_principal": 1, "internal_move": 2}


def test_migration_records_accrued_interest_but_not_principal(lending_csv):
    migrated = [t for t in PbrHistoryCsvSource("pbr").load(lending_csv)
                if t.raw["取引区分"] == "システム移行"]
    assert [t.received_amount for t in migrated] == [Decimal("0.5")]


def test_return_with_unexplained_interest_is_reported(tmp_path):
    """予定利息と獲得利息が合わない返還は、黙って落とさず件数を出す。"""
    src, txs = _load(tmp_path, _LENDING_HEADER, _lend(
        "03/05 08:00:00", "1", "返還(全て)", "BTC", "-1", "-0.5", "0.4"))
    assert txs == []
    assert src.skip_reasons == {"return_interest_mismatch": 1}


def test_network_suffix_is_dropped_from_asset(tmp_path):
    _, txs = _load(tmp_path, _LENDING_HEADER, _lend(
        "03/03 00:00:00", "1", "利息", "USDC(ERC20)", "0.000000", "1.232877"))
    assert txs[0].received_asset == "USDC"
    assert txs[0].raw["通貨名"] == "USDC(ERC20)"


def test_corrected_interest_overwrites_instead_of_adding(tmp_path, db_path):
    for amount in ("0.01", "0.02"):
        path = _write(tmp_path / "l.csv", _LENDING_HEADER,
                      [_lend("03/03 00:00:00", "1", "利息", "BTC", "0", amount)])
        import_file(db_path, "pbr", "pbr", path)
    assert [t.received_amount for t in _all(db_path)] == [Decimal("0.02")]


# ---- ウォレットの履歴 ----

def test_withdrawal_fee_is_merged(wallet_csv):
    src = PbrHistoryCsvSource("pbr")
    deposit, withdraw = src.load(wallet_csv)
    assert (deposit.type, deposit.received_amount) == (TxType.DEPOSIT, Decimal("2"))
    assert withdraw.type == TxType.WITHDRAW
    assert (withdraw.sent_asset, withdraw.sent_amount) == ("BTC", Decimal("0.49"))
    assert (withdraw.fee_asset, withdraw.fee_amount) == ("BTC", Decimal("0.01"))
    assert withdraw.timestamp == datetime(_Y, 3, 4, 23, 30, tzinfo=timezone.utc)
    assert src.skip_reasons == {"internal_move": 2}


def test_unpaired_fee_is_recorded_as_fee(tmp_path):
    _, txs = _load(tmp_path, _WALLET_HEADER, _wallet(
        "03/05 08:30:00", "-", "出庫手数料", "XRP", "-0.01", "-0.01"))
    assert [(t.type, t.fee_asset, t.fee_amount) for t in txs] == [
        (TxType.FEE, "XRP", Decimal("0.01"))]


def test_operator_grant_is_reward_and_unknown_kind_is_reported(tmp_path):
    src, txs = _load(
        tmp_path, _WALLET_HEADER,
        _wallet("03/05 08:30:00", "-", "キャンペーン付与", "BTC", "0.001", "0.001"),
        _wallet("03/06 08:30:00", "-", "調整", "BTC", "0.002"),
    )
    assert [(t.type, t.label, t.received_amount) for t in txs] == [
        (TxType.REWARD, "admin_grant", Decimal("0.001"))]
    assert src.skip_reasons == {"unknown_kubun:調整": 1}


def test_identical_rows_keep_distinct_ids(tmp_path):
    row = _wallet("03/05 08:30:00", "-", "入庫", "BTC", "0.001")
    _, txs = _load(tmp_path, _WALLET_HEADER, row, row)
    assert len({t.id for t in txs}) == 2


# ---- 形式の判定 ----

def test_auto_detects_both_files(lending_csv, wallet_csv):
    for path, count in ((lending_csv, 4), (wallet_csv, 2)):
        txs = PbrAutoCsvSource("pbr").load(path)
        assert len(txs) == count
        assert all(t.id.startswith(HISTORY_ID_PREFIX) for t in txs)


def test_unreadable_values_are_errors_not_silent_drops(tmp_path):
    with pytest.raises(ValueError, match="2 行目の取引日時"):
        _load(tmp_path, _LENDING_HEADER, "昨日,1,レギュラー,利息,BTC,0,0.01,,1,0,0,,")
    with pytest.raises(ValueError, match="数値として読めない"):
        _load(tmp_path, _LENDING_HEADER,
              _lend("03/03 00:00:00", "1", "利息", "BTC", "0", "abc"))


# ---- 台帳への取り込み ----

@pytest.mark.parametrize("reverse", [False, True])
def test_both_files_reproduce_site_balance(lending_csv, wallet_csv, db_path, reverse):
    files = [lending_csv, wallet_csv]
    for path in files[::-1] if reverse else files:
        import_file(db_path, "pbr", "pbr", path)
    assert _balance(db_path) + _OPENING == _FINAL


def test_reimport_adds_nothing(lending_csv, wallet_csv, db_path):
    for path in (lending_csv, wallet_csv):
        import_file(db_path, "pbr", "pbr", path)
    before = {t.id for t in _all(db_path)}
    for path in (lending_csv, wallet_csv):
        result = import_file(db_path, "pbr", "pbr", path)
        assert (result.imported, result.replaced) == (0, 0)
    assert {t.id for t in _all(db_path)} == before


# ---- 旧形式の CSV との突き合わせ ----

_OLD_TRANSFERS = "\n".join([
    "日付,通貨種別,区分,数量,備考",
    f"{_Y}-01-10,BTC,入庫,1,旧システム",
    f"{_Y}-03-02,BTC,返還利息,0.3,旧システム",   # 移行日の利確。移行の行とは別物
    f"{_Y}-03-04,BTC,入庫,2,",
    f"{_Y}-03-04,BTC,利息,0.01,",
    f"{_Y}-03-05,BTC,利息,0.02,",
    f"{_Y}-03-05,BTC,返還利息,0.01,",
    f"{_Y}-03-05,BTC,出庫,-0.5,",
]) + "\n"


@pytest.mark.parametrize("old_first", [True, False])
def test_old_format_rows_give_way_to_history(
    lending_csv, wallet_csv, db_path, tmp_path, old_first,
):
    old = tmp_path / "old.csv"
    old.write_text(_OLD_TRANSFERS, encoding="cp932")
    new = [lending_csv, wallet_csv]
    results = {p: import_file(db_path, "pbr", "pbr", p)
               for p in ([old, *new] if old_first else [*new, old])}
    if old_first:
        assert results[lending_csv].replaced == 3
        assert results[wallet_csv].replaced == 2
    else:
        assert results[old].skip_reasons["official_history_exists"] == 5
    # 旧システムの入庫 1 と、移行日の利確利息 0.3 は残る
    assert _balance(db_path) == _FINAL + Decimal("0.3")


def test_other_account_and_manual_rows_are_untouched(lending_csv, db_path):
    def reward(tx_id: str, source: str) -> CanonicalTx:
        return CanonicalTx(
            id=tx_id, source=source, type=TxType.REWARD, label="daily_interest",
            timestamp=datetime(_Y, 3, 4, tzinfo=timezone.utc),
            received_asset="BTC", received_amount=Decimal("9"))

    ledger = Ledger(db_path)
    ledger.upsert_many([reward("manual:1", "pbr"), reward("x", "pbr_family"),
                        reward("y", "pbr_crawl")])
    ledger.close()
    import_file(db_path, "pbr", "pbr", lending_csv)
    ids = {t.id for t in _all(db_path)}
    assert {"manual:1", "x"} <= ids and "y" not in ids

    # 別名の口座へ入れたときは、クローラー側の口座には触れない
    ledger = Ledger(db_path)
    ledger.upsert(reward("y", "pbr_crawl"))
    ledger.close()
    import_file(db_path, "pbr", "pbr_family", lending_csv)
    ids = {t.id for t in _all(db_path)}
    assert "y" in ids and "x" not in ids


# ---- クローラー同期との突き合わせ ----

@pytest.fixture
def crawl_dir(tmp_path: Path) -> Path:
    """同じ期間をクロールした結果。移行前の入庫はビューア側にだけある。"""
    d = tmp_path / "outputs"
    d.mkdir()
    files = {
        ARTIFACT_NAME: {
            "end_date": f"{_Y}-03-05",
            "daily_ranges": [
                {"date_from": f"{_Y}-03-03", "date_to": f"{_Y}-03-04",
                 "currency": "BTC", "daily_expected_interest": "0.01"},
                {"date_from": f"{_Y}-03-05", "date_to": f"{_Y}-03-05",
                 "currency": "BTC", "daily_expected_interest": "0.02"},
            ],
            "wallet_events": [{"date": f"{_Y}-03-05", "currency": "BTC",
                               "type": "返還利息", "amount": "0.01"}],
            "transfer_events": [
                {"date": f"{_Y}-03-04", "currency": "BTC", "type": "入庫", "amount": "2"},
                {"date": f"{_Y}-03-05", "currency": "BTC", "type": "出庫", "amount": "-0.5"},
            ],
            "balance_snapshots": [{"date": f"{_Y}-03-05", "currency": "BTC",
                                   "amount": str(_FINAL), "accrued_interest": "0.52"}],
        },
        MARKER_NAME: {"runId": "r1", "phase": "done", "failedCurrencies": []},
        VIEWER_TRANSFERS_NAME: {"version": 2, "rows": [
            {"日付": f"{_Y}-01-10", "通貨種別": "BTC", "区分": "入庫", "数量": "1"}]},
    }
    old = time.time() - 3600
    for name, data in files.items():
        path = d / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.utime(path, (old, old))
    return d


def _history_ids(db_path: Path) -> set[str]:
    return {t.id for t in _all(db_path) if t.id.startswith(HISTORY_ID_PREFIX)}


def test_history_replaces_crawled_rows_file_by_file(
    lending_csv, wallet_csv, crawl_dir, db_path,
):
    sync_pbr_crawl(db_path, crawl_dir)
    # クロールだけでは、移行時に引き継いだ利息 0.5 が欠けている
    assert _balance(db_path) == _FINAL - Decimal("0.5")

    # 貸出の履歴だけを入れた時点で、入出金まで消えてはいけない
    assert import_file(db_path, "pbr", "pbr", lending_csv).replaced == 4
    assert _balance(db_path) == _FINAL
    assert import_file(db_path, "pbr", "pbr", wallet_csv).replaced == 2
    assert _balance(db_path) == _FINAL


@pytest.mark.parametrize("sync_first", [True, False])
def test_crawl_sync_keeps_history_and_old_system_rows(
    lending_csv, wallet_csv, crawl_dir, db_path, sync_first,
):
    """当年の公式データを同期が消さない。移行前のビューア分も読み飛ばさない。"""
    if sync_first:
        sync_pbr_crawl(db_path, crawl_dir)
    for path in (lending_csv, wallet_csv):
        import_file(db_path, "pbr", "pbr", path)
    official = _history_ids(db_path)

    for _ in range(2):
        result = sync_pbr_crawl(db_path, crawl_dir)
        assert _history_ids(db_path) == official
        assert "pbr" not in result["deleted"]
        assert result["parsed"] == result["parsed_viewer"] == 1   # 1/10 の入庫だけ
        assert result["skip_reasons"]["official_history_exists"] == 6
        assert [(r["status"], r["drift"]) for r in result["reconciliation"]] == [("ok", "0")]
        assert _balance(db_path) == _FINAL


def test_crawl_fills_what_history_does_not_cover(lending_csv, crawl_dir, db_path):
    """公式側に無い出来事（ここでは入出金）はクロール結果で補う。"""
    import_file(db_path, "pbr", "pbr", lending_csv)
    sync_pbr_crawl(db_path, crawl_dir)
    assert _balance(db_path) == _FINAL


def test_reconciliation_ignores_history_after_the_snapshot(
    wallet_csv, crawl_dir, db_path, tmp_path,
):
    """クロールより後の日まである公式データで、残高照合が要確認にならない。"""
    longer = _write(tmp_path / "longer.csv", _LENDING_HEADER, [
        *_LENDING, _lend("03/06 00:00:01", "1", "利息", "BTC", "0", "0.01")])
    for path in (longer, wallet_csv):
        import_file(db_path, "pbr", "pbr", path)
    result = sync_pbr_crawl(db_path, crawl_dir)
    assert result["reconciliation"][0]["status"] == "ok"
    assert _balance(db_path) == _FINAL + Decimal("0.01")


def test_deleting_history_batches_then_syncing_restores_crawl(
    lending_csv, wallet_csv, crawl_dir, db_path,
):
    sync_pbr_crawl(db_path, crawl_dir)
    crawled = {t.id for t in _all(db_path)}
    batches = [import_file(db_path, "pbr", "pbr", p).batch_id
               for p in (lending_csv, wallet_csv)]
    ledger = Ledger(db_path)
    for batch in batches:
        ledger.delete_import_batch(batch)
    ledger.close()
    sync_pbr_crawl(db_path, crawl_dir)
    assert {t.id for t in _all(db_path)} == crawled
