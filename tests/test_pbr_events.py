"""PBR の取り込み経路どうしの突き合わせ（pbr_events）のテスト

2026-03-02 のシステム移行をまたぐデータを、日次レポート・入出金履歴・取引履歴・
クローラー同期から取り込む。同じ出来事が何通りの経路で入っても、どの順で
取り込んでも、欠落も二重計上もしないことを確かめる。
"""
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal
from itertools import permutations
from pathlib import Path

import pytest

from crypto_summary.core.importer import import_file
from crypto_summary.core.ledger import Ledger
from crypto_summary.core.models import CanonicalTx, TxType
from crypto_summary.sources.jp.pbr_crawl import (
    ARTIFACT_NAME,
    MARKER_NAME,
    VIEWER_LEDGER_NAME,
    VIEWER_TRANSFERS_NAME,
    sync_pbr_crawl,
)
from crypto_summary.sources.jp.pbr_events import LENDING_DEPOSIT_ID_PREFIX

pytestmark = pytest.mark.usefixtures("pbr_today")

_DAILY_COLUMNS = (
    "日付", "通貨種別", "貸出数量", "総単日受取予定利息", "総累計受取予定利息",
    "返還数量", "返還受取利息（利確数量）", "手数料（送金・解約）",
    "プレミアム移行数量", "プレミアム移行受取利息（利確数量）",
    "プレミアム満期数量", "プレミアム満期受取利息（利確数量）",
    "運営からの付与数量（利確数量）", "総貸出元本残高", "総受取数量",
    "ご参考レート", "備考",
)
_PREMIUM = "プレミアム移行受取利息（利確数量）"
_RETURN = "返還受取利息（利確数量）"


def _daily_row(day: str, asset: str, **values: str) -> dict[str, str]:
    row = dict.fromkeys(_DAILY_COLUMNS, "0.0000000000")
    row.update({"日付": day, "通貨種別": asset, "備考": "", **values})
    return row


# 旧システム: BTC は 12/30 に入金して 1/3 に貸出。USDC は同じ日の 2 件の入金が 1 行に
# まとまる。プレミアム移行で BTC の利息 0.01 を利確する。
_DAILY = [
    _daily_row("2026-01-03", "BTC", 貸出数量="0.5000000000"),
    _daily_row("2026-01-04", "BTC", 総単日受取予定利息="0.0001"),
    _daily_row("2026-01-13", "BTC", **{_PREMIUM: "0.0100000000"}),
    _daily_row("2026-01-13", "USDC", 貸出数量="300.0000000000"),
    _daily_row("2026-03-02", "BTC", 総単日受取予定利息="0.0001"),
]
_OLD_DEPOSITS = [
    ("2025-12-30", "BTC", "入庫", "0.499999999999999988"),   # 手作り CSV の丸め誤差
    ("2026-01-13", "USDC", "入庫", "100"),
    ("2026-01-13", "USDC", "入庫", "200"),
]
_LENDING_HISTORY = """\
取引日時,レンディングID,レンディングプラン,取引区分,通貨名,元本数量,予定利息数量,獲得利息数量,備考
2026/03/02 11:31:03,1,レギュラー,システム移行,BTC,0.51000000,0.02000000,,
2026/03/02 11:31:03,2,レギュラー,システム移行,USDC(ERC20),300.000000,1.500000,,
2026/03/03 00:00:00,1,レギュラー,利息,BTC,0.00000000,0.00100000,,
2026/03/04 00:00:01,1,レギュラー,利息,BTC,0.00000000,0.00100000,,
2026/03/04 08:00:00,1,レギュラー,返還(一部),BTC,-0.07800000,-0.02200000,0.02200000,
"""
_WALLET_HISTORY = """\
取引日時,レンディングID,取引区分,通貨名,残高差分数量,運営からの付与等損益数量,備考
2026/03/04 07:00:00,-,入庫,BTC,2.00000000,,
2026/03/04 08:00:00,1,返還,BTC,0.10000000,,
"""
#: BTC: 元本 0.5 + 利確 0.01 + 移行時の未受取 0.02 + 新システムの利息 0.002 + 入庫 2
_EXPECTED = {"BTC": Decimal("2.532"), "USDC": Decimal("301.5")}


