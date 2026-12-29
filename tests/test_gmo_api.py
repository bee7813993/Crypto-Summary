"""GMOコイン API 同期のテスト（HTTP は偽サーバー）。

重点検証:
- 売買が取引レポート CSV と同じ ID・同じ金額になること
- API と CSV をどちらの順で入れても、同じ取引が二重にならないこと
- 1 日以上空いたときに売買の取得漏れとして警告が残り、CSV を取り込むと消えること
- 空いた期間の入出金と手数料返金は、API でさかのぼって取れること
"""
from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from crypto_summary.core import api_sync
from crypto_summary.core.importer import import_file
from crypto_summary.core.ledger import Ledger
from crypto_summary.core.models import TxType
from crypto_summary.core.secrets import SecretStore, generate_master_key
from crypto_summary.sources.api import gmo
from crypto_summary.sources.jp.gmo import GmoCsvSource

NOW = datetime(2026, 12, 11, 3, 0, tzinfo=timezone.utc)   # 日本時間 12:00
KEY, SECRET = "test-key", "test-secret"

_HEADER = (
    "日時,精算区分,日本円受渡金額,注文ID,約定ID,建玉ID,銘柄名,注文タイプ,取引区分,"
    "売買区分,執行条件,約定数量,約定レート,約定金額,注文手数料,レバレッジ手数料,"
    "入出金区分,入出金金額,授受区分,数量,送付手数料,送付先/送付元,トランザクションID"
)


def ts(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def fill(eid, order, side, size, price, fee, at, symbol="SOL") -> dict:
    return {"executionId": eid, "orderId": order, "symbol": symbol, "side": side,
            "settleType": "OPEN", "size": size, "price": price, "lossGain": "0",
            "fee": fee, "timestamp": at + "Z"}


class FakeGmo:
    """仕様書どおりの制約（署名・直近 1 日・30 分幅）を持つ偽サーバー。"""

    def __init__(self) -> None:
        self.now = NOW
        self.executions: list[dict] = []
        self.transfers: dict[str, list[dict]] = {
            "fiatDeposit": [], "fiatWithdrawal": [], "deposit": [], "withdrawal": []}
        self.refunds: list[dict] = []
        self.assets = {"JPY": "1000", "SOL": "5", "BTC": "0", "ETH": "0"}
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, list[str]] = {}   # path → 返すエラーコード（先頭から消費）

    def paths(self, needle: str) -> list[dict]:
        return [p for path, p in self.calls if needle in path]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        self.calls.append((path, params))
        for needle, codes in self.fail.items():
            if needle in path and codes:
                code = codes.pop(0)
                return httpx.Response(200, json={"status": 1, "messages": [
                    {"message_code": code, "message_string": "boom"}]})
        if path.startswith("/private"):
            t = request.headers["API-TIMESTAMP"]
            text = t + "GET" + path.removeprefix("/private")
            sign = hmac.new(SECRET.encode(), text.encode(), hashlib.sha256).hexdigest()
            if (request.headers["API-KEY"], request.headers["API-SIGN"]) != (KEY, sign):
                return httpx.Response(200, json={"status": 1, "messages": [
                    {"message_code": "ERR-5010", "message_string": "API-SIGN invalid."}]})
        return httpx.Response(200, json={"status": 0, "data": self.data(path, params)})

    def data(self, path: str, params: dict):
        if path == "/public/v1/symbols":
            return [{"symbol": s} for s in ("BTC", "ETH", "SOL", "BTC_JPY", "SOL_JPY")]
        if path == "/private/v1/latestExecutions":
            assert "_" not in params["symbol"]
            rows = [e for e in self.executions if e["symbol"] == params["symbol"]
                    and self.now - timedelta(days=1) <= gmo._parse_ts(e["timestamp"]) <= self.now]
            n, page = int(params["count"]), int(params["page"])
            rows = rows[(page - 1) * n: page * n]
            return {"pagination": {"currentPage": page, "count": n}, "list": rows} if rows else {}
        if path == "/private/v1/executions":
            return {"list": [e for e in self.executions
                             if str(e["orderId"]) == params["orderId"]]}
        if path == "/private/v1/account/assets":
            return [{"symbol": s, "amount": a} for s, a in self.assets.items()]
        if path == "/private/v1/account/exchangeFee/history":
            first, last = (datetime.strptime(params[k], "%Y%m%d") for k in ("fromDate", "toDate"))
            assert timedelta(0) <= last - first <= timedelta(days=7)
            assert params["toDate"] <= f"{self.now + timedelta(hours=3):%Y%m%d}"  # 未来の営業日は不可
            return {"list": [r for r in self.refunds
                             if params["fromDate"] <= r["deliveryDate"] <= params["toDate"]]}
        kind = path.split("/")[4]
        start, end = (gmo._parse_ts(params[k]) for k in ("fromTimestamp", "toTimestamp"))
        assert end - start <= timedelta(minutes=30)
        return [r for r in self.transfers[kind]
                if r["symbol"] == params.get("symbol", "JPY")
                and start <= gmo._parse_ts(r["timestamp"]) <= end]


