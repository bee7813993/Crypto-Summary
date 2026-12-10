"""Aptos のガス代を実際の支払者に付け直す処理の結合テスト。

以前の版は、ガス代をすべて送信元のウォレットの支出として記録していた。
- スポンサー付き取引のガス代は、送信元の残高・支出から外す（照合記録は残す）
- 自分の別ウォレットが払ったガス代は、払った側にだけ計上する
- 同じ取引が送信元・受取先・支払元の履歴に出ても、ガス代は 1 回だけ
- 取り込み済みの行は同期（Web）でも aptos-gas（CLI）でも直り、繰り返しても変わらない

チェーンの状態（自分のウォレット A・B と外部スポンサー S）:
  v1000  A → B 1 APT。A が払う（通常の取引）          ガス 0.0005 APT
  v1001  A → 外部 1 USDC。S が払う（スポンサー付き）    ガス 0.017582 APT
  v1002  A → 外部 2 USDC。B が払う（自分の別ウォレット） ガス 0.000374 APT
  v1003  B → A 0.5 APT。B が払う（通常の取引）        ガス 0.0006 APT
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from click.testing import CliRunner

import crypto_summary.sources.aptos.indexer as indexer_mod
from crypto_summary.cli import cli
from crypto_summary.core.ledger import Ledger
from crypto_summary.core.models import CanonicalTx, TxType
from crypto_summary.core.secrets import SecretStore
from crypto_summary.sources.aptos.indexer import (
    _APT_FA_ADDRESS,
    normalize_address,
    store_gas_exclusions,
)

from .test_aptos_indexer import USDC, FakeAptos, _deposit, _gas, _withdraw

A = "0x" + "a1" * 32
B = "0x" + "b2" * 32
SPONSOR = "0x" + "5" * 64
SID_A, SID_B = "Wallet_A", "Wallet_B"

GAS = {
    1000: _gas(1000, 50_000, owner=A),
    1001: _gas(1001, 1_758_200, owner=A, payer=SPONSOR),
    1002: _gas(1002, 37_400, owner=A, payer=B),
    1003: _gas(1003, 60_000, owner=B),
}


def _apt(version, idx, octas, *, owner, out):
    fn = _withdraw if out else _deposit
    return fn(version, idx, _APT_FA_ADDRESS, octas, symbol="APT", decimals=8, owner=owner)


def _usdc_out(version, idx, micro, *, owner):
    return _withdraw(version, idx, USDC, micro, symbol="USDC", decimals=6, owner=owner)


# owner_address ごとのアクティビティ（Indexer が owner で返す行）
OWNER_ROWS = {
    A: [
        _apt(1000, 0, 100_000_000, owner=A, out=True), GAS[1000],
        _usdc_out(1001, 0, 1_000_000, owner=A), GAS[1001],
        _usdc_out(1002, 0, 2_000_000, owner=A), GAS[1002],
        _apt(1003, 1, 50_000_000, owner=A, out=False),
    ],
    B: [
        _apt(1000, 1, 100_000_000, owner=B, out=False),
        _apt(1003, 0, 50_000_000, owner=B, out=True), GAS[1003],
    ],
}
# account_transactions（支払っただけのアカウントも出る）
ACCOUNT = {A: [1000, 1001, 1002, 1003], B: [1000, 1002, 1003]}


class ChainAptos(FakeAptos):
    """上のチェーンの状態を返す AptosIndexerSource の代わり。"""

    def __init__(self, source_id, address, key=None, timeout=30.0, own_wallets=None):
        addr = normalize_address(address)
        super().__init__(
            [list(OWNER_ROWS[addr])], addr, account_versions=ACCOUNT[addr],
            gas_rows=GAS, own_wallets=own_wallets, source_id=source_id)


def _old_rows() -> list[CanonicalTx]:
    """以前の版が取り込んでいた行（ガス代はすべて送信元。raw は空）。"""
    ts = datetime(2026, 8, 18, 23, 17, 53, tzinfo=timezone.utc)

    def tx(sid, key, typ, **kw):
        return CanonicalTx(id=CanonicalTx.make_id(sid, key), source=sid, timestamp=ts,
                           type=typ, tx_hash=key.split("|")[0], **kw)

    def fee(sid, v, amount):
        return tx(sid, f"{v}|gas", TxType.FEE, fee_asset="APT",
                  fee_amount=Decimal(amount), label="gas")

    return [
        tx(SID_A, "1000", TxType.WITHDRAW, sent_asset="APT", sent_amount=Decimal("1"),
           label="transfer"),
        fee(SID_A, 1000, "0.0005"),
        tx(SID_A, "1001", TxType.WITHDRAW, sent_asset="USDC", sent_amount=Decimal("1"),
           label="transfer"),
        fee(SID_A, 1001, "0.017582"),
        tx(SID_A, "1002", TxType.WITHDRAW, sent_asset="USDC", sent_amount=Decimal("2"),
           label="transfer"),
        fee(SID_A, 1002, "0.000374"),
        tx(SID_A, "1003", TxType.DEPOSIT, received_asset="APT",
           received_amount=Decimal("0.5"), label="transfer"),
        tx(SID_B, "1000", TxType.DEPOSIT, received_asset="APT",
           received_amount=Decimal("1"), label="transfer"),
        tx(SID_B, "1003", TxType.WITHDRAW, sent_asset="APT", sent_amount=Decimal("0.5"),
           label="transfer"),
        fee(SID_B, 1003, "0.0006"),
    ]


def _fee_versions(ledger: Ledger) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for t in ledger.all(tx_type="fee", limit=None):
        out.setdefault(t.source, []).append(t.tx_hash)
    return {k: sorted(v) for k, v in out.items()}


def _sync(ledger: Ledger, sid: str, addr: str) -> None:
    """Web の同期と同じ書き込み（照合記録 → upsert）。"""
    adapter = ChainAptos(sid, addr, own_wallets={A: SID_A, B: SID_B})
    txs = adapter.fetch_all(record_gas=True)
    store_gas_exclusions(ledger, adapter.excluded_gas)
    ledger.upsert_many(txs)


# 正しい残高（ガス代は実際に払った側だけ）
EXPECTED_A = {"APT": Decimal("-0.5005"), "USDC": Decimal("-3")}
EXPECTED_B = {"APT": Decimal("0.499026")}


@pytest.fixture
def ledger(tmp_path):
    led = Ledger(tmp_path / "apt.db")
    yield led
    led.close()


# ── 台帳: 照合記録 ──────────────────────────────────────────────────

def _fee_tx(sid="x", v="1", amount="0.1"):
    return CanonicalTx(
        id=CanonicalTx.make_id(sid, f"{v}|gas"), source=sid,
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc), type=TxType.FEE,
        fee_asset="APT", fee_amount=Decimal(amount), label="gas", tx_hash=v,
        raw={"gas_payer": SPONSOR},
    )


def test_record_excluded_moves_existing_row(ledger):
    old = _fee_tx()
    ledger.upsert(old)
    assert ledger.record_excluded(old, "外部が負担", {"gas_payer": SPONSOR}) == "moved"
    assert ledger.get(old.id) is None
    [rec] = ledger.excluded_transactions()
    assert rec["reason"] == "外部が負担"
    assert rec["evidence"]["gas_payer"] == SPONSOR
    assert rec["tx"].fee_amount == Decimal("0.1")


def test_record_excluded_keeps_tombstone_for_new_rows(ledger):
    """台帳に無い取引は照合記録だけ残し、以後の取り込みでも入らない。"""
    tx = _fee_tx()
    assert ledger.record_excluded(tx, "外部が負担", {"gas_payer": SPONSOR}) == "recorded"
    assert ledger.count() == 0
    assert ledger.upsert(tx) is False
    assert ledger.record_excluded(tx, "別の理由", {}) == "already"
    [rec] = ledger.excluded_transactions()
    assert rec["reason"] == "外部が負担"          # 書き換えない
    assert rec["tx"] == tx
    # 取り消せば台帳に入る
    assert ledger.restore_excluded(tx.id) is True
    assert ledger.get(tx.id) == tx


# ── 再取込: どのウォレットから何度取り込んでもガス代は 1 回 ────────────

def test_resync_from_every_wallet_counts_gas_once(ledger):
    for _ in range(2):
        _sync(ledger, SID_A, A)
        _sync(ledger, SID_B, B)
        _sync(ledger, SID_A, A)

        assert _fee_versions(ledger) == {SID_A: ["1000"], SID_B: ["1002", "1003"]}
        assert ledger.balances(source=SID_A) == EXPECTED_A
        assert ledger.balances(source=SID_B) == EXPECTED_B
        excluded = {r["tx"].tx_hash: r for r in ledger.excluded_transactions()}
        assert set(excluded) == {"1001", "1002"}
        assert excluded["1001"]["evidence"]["gas_payer"] == SPONSOR
        assert excluded["1001"]["evidence"]["payer_wallet"] is None
        assert excluded["1002"]["evidence"]["payer_wallet"] == SID_B
    # B が払った A の取引のガス代は B に、送信元と支払者を残して計上
    b_fee = next(t for t in ledger.all(source=SID_B, tx_type="fee", limit=None)
                 if t.tx_hash == "1002")
    assert b_fee.raw["sender"] == A and b_fee.raw["gas_payer"] == B


def test_resync_fixes_rows_imported_by_old_version(ledger):
    """以前の版の行は、同期し直すと照合記録つきで外れ、払った側に付け直される。"""
    ledger.upsert_many(_old_rows())
    assert ledger.balances(source=SID_A)["APT"] == Decimal("-0.518456")

    _sync(ledger, SID_A, A)
    assert ledger.balances(source=SID_A) == EXPECTED_A        # +0.017582 +0.000374
    assert _fee_versions(ledger)[SID_A] == ["1000"]
    moved = {r["tx"].tx_hash: r["tx"] for r in ledger.excluded_transactions()}
    assert moved["1001"].raw == {}                             # 外す前の記録をそのまま残す

    _sync(ledger, SID_B, B)
    assert ledger.balances(source=SID_B) == EXPECTED_B        # B に 0.000374 が付く
    for _ in range(2):
        _sync(ledger, SID_A, A)
        _sync(ledger, SID_B, B)
    assert _fee_versions(ledger) == {SID_A: ["1000"], SID_B: ["1002", "1003"]}
    assert ledger.count() == 9


# ── Web の同期 ──────────────────────────────────────────────────────

def test_web_sync_applies_exclusions(tmp_path, monkeypatch):
    web_app = pytest.importorskip("crypto_summary.web.app")
    db = str(tmp_path / "web.db")
    store = SecretStore(db)
    store.set_wallet(SID_A, A, "aptos")
    store.set_wallet(SID_B, B, "aptos")
    led = Ledger(db)
    led.upsert_many(_old_rows())
    led.close()
    monkeypatch.setattr(indexer_mod, "AptosIndexerSource", ChainAptos)

    r = web_app._sync_wallet(db, SID_A)
    assert r["ok"] is True
    assert any("2 件" in w and "集計から外しました" in w for w in r["warnings"])
    web_app._sync_wallet(db, SID_B)
    r = web_app._sync_wallet(db, SID_A)
    assert not any("集計から外しました" in w for w in r["warnings"])  # 2 回目以降は出ない

    led = Ledger(db)
    try:
        assert led.balances(source=SID_A) == EXPECTED_A
        assert led.balances(source=SID_B) == EXPECTED_B
        assert _fee_versions(led) == {SID_A: ["1000"], SID_B: ["1002", "1003"]}
    finally:
        led.close()


# ── CLI: 取り込み済みの履歴を直す ────────────────────────────────────

@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    db = str(tmp_path / "cli.db")
    store = SecretStore(db)
    store.set_wallet(SID_A, A, "aptos")
    store.set_wallet(SID_B, B, "aptos")
    led = Ledger(db)
    led.upsert_many(_old_rows())
    led.close()
    monkeypatch.setattr(indexer_mod, "AptosIndexerSource", ChainAptos)
    monkeypatch.delenv("APTOS_API_KEY", raising=False)
    return db


def test_aptos_gas_cli_shows_diff_and_does_nothing_without_consent(cli_db):
    res = CliRunner().invoke(cli, ["--db", cli_db, "aptos-gas"], input="n\n")
    assert res.exit_code == 0, res.output
    out = res.output
    assert "別のアドレスが負担（集計から外す）: 2 件 0.017956 APT" in out
    assert "外部スポンサー" in out and "自分の別ウォレット「Wallet_B」" in out
    assert "他の取引のガス代を負担（台帳に足す）: 1 件 0.000374 APT" in out
    assert "APT 残高: -0.518456 → -0.500500" in out
    assert "APT 残高: 0.4994 → 0.499026" in out
    assert "キャンセルしました" in out
    led = Ledger(cli_db)
    try:
        assert led.excluded_ids() == set()
        assert led.balances(source=SID_A)["APT"] == Decimal("-0.518456")
    finally:
        led.close()


def test_aptos_gas_cli_applies_once_and_resync_keeps_it(cli_db):
    res = CliRunner().invoke(cli, ["--db", cli_db, "aptos-gas", "-y"])
    assert res.exit_code == 0, res.output
    assert "外した 2 件" in res.output
    led = Ledger(cli_db)
    try:
        assert led.balances(source=SID_A) == EXPECTED_A
        assert led.balances(source=SID_B) == EXPECTED_B
        assert _fee_versions(led) == {SID_A: ["1000"], SID_B: ["1002", "1003"]}
        # 残したガス代にも支払者の照合情報が入る
        a_fee = led.all(source=SID_A, tx_type="fee", limit=None)[0]
        assert a_fee.raw["gas_payer"] == A
    finally:
        led.close()

    # もう一度実行しても直すものは無い
    res = CliRunner().invoke(cli, ["--db", cli_db, "aptos-gas"])
    assert res.exit_code == 0, res.output
    assert "直すガス代はありません" in res.output

    # 同期し直しても誤ったガス代は戻らず、正しいガス代も重複しない
    led = Ledger(cli_db)
    try:
        _sync(led, SID_A, A)
        _sync(led, SID_B, B)
        assert led.balances(source=SID_A) == EXPECTED_A
        assert led.balances(source=SID_B) == EXPECTED_B
        assert _fee_versions(led) == {SID_A: ["1000"], SID_B: ["1002", "1003"]}
    finally:
        led.close()


def test_aptos_gas_cli_single_wallet(cli_db):
    """1 つだけ直す。B が払った分は A から外れ、B の同期か B の実行で付く。"""
    res = CliRunner().invoke(cli, ["--db", cli_db, "aptos-gas", "--source-id", SID_A, "-y"])
    assert res.exit_code == 0, res.output
    led = Ledger(cli_db)
    try:
        assert led.balances(source=SID_A) == EXPECTED_A
        assert _fee_versions(led)[SID_B] == ["1003"]
    finally:
        led.close()


def test_aptos_gas_cli_unknown_wallet(cli_db):
    res = CliRunner().invoke(cli, ["--db", cli_db, "aptos-gas", "--source-id", "nope"])
    assert res.exit_code != 0
    assert "登録されていません" in res.output