@pytest.fixture
def files(tmp_path: Path) -> dict[str, Path]:
    contents = {
        "daily": "\n".join([",".join(_DAILY_COLUMNS),
                            *(",".join(r.values()) for r in _DAILY)]) + "\n",
        "transfers": "\n".join(["日付,通貨種別,区分,数量,備考",
                                *(",".join(r) + "," for r in _OLD_DEPOSITS)]) + "\n",
        "lending": _LENDING_HISTORY,
        "wallet": _WALLET_HISTORY,
    }
    paths = {}
    for name, text in contents.items():
        paths[name] = tmp_path / f"{name}.csv"
        paths[name].write_text(text, encoding="cp932")
    return paths


@pytest.fixture
def crawl_dir(tmp_path: Path) -> Path:
    """新システムのクロール結果と、クローラー画面へ手動インポートした旧システム分。"""
    d = tmp_path / "outputs"
    d.mkdir()
    data = {
        ARTIFACT_NAME: {
            "end_date": "2026-03-04",
            "daily_ranges": [{"date_from": "2026-03-03", "date_to": "2026-03-03",
                              "currency": "BTC", "daily_expected_interest": "0.001"}],
            "wallet_events": [{"date": "2026-03-04", "currency": "BTC",
                               "type": "返還利息", "amount": "0.001"}],
            "transfer_events": [{"date": "2026-03-04", "currency": "BTC",
                                 "type": "入庫", "amount": "2"}],
        },
        MARKER_NAME: {"runId": "r1", "phase": "done", "failedCurrencies": []},
        VIEWER_TRANSFERS_NAME: {"rows": [
            dict(zip(("日付", "通貨種別", "区分", "数量"), r)) for r in _OLD_DEPOSITS]},
        VIEWER_LEDGER_NAME: {"rows": _DAILY},
    }
    old = time.time() - 3600
    for name, body in data.items():
        (d / name).write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        os.utime(d / name, (old, old))
    return d


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "ledger.db"


def _all(db_path: Path) -> list[CanonicalTx]:
    ledger = Ledger(db_path)
    try:
        return ledger.all(limit=None)
    finally:
        ledger.close()


def _balances(db_path: Path) -> dict[str, Decimal]:
    """丸め誤差を落とした残高。"""
    ledger = Ledger(db_path)
    try:
        return {a: v.quantize(Decimal("1E-10")).normalize().quantize(Decimal("0.001"))
                for a, v in ledger.balances().items()}
    finally:
        ledger.close()


def _seed(db_path: Path, tx_id: str, day: str, asset: str, amount: str) -> None:
    ledger = Ledger(db_path)
    ledger.upsert(CanonicalTx(
        id=tx_id, source="pbr", type=TxType.DEPOSIT, label="pbr_deposit",
        timestamp=datetime.fromisoformat(day).replace(tzinfo=timezone.utc),
        received_asset=asset, received_amount=Decimal(amount)))
    ledger.close()


def _expected() -> dict[str, Decimal]:
    return {a: v.quantize(Decimal("0.001")) for a, v in _EXPECTED.items()}


# ---- 全体: 組み合わせと順序 ----

@pytest.mark.parametrize("year", [2026, 2027])
@pytest.mark.parametrize("steps", [
    ("daily", "lending", "wallet"),                        # 公式の CSV だけ
    ("daily", "transfers", "lending", "wallet"),
    ("daily", "transfers", "sync"),
    ("daily", "lending", "wallet", "sync"),
], ids="+".join)
def test_any_order_gives_the_same_balance(
    files, crawl_dir, tmp_path, pbr_today, steps, year,
):
    """年が明けて「当年」でなくなった 2026 年のデータでも同じ。"""
    pbr_today(year, 1, 5)
    expected = _expected()
    if "lending" not in steps:
        # 移行時の未受取利息は取引履歴にしか無い
        expected = {"BTC": expected["BTC"] - Decimal("0.02"),
                    "USDC": expected["USDC"] - Decimal("1.5")}
    for n, order in enumerate(permutations(steps)):
        db = tmp_path / f"{n}.db"
        for step in (*order, *order):   # 2 周目は取り込み直し
            if step == "sync":
                sync_pbr_crawl(db, crawl_dir)
            else:
                import_file(db, "pbr", "pbr", files[step])
        assert _balances(db) == expected, order