@pytest.fixture
def server(monkeypatch) -> FakeGmo:
    fake = FakeGmo()
    real = gmo.GmoApiClient

    def client(key, secret):
        return real(key, secret, transport=httpx.MockTransport(fake), sleep=lambda _s: None)

    monkeypatch.setattr(gmo, "GmoApiClient", client)
    return fake


@pytest.fixture
def db(tmp_path: Path) -> str:
    return str(tmp_path / "ledger.db")


def sync(db: str, server: FakeGmo, now: datetime = NOW) -> dict:
    server.now = now
    return api_sync.sync_gmo(db, "gmo", KEY, SECRET, now=now)


def rows(db: str) -> list:
    ledger = Ledger(db)
    try:
        return ledger.all(source="gmo", limit=None)
    finally:
        ledger.close()


def status(db: str) -> dict:
    ledger = Ledger(db)
    try:
        return api_sync.sync_status(ledger, "gmo")
    finally:
        ledger.close()


def gap_messages(db: str) -> list[str]:
    return [g["message"] for g in status(db)["gaps"]]


def write_csv(tmp_path: Path, *lines: str) -> Path:
    p = tmp_path / "2026_trading_report.csv"
    p.write_text(_HEADER + "\n" + "\n".join(lines) + "\n", encoding="utf-8-sig")
    return p


def import_csv(db: str, tmp_path: Path, *lines: str):
    return import_file(db, "gmo", "gmo", write_csv(tmp_path, *lines))


def set_import_time(db: str, at: datetime) -> None:
    ledger = Ledger(db)
    ledger._conn.execute("UPDATE import_batches SET imported_at=?",
                         (at.replace(tzinfo=None).isoformat(),))
    ledger._conn.commit()
    ledger.close()


# 同じ出来事を API と CSV の両方の形で書いたもの
FILLS = [
    fill(1, 9001, "SELL", "12.34", "10007", "-37", "2026-12-10T07:23:04.100"),
    fill(2, 9001, "SELL", "1.7", "10007", "-4", "2026-12-10T07:23:59.900"),
    fill(3, 9002, "BUY", "23.46", "20005", "-141", "2026-12-10T08:13:00.000"),
    fill(4, 9003, "BUY", "2", "10000", "10", "2026-12-10T09:00:30.000"),
]
CSV_TRADES = [
    "2026/12/10 16:23,取引所現物取引,123523,9001,,,SOL,,,売,指値,12.34,10007,123486,-37,,,,,,,,",
    "2026/12/10 16:23,取引所現物取引,17015,9001,,,SOL,,,売,指値,1.7,10007,17011,-4,,,,,,,,",
    "2026/12/10 17:13,取引所現物取引,-469177,9002,,,SOL,,,買,指値,23.46,20005,469318,-141,,,,,,,,",
    "2026/12/10 18:00,取引所現物取引,-20010,9003,,,SOL,,,買,成行,2,10000,20000,10,,,,,,,,",
]


# ---- 変換 ----

def test_trades_match_csv(tmp_path: Path):
    """API の約定から、CSV と同じ ID・日時・数量・受渡金額の取引ができる。"""
    api = {t.id: t for t in gmo.executions_to_txs(FILLS, "gmo")}
    csv = {t.id: t for t in GmoCsvSource("gmo").load(write_csv(tmp_path, *CSV_TRADES))}
    assert len(api) == 3 and api.keys() == csv.keys()
    for tx_id, a in api.items():
        c = csv[tx_id]
        for f in ("timestamp", "type", "received_asset", "received_amount",
                  "sent_asset", "sent_amount"):
            assert getattr(a, f) == getattr(c, f), f


def test_leverage_is_ignored():
    assert gmo.executions_to_txs(
        [fill(1, 1, "BUY", "0.1", "100", "0", "2026-12-10T00:00:00.000", "BTC_JPY")], "gmo") == []


# ---- クライアント ----

def client(fake: FakeGmo, waits: list[float]) -> gmo.GmoApiClient:
    return gmo.GmoApiClient(KEY, SECRET, transport=httpx.MockTransport(fake), sleep=waits.append)


def test_rate_limit_is_retried():
    fake, waits = FakeGmo(), []
    fake.fail["assets"] = ["ERR-5003", "ERR-5003"]
    assert client(fake, waits).private("/v1/account/assets")
    assert len(fake.paths("assets")) == 3
    assert [w for w in waits if w >= 1] == [1.0, 3.0]


