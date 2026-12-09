"""Nexo が却下した出金の扱い（取り込み・既存行の除外・再取り込み）のテスト。

以前のバージョンは Details が「rejected / ...」の出金も出金として取り込み、
出金額と手数料を残高から引いていた。
- 今の取り込みでは記録しない（残高・資産推移・申告用 CSV のどれにも出ない）
- 取り込み済みの行は exclude-rejected で原本と照合してから外す
- 外した行は同じ CSV を取り込み直しても戻らない
- 完了した出金は従来どおり反映される
"""
import base64
import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

from crypto_summary.cli import cli
from crypto_summary.core.importer import import_file
from crypto_summary.core.ledger import Ledger
from crypto_summary.core.models import CanonicalTx, TxType

_HEADER = ("Transaction,Type,Input Currency,Input Amount,Output Currency,Output Amount,"
           "USD Equivalent,Fee,Fee Currency,Details,Date / Time (UTC)")

# 日付は資産推移（直近 90 日）に入るよう、今日からの相対で決める
_D_DEPOSIT = date.today() - timedelta(days=20)
_D_REJECTED = date.today() - timedelta(days=10)
_D_APPROVED = date.today() - timedelta(days=5)

_DEPOSIT = (f"NXTDEP1,Top up Crypto,USDT,10000.00000000,USDT,10000.00000000,$10000.00,-,-,"
            f'"approved / USDT Top Up",{_D_DEPOSIT} 00:00:00')
# 実データの却下された出金と同じ形（ID だけ架空）
_REJECTED = (f"NXTREJ1,Withdrawal,USDT,-6700.09025500,USDT,6699.99087200,$6690.98,"
             f'0.09938300,USDT,"rejected / USDT withdrawal",{_D_REJECTED} 03:05:51')
_APPROVED = (f"NXTOK1,Withdrawal,USDT,-1000.00000000,USDT,1000.00000000,$1000.00,-,-,"
             f'"approved / USDT withdrawal",{_D_APPROVED} 01:22:17')

SID = "nexo_auto"
REJ_ID = CanonicalTx.make_id(SID, "NXTREJ1")
OK_ID = CanonicalTx.make_id(SID, "NXTOK1")
REJECTED_EFFECT = Decimal("6700.189638")   # 出金額 6700.090255 + 手数料 0.099383