# ---- 旧システムの入金は日次レポートの貸出数量 ----

def _deposits(db_path: Path) -> list[tuple[str, str, Decimal]]:
    return [(t.timestamp.date().isoformat(), t.received_asset, t.received_amount)
            for t in _all(db_path) if t.type == TxType.DEPOSIT]


_REPORTED = [("2026-01-03", "BTC", Decimal("0.5")), ("2026-01-13", "USDC", Decimal("300"))]


def test_lending_quantity_is_the_deposit(files, db_path):
    import_file(db_path, "pbr", "pbr", files["daily"])
    assert _deposits(db_path) == _REPORTED
    assert all(t.id.startswith(LENDING_DEPOSIT_ID_PREFIX)
               for t in _all(db_path) if t.type == TxType.DEPOSIT)


@pytest.mark.parametrize("order", [("daily", "transfers"), ("transfers", "daily")])
def test_report_wins_over_other_deposit_records(files, db_path, order):
    """手作りの CSV に同じ入金があっても、公式のレポートの日付と金額になる。"""
    results = {name: import_file(db_path, "pbr", "pbr", files[name]) for name in order}
    assert _deposits(db_path) == _REPORTED
    if order[0] == "daily":
        assert results["transfers"].skip_reasons == {"daily_report_exists": 3}
    else:
        assert results["daily"].replaced == 3


def test_manual_deposit_is_kept_and_not_doubled(files, db_path):
    _seed(db_path, "manual:1", "2026-01-13", "USDC", "300")
    result = import_file(db_path, "pbr", "pbr", files["daily"])
    assert result.skip_reasons == {"deposit_already_recorded": 1}
    assert [t.id for t in _all(db_path) if t.received_asset == "USDC"] == ["manual:1"]


def test_reimport_after_adding_the_same_deposit_manually(files, db_path):
    """レポートを取り込んだ後に同じ入金を手動で足して入れ直しても、二重に残らない。"""
    import_file(db_path, "pbr", "pbr", files["daily"])
    _seed(db_path, "manual:1", "2025-12-30", "BTC", "0.5")
    result = import_file(db_path, "pbr", "pbr", files["daily"])
    assert (result.replaced, result.skip_reasons) == (1, {"deposit_already_recorded": 1})
    assert [d for d in _deposits(db_path) if d[1] == "BTC"] == [
        ("2025-12-30", "BTC", Decimal("0.5"))]


@pytest.mark.parametrize("day, amount", [("2025-12-01", "300"), ("2026-01-12", "50")])
def test_different_deposit_is_kept(files, db_path, day, amount):
    """日付が離れている入金や金額の違う入金は別の入金。レポート側も必ず記録する。"""
    _seed(db_path, "x", day, "USDC", amount)
    import_file(db_path, "pbr", "pbr", files["daily"])
    assert _balances(db_path)["USDC"] == Decimal("300") + Decimal(amount)


def test_same_report_under_another_default_source_is_not_doubled(files, db_path):
    """CLI の既定のソース ID (pbr_lending) で入れた分も、同じ口座として扱う。"""
    import_file(db_path, "pbr_lending", "pbr_lending", files["daily"])
    before = _balances(db_path)
    import_file(db_path, "pbr", "pbr", files["daily"])
    assert _balances(db_path) == before


# ---- クローラー同期 ----