def test_auth_error_is_not_retried_and_hides_the_key():
    fake = FakeGmo()
    fake.fail["assets"] = ["ERR-5012"]
    with pytest.raises(gmo.GmoApiError) as e:
        client(fake, []).private("/v1/account/assets")
    assert len(fake.paths("assets")) == 1
    assert "ERR-5012" in str(e.value) and "許可" in str(e.value)
    assert KEY not in str(e.value) and SECRET not in str(e.value)


def test_non_json_response_is_an_api_error():
    c = gmo.GmoApiClient(KEY, SECRET, sleep=lambda _s: None, transport=httpx.MockTransport(
        lambda _r: httpx.Response(404, text="<html>")))
    with pytest.raises(gmo.GmoApiError, match="HTTP 404"):
        c.private("/v1/x")


def test_latest_executions_pages(server: FakeGmo, db: str):
    server.executions = [
        fill(i, i, "BUY", "1", "100", "0", "2026-12-11T01:00:00.000") for i in range(1, 251)]
    r = sync(db, server)
    assert r["imported"] == 250
    assert [p["page"] for p in server.paths("latestExecutions") if p["symbol"] == "SOL"] == [
        "1", "2", "3"]


# ---- 同期 ----

def test_sync_imports_everything_once(server: FakeGmo, db: str):
    server.executions = FILLS
    server.transfers["fiatDeposit"] = [
        {"amount": "250000", "fee": "0", "status": "EXECUTED", "symbol": "JPY",
         "timestamp": "2026-12-10T06:30:00.000Z"}]
    server.transfers["withdrawal"] = [
        {"address": "x", "amount": "7.5", "fee": "0.01", "status": "EXECUTED", "symbol": "SOL",
         "timestamp": "2026-12-10T10:00:00.000Z", "txHash": "AbC"}]
    server.refunds = [
        {"symbol": "SOL", "feeType": "SPOT_FEE_REFUND", "deliveryDate": "20261210",
         "deliveryDatetime": "2026-12-10T21:13:21.229Z", "deliveryAmount": "2"},
        {"symbol": "SOL_JPY", "feeType": "LEVERAGE_FEE", "deliveryDate": "20261210",
         "deliveryDatetime": "2026-12-10T21:13:21.229Z", "deliveryAmount": "-120"}]
    r = sync(db, server)
    assert (r["fetched"], r["imported"]) == (6, 6)
    got = {t.type: t for t in rows(db) if t.type != TxType.TRADE}
    assert got[TxType.DEPOSIT].received_amount == Decimal("250000")
    w = got[TxType.WITHDRAW]
    assert (w.sent_amount, w.fee_asset, w.fee_amount, w.tx_hash) == (
        Decimal("7.5"), "SOL", Decimal("0.01"), "AbC")
    assert (got[TxType.REWARD].received_asset, got[TxType.REWARD].label) == ("JPY", "手数料返金(SOL)")

    # 初回は、API で遡れない期間があることだけ伝える（記録には残さない）
    assert any("取引レポート CSV" in x for x in r["warnings"])
    assert status(db)["warnings"] == []

    again = sync(db, server, NOW + timedelta(hours=6))
    assert again["imported"] == 0 and len(rows(db)) == 6 and again["warnings"] == []


def test_transfer_symbols_are_limited(server: FakeGmo, db: str):
    """残高のある銘柄と、この口座で動いたことのある銘柄だけを調べる。"""
    server.executions = [
        fill(1, 1, "SELL", "1", "100", "0", "2026-12-11T01:00:00.000", "ETH")]
    sync(db, server)
    assert {p["symbol"] for p in server.paths("/deposit/history")} == {"SOL", "ETH"}


def test_next_sync_only_fetches_new_transfers(server: FakeGmo, db: str):
    sync(db, server)
    first = len(server.paths("fiatDeposit"))
    server.calls.clear()
    sync(db, server, NOW + timedelta(hours=2))
    assert first == 48 and len(server.paths("fiatDeposit")) == 6   # 2 時間 + 重なり 1 時間


def test_order_across_the_one_day_edge_is_completed(server: FakeGmo, db: str):
    """1 日の境目で約定の一部しか返らない注文は、注文ごとに引き直して揃える。"""
    server.executions = [
        fill(1, 7, "BUY", "1", "100", "0", "2026-12-10T02:59:59.000"),   # 境目の 1 秒前
        fill(2, 7, "BUY", "2", "100", "0", "2026-12-10T03:00:30.000")]
    sync(db, server)
    assert sorted(t.received_amount for t in rows(db)) == [1, 2]


def test_partial_fill_never_shrinks_a_stored_trade(server: FakeGmo, db: str):
    server.executions = FILLS[:2]
    sync(db, server)
    # 注文ごとの取得に失敗し、境目より後の約定だけが見えている
    server.fail["v1/executions"] = ["ERR-430"]
    later = ts("2026-12-11T07:23:30")
    r = sync(db, server, later)
    assert any("注文 9001" in w for w in r["warnings"])
    assert [t.sent_amount for t in rows(db)] == [Decimal("14.04")]