def _csv(tmp_path: Path, *rows: str, name: str = "nexo_transactions.csv") -> Path:
    p = tmp_path / name
    p.write_text(_HEADER + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return p


def _row_dict(line: str) -> dict:
    import csv
    import io
    return next(csv.DictReader(io.StringIO(_HEADER + "\n" + line + "\n")))


def _legacy_rejected_tx(raw: dict | None = None) -> CanonicalTx:
    """修正前のパーサーが却下された出金から作っていた取引。"""
    return CanonicalTx(
        id=REJ_ID, source=SID,
        timestamp=datetime.combine(_D_REJECTED, datetime.min.time(), timezone.utc)
        .replace(hour=3, minute=5, second=51),
        type=TxType.WITHDRAW,
        sent_asset="USDT", sent_amount=Decimal("6700.09025500"),
        fee_asset="USDT", fee_amount=Decimal("0.09938300"),
        raw=raw if raw is not None else _row_dict(_REJECTED),
    )


def _usdt(db: Path) -> Decimal:
    led = Ledger(db)
    try:
        return led.balances(source=SID).get("USDT", Decimal(0))
    finally:
        led.close()


def _run(db: Path, *args: str, input: str | None = None):
    return CliRunner().invoke(cli, ["--db", str(db), *args], input=input)


@pytest.fixture
def legacy_db(tmp_path: Path) -> Path:
    """修正前のバージョンで取り込んだ台帳（却下された出金が入っている）。"""
    db = tmp_path / "ledger.db"
    import_file(db, "nexo_auto", SID, _csv(tmp_path, _DEPOSIT, _APPROVED))
    led = Ledger(db)
    try:
        led.upsert(_legacy_rejected_tx())
    finally:
        led.close()
    return db


# --- 取り込み ---------------------------------------------------------------

def test_import_skips_rejected_and_keeps_approved(tmp_path):
    db = tmp_path / "ledger.db"
    res = import_file(db, "nexo_auto", SID, _csv(tmp_path, _DEPOSIT, _REJECTED, _APPROVED))
    assert res.imported == 2
    assert res.skip_reasons == {"Nexo が却下した取引（Withdrawal）": 1}
    # 入金 10000 − 完了した出金 1000。却下された出金と手数料は引かない
    assert _usdt(db) == Decimal("9000")


# --- 既存の 1 件を外す -------------------------------------------------------

def test_exclude_rejected_reconciles_and_excludes(legacy_db, tmp_path):
    src = _csv(tmp_path, _DEPOSIT, _REJECTED, _APPROVED, name="original.csv")
    before = _usdt(legacy_db)
    assert before == Decimal("9000") - REJECTED_EFFECT

    res = _run(legacy_db, "exclude-rejected", "--file", str(src),
               "--exchange", "nexo_auto", "-y")

    assert res.exit_code == 0, res.output
    assert "一致" in res.output
    assert "USDT: +6700.18963800" in res.output
    assert _usdt(legacy_db) - before == REJECTED_EFFECT
    assert _usdt(legacy_db) == Decimal("9000")

    led = Ledger(legacy_db)
    try:
        assert led.get(REJ_ID) is None
        assert led.get(OK_ID) is not None          # 完了した出金は残る
        [rec] = led.excluded_transactions()
    finally:
        led.close()
    ev = rec["evidence"]
    assert rec["id"] == REJ_ID
    assert "rejected" in rec["reason"]
    assert ev["file"] == "original.csv"
    assert ev["file_sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
    assert ev["key"] == "NXTREJ1"
    assert ev["status"] == "rejected"
    assert ev["row"] == _row_dict(_REJECTED)
    assert rec["tx"].sent_amount == Decimal("6700.09025500")
    assert rec["tx"].fee_amount == Decimal("0.09938300")


def test_exclude_rejected_asks_before_changing(legacy_db, tmp_path):
    src = _csv(tmp_path, _REJECTED)
    before = _usdt(legacy_db)
    res = _run(legacy_db, "exclude-rejected", "--file", str(src),
               "--exchange", "nexo_auto", input="n\n")
    assert res.exit_code == 0
    assert "キャンセル" in res.output
    assert _usdt(legacy_db) == before


def test_exclude_rejected_refuses_when_record_differs(tmp_path):
    """台帳の記録が原本の行と食い違うときは外さない。"""
    db = tmp_path / "ledger.db"
    raw = _row_dict(_REJECTED)
    raw["Input Amount"] = "-6000.00000000"
    led = Ledger(db)
    try:
        led.upsert(_legacy_rejected_tx(raw))
    finally:
        led.close()
    res = _run(db, "exclude-rejected", "--file", str(_csv(tmp_path, _REJECTED)),
               "--exchange", "nexo_auto", "-y")
    assert res.exit_code == 0
    assert "NXTREJ1 は台帳の記録と原本の行が違います（相違あり: Input Amount）" in res.output
    led = Ledger(db)
    try:
        assert led.get(REJ_ID) is not None
        assert led.excluded_ids() == set()
    finally:
        led.close()


def test_exclude_rejected_id_filter(legacy_db, tmp_path):
    """--id で対象を絞れる（台帳の ID でも取引所の ID でも）。"""
    other = _REJECTED.replace("NXTREJ1", "NXTREJ2")
    led = Ledger(legacy_db)
    try:
        led.upsert(_legacy_rejected_tx(_row_dict(other)).model_copy(
            update={"id": CanonicalTx.make_id(SID, "NXTREJ2")}))
    finally:
        led.close()
    src = _csv(tmp_path, _REJECTED, other, name="o.csv")

    res = _run(legacy_db, "exclude-rejected", "--file", str(src),
               "--exchange", "nexo_auto", "--id", "NXTREJ1", "-y")
    assert res.exit_code == 0, res.output
    led = Ledger(legacy_db)
    try:
        assert led.excluded_ids() == {REJ_ID}
        assert led.get(CanonicalTx.make_id(SID, "NXTREJ2")) is not None
    finally:
        led.close()

    res = _run(legacy_db, "exclude-rejected", "--file", str(src),
               "--exchange", "nexo_auto", "--id", "NXTNONE", "-y")
    assert "見つかりません: NXTNONE" in res.output


def test_exclude_rejected_twice_is_noop(legacy_db, tmp_path):
    src = _csv(tmp_path, _REJECTED)
    _run(legacy_db, "exclude-rejected", "--file", str(src), "--exchange", "nexo_auto", "-y")
    after = _usdt(legacy_db)
    res = _run(legacy_db, "exclude-rejected", "--file", str(src),
               "--exchange", "nexo_auto", "-y")
    assert res.exit_code == 0
    assert "外し済み" in res.output
    assert "集計から外す取引はありません" in res.output
    assert _usdt(legacy_db) == after


def test_excluded_list_and_restore(legacy_db, tmp_path):
    _run(legacy_db, "exclude-rejected", "--file", str(_csv(tmp_path, _REJECTED)),
         "--exchange", "nexo_auto", "-y")
    res = _run(legacy_db, "excluded")
    assert res.exit_code == 0
    assert REJ_ID in res.output
    assert "NXTREJ1" in res.output
    assert "nexo_transactions.csv" in res.output

    excluded = _usdt(legacy_db)
    res = _run(legacy_db, "excluded", "--restore", REJ_ID, "-y")
    assert res.exit_code == 0, res.output
    assert _usdt(legacy_db) == excluded - REJECTED_EFFECT
    assert "集計から外した取引はありません" in _run(legacy_db, "excluded").output


# --- 再取り込み・再同期で戻らない -------------------------------------------

def test_reimport_after_exclusion_does_not_resurrect(legacy_db, tmp_path):
    src = _csv(tmp_path, _DEPOSIT, _REJECTED, _APPROVED)
    _run(legacy_db, "exclude-rejected", "--file", str(src), "--exchange", "nexo_auto", "-y")
    after = _usdt(legacy_db)

    # 画面のアップロード・取り込みフォルダと同じ経路
    res = import_file(legacy_db, "nexo_auto", SID, src)
    assert res.imported == 0
    assert res.skip_reasons == {"Nexo が却下した取引（Withdrawal）": 1}
    # CLI の import
    assert _run(legacy_db, "import", "--file", str(src), "--exchange", "nexo_auto",
                "--source-id", SID).exit_code == 0
    # 修正前のパーサーが作るのと同じ取引を書こうとしても台帳に入らない
    led = Ledger(legacy_db)
    try:
        assert led.upsert(_legacy_rejected_tx()) is False
        assert led.get(REJ_ID) is None
    finally:
        led.close()

    assert _usdt(legacy_db) == after == Decimal("9000")


def test_importer_reports_excluded_rows(tmp_path):
    """外した取引をアダプタが出してきた場合も、取り込み結果に理由を出して戻さない。"""
    from crypto_summary.sources import csv_import

    db = tmp_path / "ledger.db"
    led = Ledger(db)
    try:
        led.upsert(_legacy_rejected_tx())
        led.exclude_transaction(REJ_ID, reason="却下", evidence={})
    finally:
        led.close()

    class _OldParser(csv_import.EXCHANGE_SOURCES["nexo_auto"]):
        def load(self, path):
            return [_legacy_rejected_tx()]

    csv_import.EXCHANGE_SOURCES["_old_nexo"] = _OldParser
    try:
        res = import_file(db, "_old_nexo", SID, _csv(tmp_path, _REJECTED))
    finally:
        del csv_import.EXCHANGE_SOURCES["_old_nexo"]
    assert res.imported == 0
    assert res.skip_reasons == {"集計から外した取引（crypto-summary excluded で確認）": 1}
    assert _usdt(db) == 0


# --- 画面: 残高・資産推移・申告用 CSV --------------------------------------

@pytest.fixture
def web(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from crypto_summary.web import app as web_app

    monkeypatch.setattr(web_app, "fetch_prices", lambda assets, currency, warn=None: {
        a.upper(): Decimal(1) for a in assets if a.upper() == "USDT"})
    monkeypatch.setattr(web_app, "fetch_price_history",
                        lambda assets, currency, start, end, warn=None: {})
    db = tmp_path / "web.db"
    return db, TestClient(web_app.create_app(str(db)))


def _web_usdt(client) -> dict:
    s = client.get("/api/summary?currency=USD").json()
    b = client.get("/api/balances?scope=total").json()
    h = client.get("/api/portfolio-history?range=90d&scope=asset:USDT&metric=balance").json()
    hist = {p["t"]: Decimal(p["balance"]) for p in h["points"]}
    return {
        "summary": Decimal(next(a["balance"] for a in s["assets"] if a["asset"] == "USDT")),
        "balances": Decimal(next(a["balance"] for a in b["assets"] if a["asset"] == "USDT")),
        "history_rejected_day": hist[_D_REJECTED.isoformat()],
        "history_today": hist[date.today().isoformat()],
        "exports": {
            fmt: client.get(f"/api/export?format={fmt}").text
            for fmt in ("summ", "koinly", "cryptact")
        },
    }


def test_web_upload_does_not_count_rejected_withdrawal(web, tmp_path):
    db, client = web
    content = (_HEADER + "\n" + "\n".join([_DEPOSIT, _REJECTED, _APPROVED]) + "\n").encode()
    r = client.post("/api/import/csv", json={
        "exchange": "nexo_auto", "filename": "nexo_transactions.csv", "account": SID,
        "content_b64": base64.b64encode(content).decode("ascii"),
    })
    assert r.status_code == 200
    assert r.json()["skip_reasons"] == {"Nexo が却下した取引（Withdrawal）": 1}

    v = _web_usdt(client)
    assert v["summary"] == v["balances"] == v["history_today"] == Decimal("9000")
    # 却下された日は入金 10000 のまま（出金も手数料も引かれていない）
    assert v["history_rejected_day"] == Decimal("10000")
    for fmt, body in v["exports"].items():
        assert "NXTREJ1" not in body and REJ_ID not in body, fmt
        assert "6700.09025" not in body and "0.099383" not in body, fmt
    # 完了した出金は申告用 CSV に出る（cryptact は入出金を出力しない形式）
    assert OK_ID in v["exports"]["summ"] or "NXTOK1" in v["exports"]["summ"]


def test_web_totals_after_excluding_legacy_row(web, tmp_path):
    db, client = web
    import_file(db, "nexo_auto", SID, _csv(tmp_path, _DEPOSIT, _APPROVED))
    led = Ledger(db)
    try:
        led.upsert(_legacy_rejected_tx())
    finally:
        led.close()
    before = _web_usdt(client)
    assert before["summary"] == Decimal("9000") - REJECTED_EFFECT
    assert "6700.09025" in before["exports"]["summ"]

    _run(db, "exclude-rejected", "--file", str(_csv(tmp_path, _REJECTED)),
         "--exchange", "nexo_auto", "-y")
    import_file(db, "nexo_auto", SID, _csv(tmp_path, _DEPOSIT, _REJECTED, _APPROVED))

    after = _web_usdt(client)
    for key in ("summary", "balances", "history_rejected_day", "history_today"):
        assert after[key] - before[key] == REJECTED_EFFECT, key
    for fmt, body in after["exports"].items():
        assert "6700.09025" not in body, fmt