def test_deposits_survive_sync_after_importing_daily_report(files, crawl_dir, db_path):
    """回帰: 日次レポートを入れて同期すると、同じ年の入金が台帳から消えていた。"""
    sync_pbr_crawl(db_path, crawl_dir)
    before = _balances(db_path)
    import_file(db_path, "pbr", "pbr", files["daily"])
    assert _balances(db_path) == before
    result = sync_pbr_crawl(db_path, crawl_dir)
    assert _balances(db_path) == before
    assert _deposits(db_path)[:2] == _REPORTED
    # 12/30 の BTC、1/13 の USDC 2 件と利確
    assert result["skip_reasons"]["official_import_exists:2025"] == 1
    assert result["skip_reasons"]["official_import_exists:2026"] == 3


def test_official_files_leave_nothing_from_the_crawler(files, crawl_dir, db_path):
    """公式ファイルを重ねるだけで、クローラー由来のデータはすべて置き換わる。"""
    sync_pbr_crawl(db_path, crawl_dir)
    for name in ("daily", "lending", "wallet"):
        import_file(db_path, "pbr", "pbr", files[name])
    assert {t.source for t in _all(db_path)} == {"pbr"}
    assert _balances(db_path) == _expected()


def test_dry_run_counts_match_the_real_sync(crawl_dir, db_path, tmp_path, pbr_today):
    pbr_today(2027)
    report = tmp_path / "new_days.csv"
    report.write_text("\n".join([
        ",".join(_DAILY_COLUMNS),
        ",".join(_daily_row("2026-03-04", "BTC", **{_RETURN: "0.022"}).values()),
    ]) + "\n", encoding="cp932")
    import_file(db_path, "pbr", "pbr", report)
    preview = sync_pbr_crawl(db_path, crawl_dir, dry_run=True)
    result = sync_pbr_crawl(db_path, crawl_dir)
    assert preview["deleted"] == result["deleted"] == {"pbr": 1, "total": 1}


def test_sync_does_not_wash_the_old_system_period(files, crawl_dir, db_path, tmp_path):
    """移行日の新システムの取引でクロール期間が 3/2 から始まっても、旧システムの
    公式データは消さない。"""
    artifact = json.loads((crawl_dir / ARTIFACT_NAME).read_text(encoding="utf-8"))
    artifact["transfer_events"].append(
        {"date": "2026-03-02", "currency": "ETH", "type": "入庫", "amount": "1"})
    (crawl_dir / ARTIFACT_NAME).write_text(json.dumps(artifact), encoding="utf-8")
    report = tmp_path / "last_day.csv"
    report.write_text("\n".join([
        ",".join(_DAILY_COLUMNS),
        ",".join(_daily_row("2026-03-02", "XRP", 貸出数量="10",
                            **{_RETURN: "0.5"}).values()),
    ]) + "\n", encoding="cp932")
    import_file(db_path, "pbr", "pbr", report)
    sync_pbr_crawl(db_path, crawl_dir, force=True)
    balances = _balances(db_path)
    assert (balances["XRP"], balances["ETH"]) == (Decimal("10.5"), Decimal("1"))


@pytest.mark.parametrize("report_first", [True, False])
@pytest.mark.parametrize("year", [2026, 2027])
def test_new_system_daily_report_yields_to_complete_interest(
    crawl_dir, db_path, tmp_path, pbr_today, report_first, year,
):
    """新システム期間の日次レポートは利確した分しか無い。毎日の利息と二重にしない。"""
    pbr_today(year, 1, 5)
    report = tmp_path / "new_days.csv"
    report.write_text("\n".join([
        ",".join(_DAILY_COLUMNS),
        ",".join(_daily_row("2026-03-04", "BTC", 貸出数量="1", **{_RETURN: "0.022"}).values()),
    ]) + "\n", encoding="cp932")
    if report_first:
        import_file(db_path, "pbr", "pbr", report)
    sync_pbr_crawl(db_path, crawl_dir)
    if not report_first:
        result = import_file(db_path, "pbr", "pbr", report)
        assert result.skip_reasons == {"interest_already_recorded": 1}
    assert _balances(db_path)["BTC"] == Decimal("2.512")