def test_growing_order_is_updated(server: FakeGmo, db: str):
    server.executions = FILLS[:1]
    sync(db, server)
    server.executions = FILLS[:2]
    r = sync(db, server, NOW + timedelta(hours=1))
    assert r["imported"] == 0
    assert [t.sent_amount for t in rows(db)] == [Decimal("14.04")]


def test_trades_survive_a_transfer_failure(server: FakeGmo, db: str):
    server.executions = FILLS
    server.transfers["fiatDeposit"] = [
        {"amount": "5", "status": "EXECUTED", "symbol": "JPY",
         "timestamp": "2026-12-10T03:10:00.000Z"}]
    server.fail["fiatDeposit"] = ["ERR-5012"]
    r = sync(db, server)
    assert r["imported"] == 3
    assert any("入出金の履歴を取得できませんでした" in w for w in r["warnings"])
    assert status(db)["last_sync_at"]
    # 次の同期で、取れなかった区間から取り直す
    sync(db, server, NOW + timedelta(minutes=5))
    assert [t.received_amount for t in rows(db) if t.type == TxType.DEPOSIT] == [5]


def test_trade_failure_is_recorded_and_raised(server: FakeGmo, db: str):
    server.fail["latestExecutions"] = ["ERR-5012"]
    with pytest.raises(gmo.GmoApiError):
        sync(db, server)
    assert "ERR-5012" in status(db)["last_error"] and status(db)["last_sync_at"] is None
    sync(db, server)
    assert status(db)["last_error"] is None


def test_concurrent_sync_is_refused(server: FakeGmo, db: str, monkeypatch):
    monkeypatch.setattr(api_sync, "_running", {(str(Path(db).resolve()), "gmo")})
    with pytest.raises(api_sync.ApiSyncBusy):
        sync(db, server)


# ---- CSV との突き合わせ ----

API_TRANSFERS = {
    "fiatDeposit": [{"amount": "250000", "fee": "0", "status": "EXECUTED", "symbol": "JPY",
                     "timestamp": "2026-12-10T06:30:12.000Z"}],
    "fiatWithdrawal": [{"amount": "1234567", "fee": "0", "status": "EXECUTED", "symbol": "JPY",
                        "timestamp": "2026-12-10T11:40:00.000Z"}],
    "deposit": [{"address": "x", "amount": "12.34567891", "status": "EXECUTED", "symbol": "SOL",
                 "timestamp": "2026-12-10T05:58:00.000Z", "txHash": "abc"}],
    "withdrawal": [{"address": "x", "amount": "0.5", "status": "EXECUTED", "symbol": "SOL",
                    "timestamp": "2026-12-10T10:00:00.000Z", "txHash": ""}],
}
REFUND = {"symbol": "SOL", "feeType": "SPOT_FEE_REFUND", "deliveryDate": "20261210",
          "deliveryDatetime": "2026-12-10T21:13:21.229Z", "deliveryAmount": "2"}
CSV_OTHERS = [
    "2026/12/10 15:30,日本円入出金,250000,,,,JPY,,,,,,,,,,即時入金,250000,,,,,",
    # 出金は受付の時刻で載り、API の完了時刻より早い
    "2026/12/10 18:09,日本円入出金,-1234567,,,,JPY,,,,,,,,,,出金,1234567,,,,,",
    "2026/12/10 14:55,暗号資産預入・送付,,,,,SOL,,,,,,,,,,,,預入,12.34567891,0,外部ウォレット,ABC",
    "2026/12/10 19:01,暗号資産預入・送付,,,,,SOL,,,,,,,,,,,,送付,0.5,,ステーキング,",
    "2026/12/11 06:13,取引所現物 取引手数料返金,2,,,,SOL,,,,,,,,,,,,,,,,",
]


@pytest.fixture
def full(server: FakeGmo) -> FakeGmo:
    server.executions = FILLS
    server.transfers = API_TRANSFERS
    server.refunds = [REFUND]
    return server


def test_csv_first_then_api(full: FakeGmo, db: str, tmp_path: Path):
    import_csv(db, tmp_path, *CSV_TRADES, *CSV_OTHERS)
    before = rows(db)
    r = sync(db, full)
    assert r["fetched"] == 8 and r["imported"] == 0
    assert rows(db) == before     # CSV の行（送付先などの情報）がそのまま残る


def test_api_first_then_csv(full: FakeGmo, db: str, tmp_path: Path):
    sync(db, full)
    assert len(rows(db)) == 8
    r = import_csv(db, tmp_path, *CSV_TRADES, *CSV_OTHERS)
    assert r.replaced == 5        # 売買 3 件は同じ ID なので上書き
    got = rows(db)
    assert len(got) == 8 and not any("api" in t.raw for t in got)
    # その後は、同期しても取り込み直しても変わらない
    assert sync(db, full, NOW + timedelta(hours=1))["imported"] == 0
    assert import_csv(db, tmp_path, *CSV_TRADES, *CSV_OTHERS).replaced == 0
    assert rows(db) == got


def test_fills_after_the_csv_are_added(full: FakeGmo, db: str, tmp_path: Path):
    """CSV を落とした後に同じ注文が約定した分は、API から足される。"""
    import_csv(db, tmp_path, *CSV_TRADES)
    full.transfers = {k: [] for k in API_TRANSFERS}
    full.refunds = []
    full.executions = [*FILLS, fill(5, 9002, "BUY", "3", "20005", "-1", "2026-12-10T12:00:00.000")]
    assert sync(db, full)["imported"] == 1
    assert sum(t.received_amount for t in rows(db) if t.received_asset == "SOL") == Decimal("28.46")


def test_same_order_split_at_another_minute(server: FakeGmo, db: str, tmp_path: Path):
    """分の区切り方が CSV と違っていても、注文 ID で照合して二重にしない。"""
    moved = [x.replace("2026/12/10 16:23", "2026/12/10 16:24") for x in CSV_TRADES[:2]]
    server.executions = FILLS[:2]
    import_csv(db, tmp_path, *moved)
    assert sync(db, server)["imported"] == 0

    other = db + "2"
    sync(other, server)
    import_file(other, "gmo", "gmo", write_csv(tmp_path, *moved))
    assert [t.sent_amount for t in rows(other)] == [Decimal("14.04")]


def test_equal_deposits_are_matched_one_to_one(server: FakeGmo, db: str, tmp_path: Path):
    """同額の入金が 2 回あり、CSV には 1 回目だけが載っている。"""
    import_csv(db, tmp_path, CSV_OTHERS[0])
    server.transfers["fiatDeposit"] = [
        *API_TRANSFERS["fiatDeposit"],
        {**API_TRANSFERS["fiatDeposit"][0], "timestamp": "2026-12-10T06:45:00.000Z"}]
    assert sync(db, server)["imported"] == 1
    # 2 回目は、1 回目だけの CSV を取り込み直しても消えない
    import_csv(db, tmp_path, CSV_OTHERS[0])
    assert len(rows(db)) == 2


def test_different_tx_ids_are_different_transfers(server: FakeGmo, db: str, tmp_path: Path):
    import_csv(db, tmp_path, CSV_OTHERS[2])
    server.transfers["deposit"] = [{**API_TRANSFERS["deposit"][0], "txHash": "other"}]
    assert sync(db, server)["imported"] == 1


def exclude(db: str, tx) -> None:
    ledger = Ledger(db)
    ledger.exclude_transaction(tx.id, "テスト", {})
    ledger.close()


def test_api_row_excluded_then_csv(full: FakeGmo, db: str, tmp_path: Path):
    """API から入れて集計から外した取引が、CSV の取り込みで戻らない。"""
    sync(db, full)
    exclude(db, next(t for t in rows(db)
                     if t.type == TxType.DEPOSIT and t.received_asset == "JPY"))
    r = import_csv(db, tmp_path, *CSV_TRADES, *CSV_OTHERS)
    assert r.skipped == 1 and len(rows(db)) == 7


def test_csv_row_excluded_then_api(full: FakeGmo, db: str, tmp_path: Path):
    """CSV から入れて集計から外した取引が、API の同期で戻らない。"""
    import_csv(db, tmp_path, *CSV_TRADES, *CSV_OTHERS)
    exclude(db, next(t for t in rows(db)
                     if t.type == TxType.WITHDRAW and t.sent_asset == "SOL"))
    exclude(db, next(t for t in rows(db) if t.type == TxType.TRADE))
    assert sync(db, full)["imported"] == 0 and len(rows(db)) == 6


# ---- 取得漏れの期間 ----

def test_gap_is_reported_until_a_csv_is_imported(server: FakeGmo, db: str, tmp_path: Path):
    sync(db, server)
    later = NOW + timedelta(days=3)
    r = sync(db, server, later)
    assert any("2026-12-11 12:00〜2026-12-13 12:00" in w for w in r["warnings"])
    # 次に普通に同期できても、埋まるまでは残る
    sync(db, server, later + timedelta(hours=6))
    assert len(gap_messages(db)) == 1

    import_csv(db, tmp_path, CSV_OTHERS[0])
    set_import_time(db, NOW + timedelta(days=1))      # 期間の途中までの CSV では埋まらない
    assert len(gap_messages(db)) == 1
    set_import_time(db, later)
    assert gap_messages(db) == []


def test_dismissed_gap_stays_away_but_a_new_one_is_reported(server: FakeGmo, db: str):
    sync(db, server)
    later = NOW + timedelta(days=3)
    sync(db, server, later)
    end = datetime.fromisoformat(status(db)["gaps"][0]["to"])
    assert api_sync.dismiss_gaps(db, "gmo", end - timedelta(seconds=1)) == 0
    assert api_sync.dismiss_gaps(db, "gmo", end) == 1
    assert gap_messages(db) == []
    # 続けて同期しても戻らない（入出金の続きを取っている途中でも）
    for hours in (1, 2, 8):
        r = sync(db, server, later + timedelta(hours=hours))
        assert not any("売買は API で取得できていません" in w for w in r["warnings"])
    # 次に空いた期間は、確認済みの期間を含めずに知らせる
    sync(db, server, later + timedelta(days=4))
    assert len(gap_messages(db)) == 1 and "2026-12-14 20:00〜2026-12-17 12:00" in gap_messages(db)[0]


def test_gap_dismissed_during_a_sync_does_not_come_back(server: FakeGmo, db: str):
    sync(db, server)
    later = NOW + timedelta(days=3)
    sync(db, server, later)
    real = server.data

    def dismiss_midway(path: str, params: dict):
        if "latestExecutions" in path:
            api_sync.dismiss_gaps(db, "gmo", later)
        return real(path, params)

    server.data = dismiss_midway
    sync(db, server, later + timedelta(hours=1))
    assert gap_messages(db) == []


def test_first_sync_long_after_the_csv(server: FakeGmo, db: str, tmp_path: Path):
    """初めての同期でも、最後の CSV から 1 日以上空いていれば取得漏れとして残す。"""
    import_csv(db, tmp_path, CSV_OTHERS[0])
    set_import_time(db, NOW - timedelta(days=4))
    sync(db, server)
    assert "2026-12-07 12:00〜2026-12-10 12:00" in gap_messages(db)[0]


def test_recent_csv_leaves_no_gap(server: FakeGmo, db: str, tmp_path: Path):
    import_csv(db, tmp_path, CSV_OTHERS[0])
    set_import_time(db, NOW - timedelta(hours=20))
    assert sync(db, server)["warnings"] == []


# ---- 空いた期間の入出金・返金 ----

def _jpy(amount: str, at: datetime) -> dict:
    return {"amount": amount, "fee": "0", "status": "EXECUTED", "symbol": "JPY",
            "timestamp": f"{at:%Y-%m-%dT%H:%M:%S.000Z}"}


def _deposits(db: str) -> list[int]:
    return sorted(int(t.received_amount) for t in rows(db) if t.type == TxType.DEPOSIT)


def _transfer_span(server: FakeGmo) -> tuple[datetime, datetime]:
    calls = server.paths("fiatDeposit")
    return gmo._parse_ts(calls[0]["fromTimestamp"]), gmo._parse_ts(calls[-1]["toTimestamp"])


def test_transfers_in_an_outage_are_fetched_later(server: FakeGmo, db: str):
    """5 日止まっていても、その間の入出金は何回かの同期に分けてさかのぼって取る。"""
    sync(db, server)
    server.transfers["fiatDeposit"] = [
        _jpy(str(n), NOW + timedelta(days=n, hours=-3)) for n in (1, 2, 3, 4, 5)]
    back = NOW + timedelta(days=5)

    server.calls.clear()
    r = sync(db, server, back)
    assert _transfer_span(server) == (NOW - timedelta(hours=1), NOW + timedelta(hours=47))
    assert _deposits(db) == [1, 2]
    assert any("続きから取得します" in w for w in r["warnings"])
    assert _ok(db) == 0                                # 30 分後の自動同期で続きを取る

    sync(db, server, back + timedelta(minutes=30))
    assert _deposits(db) == [1, 2, 3, 4]
    r = sync(db, server, back + timedelta(minutes=60))
    assert _deposits(db) == [1, 2, 3, 4, 5] and _ok(db) == 1
    # 入出金が揃っても、売買の取得漏れの警告だけは残る
    assert len(r["warnings"]) == 1 and "の売買は API で取得できていません" in r["warnings"][0]


def test_first_sync_goes_back_to_the_last_csv(server: FakeGmo, db: str, tmp_path: Path):
    import_csv(db, tmp_path, CSV_OTHERS[0])
    set_import_time(db, NOW - timedelta(days=3))
    before = _deposits(db)
    server.transfers["fiatDeposit"] = [_jpy("77", NOW - timedelta(days=2, hours=12))]
    sync(db, server)
    assert _transfer_span(server)[0] == NOW - timedelta(days=4)   # 取り込みの 1 日前から
    assert _deposits(db) == sorted([*before, 77])


def test_a_later_csv_skips_the_catch_up(server: FakeGmo, db: str, tmp_path: Path):
    """止まっている間に CSV を入れたら、そこまでは API で取り直さない。"""
    sync(db, server)
    later = NOW + timedelta(days=60)
    import_csv(db, tmp_path, CSV_OTHERS[0])
    set_import_time(db, later - timedelta(hours=2))
    server.calls.clear()
    assert sync(db, server, later)["warnings"] == []
    assert _transfer_span(server) == (later - timedelta(hours=26), later)


def test_progress_is_kept_when_a_catch_up_fails(server: FakeGmo, db: str):
    sync(db, server)
    server.calls.clear()
    real, seen = server.data, []

    def flaky(path: str, params: dict):
        if "fiatDeposit" in path:
            seen.append(path)
            if len(seen) == 60:                        # 2 日目の途中
                server.fail["fiatWithdrawal"] = ["ERR-5012"]
        return real(path, params)

    server.data = flaky
    back = NOW + timedelta(days=5)
    assert any("取得できませんでした" in w for w in sync(db, server, back)["warnings"])
    server.calls.clear()
    sync(db, server, back + timedelta(minutes=30))
    assert _transfer_span(server)[0] == NOW + timedelta(hours=22)   # 1 日目の終わり − 重なり


def test_refunds_in_a_long_outage_are_fetched(server: FakeGmo, db: str):
    sync(db, server)
    days = [NOW + timedelta(days=n) for n in range(0, 30)]
    server.refunds = [
        {"symbol": "SOL", "feeType": "SPOT_FEE_REFUND", "deliveryDate": f"{d:%Y%m%d}",
         "deliveryDatetime": f"{d:%Y-%m-%d}T21:13:21.229Z", "deliveryAmount": "2"} for d in days]
    later = NOW + timedelta(days=30)
    server.fail["exchangeFee"] = ["ERR-5012"]          # 取れなかったら、次も同じところから
    sync(db, server, later)
    assert not [t for t in rows(db) if t.type == TxType.REWARD]
    sync(db, server, later + timedelta(minutes=30))
    assert len([t for t in rows(db) if t.type == TxType.REWARD]) == 30


def _ok(db: str) -> int:
    ledger = Ledger(db)
    try:
        return ledger.api_sync_state("gmo")["ok"]
    finally:
        ledger.close()


# ---- 自動同期 ----

@pytest.fixture
def registered(db: str, monkeypatch) -> str:
    monkeypatch.setenv("CS_SECRET_KEY", generate_master_key())
    store = SecretStore(db)
    store.set_account_api("gmo", "gmo", KEY, SECRET)
    store.set_account_api("mybybit", "bybit", "k", "s")
    return db


def test_poller_syncs_only_when_due(server: FakeGmo, registered: str):
    p = api_sync.ApiSyncPoller(lambda: [registered], timedelta(hours=6))
    server.now = datetime.now(timezone.utc)
    assert p.run_once()["gmo"]["ok"] is True      # Bybit は対象外
    assert p.run_once() == {}
    _shift_attempt(registered, timedelta(hours=7))
    assert set(p.run_once()) == {"gmo"}


def test_poller_retries_a_failure_sooner(server: FakeGmo, registered: str):
    p = api_sync.ApiSyncPoller(lambda: [registered], timedelta(hours=6))
    server.now = datetime.now(timezone.utc)
    server.fail["latestExecutions"] = ["ERR-5201"]
    assert "メンテナンス" in p.run_once()["gmo"]["error"]
    assert p.run_once() == {}
    _shift_attempt(registered, timedelta(minutes=31))
    assert p.run_once()["gmo"]["ok"] is True


def _shift_attempt(db: str, by: timedelta) -> None:
    ledger = Ledger(db)
    at = datetime.fromisoformat(ledger.api_sync_state("gmo")["attempted_at"])
    ledger.save_api_sync_state("gmo", attempted_at=(at - by).isoformat())
    ledger.close()


def test_auto_interval(monkeypatch):
    monkeypatch.delenv(api_sync.INTERVAL_ENV, raising=False)
    assert api_sync.auto_interval() == api_sync.DEFAULT_INTERVAL
    for raw, want in (("0", None), ("0.5", timedelta(minutes=30)), ("x", api_sync.DEFAULT_INTERVAL)):
        monkeypatch.setenv(api_sync.INTERVAL_ENV, raw)
        assert api_sync.auto_interval() == want


# ---- Web / CLI ----

@pytest.fixture
def web(server: FakeGmo, db: str, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from crypto_summary.web import app as web_app

    monkeypatch.setenv("CS_SECRET_KEY", generate_master_key())
    monkeypatch.delenv("IMPORT_DIR", raising=False)
    monkeypatch.setattr(web_app, "fetch_prices", lambda assets, currency, warn=None: {})
    server.now = datetime.now(timezone.utc)
    app = web_app.create_app(db)
    client = TestClient(app)
    r = client.post("/api/account-apis", json={
        "exchange": "gmo", "source_id": "gmo", "api_key": KEY, "api_secret": SECRET})
    assert r.status_code == 200, r.text
    return client


def test_web_sync_and_status(web, server: FakeGmo, db: str):
    acct = web.get("/api/account-apis").json()["accounts"][0]
    assert acct["exchange_label"] == "GMOコイン"
    assert acct["last_sync_at"] is None and acct["auto_sync_hours"] == 6

    r = web.post("/api/account-apis/gmo/sync")
    assert r.status_code == 200 and r.json()["warnings"]
    assert web.get("/api/account-apis").json()["accounts"][0]["last_sync_at"]
    assert web.get("/api/summary").json()["warnings"] == []

    # 取得漏れはダッシュボードの警告にも出る
    ledger = Ledger(db)
    ledger.save_api_sync_state("gmo", gaps=[
        {"from": "2026-12-01T00:00:00+00:00", "to": "2026-12-03T00:00:00+00:00"}])
    ledger.close()
    assert "取引レポート CSV" in web.get("/api/summary").json()["warnings"][0]
    assert web.post("/api/sync-all").json()["results"][0]["warnings"]


def test_web_dismiss_gap(web, db: str):
    ledger = Ledger(db)
    ledger.save_api_sync_state("gmo", exchange="gmo", attempted_at="2026-12-05T00:00:00+00:00", gaps=[
        {"from": "2026-12-01T00:00:00+00:00", "to": "2026-12-03T00:00:00+00:00"}])
    ledger.close()
    summary = web.get("/api/summary").json()
    gap = summary["api_gaps"][0]
    assert summary["warnings"] == [gap["message"]] and gap["source_id"] == "gmo"
    # 口座表の警告とも、文面で対応付けられる
    acct = web.get("/api/account-apis").json()["accounts"][0]
    assert acct["gaps"][0]["message"] in acct["warnings"] and acct["gaps"][0]["to"] == gap["to"]

    url = "/api/account-apis/gmo/dismiss-gap"
    for bad in ({}, {"to": "x"}, {"to": "2026-12-03T00:00:00"}):
        assert web.post(url, json=bad).status_code == 422
    assert web.post(url, json={"to": gap["to"]}).json() == {"ok": True, "dismissed": 1}
    assert web.get("/api/summary").json()["warnings"] == []
    assert web.get("/api/account-apis").json()["accounts"][0]["warnings"] == []


def test_web_sync_error(web, server: FakeGmo):
    server.fail["latestExecutions"] = ["ERR-5012"]
    r = web.post("/api/account-apis/gmo/sync")
    assert r.status_code == 502 and "ERR-5012" in r.json()["detail"]
    assert "ERR-5012" in web.get("/api/account-apis").json()["accounts"][0]["last_error"]


def test_server_runs_the_poller(web, server: FakeGmo):
    poller = web.app.state.api_sync_poller
    with web:
        assert poller.active is True
        for _ in range(200):
            if poller.runs:
                break
            poller._stop.wait(0.05)
        assert web.get("/api/account-apis").json()["accounts"][0]["last_sync_at"]
    assert poller.active is False


def test_auto_sync_can_be_turned_off(tmp_path: Path, monkeypatch):
    pytest.importorskip("fastapi")
    from crypto_summary.web import app as web_app

    monkeypatch.setenv(api_sync.INTERVAL_ENV, "0")
    assert web_app.create_app(str(tmp_path / "x.db")).state.api_sync_poller is None


def test_multi_user_poller_finds_each_ledger(server: FakeGmo, tmp_path: Path, monkeypatch):
    """マルチユーザーでは、口座を登録している利用者の台帳をそれぞれ同期する。"""
    pytest.importorskip("fastapi")
    from crypto_summary.web import app as web_app

    monkeypatch.setenv("CS_SECRET_KEY", generate_master_key())
    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    app = web_app.create_app(data_dir=str(tmp_path))
    for sub in ("111", "222"):
        Ledger(tmp_path / f"{sub}.db").close()
        SecretStore(tmp_path / f"{sub}.db").set_account_api("gmo", "gmo", KEY, SECRET)
    SecretStore(tmp_path / "_system.db").set_provider_key("helius", "k")   # 利用者ではない
    SecretStore(tmp_path / "333.db").set_account_api("gmo", "gmo", KEY, SECRET)  # 台帳が無い

    server.now = datetime.now(timezone.utc)
    poller = app.state.api_sync_poller
    assert [Path(d).name for d in poller.databases()] == ["111.db", "222.db"]
    poller.run_once()
    assert status(str(tmp_path / "111.db"))["last_sync_at"]
    assert status(str(tmp_path / "222.db"))["last_sync_at"]
    assert not (tmp_path / "333.db").exists()


def test_cli_fetch(server: FakeGmo, db: str, monkeypatch):
    from click.testing import CliRunner

    from crypto_summary.cli import cli

    server.now = datetime.now(timezone.utc)
    monkeypatch.setenv("GMO_API_KEY", KEY)
    monkeypatch.setenv("GMO_API_SECRET", SECRET)
    r = CliRunner().invoke(cli, ["--db", db, "fetch", "--exchange", "gmo"])
    assert r.exit_code == 0, r.output
    assert "0 件取得" in r.output and "取引レポート" in r.output
